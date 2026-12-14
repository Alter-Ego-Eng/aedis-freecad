# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: 2026 Alter Ego Engineering
"""Redraw in FreeCAD the members changed in the analysis model (register EDIT-02).

The changes made to the analysis model (with an AI client or kept in the document:
``project_edit``) are compared with the member list read in FreeCAD:

* a member whose section changed (RC b × h, steel profile), that moved or turned is
  *redrawn*: its size, profile and placement are set so that its axis and section are
  those of the analysis model;
* a member added in the analysis model is *added* as a BIM structure (RC box or steel
  profile), with its material;
* a member removed from the analysis model is *deleted*;
* anything else (a member split by the import, a member that is not a plain RC box or a
  FreeCAD steel profile, a profile FreeCAD has no preset for) cannot be drawn
  automatically and is listed.

Concrete slabs and walls (:func:`surface_changes`): a new thickness is set (BIM walls,
plain BIM structure boxes), openings added in the analysis model are cut with a box and
openings cut that way can be removed, a slab or wall added in the analysis model is
drawn as a BIM structure box, one removed with ``project_edit`` is deleted. A slab or wall
the analysis model moved by more than the import's own snapping, or an opening made by a
window or door object, is listed to be changed by hand.

Nothing is changed until the user has seen the list and agreed; then everything is drawn
in one step that Edit > Undo takes back. If one change cannot be drawn, none is (the
FreeCAD model and the kept changes stay as they are). Once drawn, the geometry changes
are in the FreeCAD model, so they are taken out of the changes kept in the document (the
loads, supports, releases… stay).

The comparison (:func:`model_changes`) is plain Python; drawing needs FreeCAD.
"""

from __future__ import annotations

import contextlib
import math
import re
from collections import defaultdict
from typing import Any

TOL_MM = 1.0
#: turned when the depth direction differs by more than this [deg]
TOL_DEG = 0.5
#: operations that change the geometry: dropped from the kept changes once drawn
GEOMETRY_OPS = frozenset({"add_node", "move_node", "remove_nodes", "add_member",
                          "remove_members", "set_section", "copy_section", "add_section",
                          "add_surface", "set_surface", "remove_surfaces", "add_opening",
                          "remove_openings"})  # fmt: skip
#: the import moves slabs and walls onto the frame by up to this much [mm] (snapping of
#: aedis.bim_parser.surfaces): larger moves are changes made in the analysis model
SNAP_MM = 1000.0

Vec = tuple[float, float, float]


# ---------------------------------------------------------------- plain geometry
def _sub(a: Vec, b: Vec) -> Vec:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _dot(a: Vec, b: Vec) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _cross(a: Vec, b: Vec) -> Vec:
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _scale(a: Vec, k: float) -> Vec:
    return (a[0] * k, a[1] * k, a[2] * k)


def _norm(a: Vec) -> float:
    return math.sqrt(_dot(a, a))


def _unit(a: Vec) -> Vec:
    return _scale(a, 1.0 / _norm(a))


def local_axes(p_i: Vec, p_j: Vec, roll_deg: float = 0.0) -> tuple[Vec, Vec, Vec]:
    """Local x, y, z of an Aedis member: x from i to j; z "up" (−X for vertical members),
    turned by ``roll``; y = z × x. RC h and the steel web lie along z."""
    x = _unit(_sub(p_j, p_i))
    zp = _sub((0.0, 0.0, 1.0), _scale(x, x[2]))
    z = (-1.0, 0.0, 0.0) if _norm(zp) < 1e-6 else _unit(zp)
    y = _cross(z, x)
    if roll_deg:
        a = math.radians(roll_deg)
        c, s = math.cos(a), math.sin(a)
        y, z = (tuple(c * y[k] + s * z[k] for k in range(3)),  # type: ignore[assignment]
                tuple(-s * y[k] + c * z[k] for k in range(3)))  # fmt: skip
    return x, y, z


def freecad_profile(designation: str) -> str:
    """FreeCAD preset name of an Aedis catalogue designation ("HE 200 B" → "HEB200",
    "IPE 300" → "IPE300", "CHS 168.3x5" → "CHS168.3x5")."""
    d = designation.strip().upper()
    if found := re.fullmatch(r"HE\s*(\d+)\s*([ABM])", d):
        return f"HE{found.group(2)}{found.group(1)}"
    return d.replace(" ", "")


def _same(a: Vec, b: Vec, tol: float) -> bool:
    return _norm(_sub(a, b)) <= tol


def _target(model: dict[str, Any], el: dict[str, Any], nodes: dict[str, Vec],
            secs: dict[str, Any]) -> dict[str, Any] | str:  # fmt: skip
    """What to draw for element ``el``, or why it cannot be drawn."""
    sec = secs.get(el["section_id"]) or {}
    p_i, p_j = nodes[el["node_i"]], nodes[el["node_j"]]
    d = _unit(_sub(p_j, p_i))
    out: dict[str, Any] = {"start": list(p_i), "end": list(p_j), "roll": float(el.get("roll") or 0.0),
                           "ifc_type": "Column" if abs(d[2]) > 1.0 - 1e-6 else "Beam"}  # fmt: skip
    kind = sec.get("kind")
    if kind == "rc_rectangular":
        out.update(kind="rc", b=float(sec["b"]), h=float(sec["h"]),
                   material=str(sec.get("concrete_id", "")).replace("_", "/"))  # fmt: skip
        out["section"] = f"{out['b']:g} × {out['h']:g} mm"
        return out
    if kind in ("steel_i", "steel_hollow"):
        out.update(kind="steel", profile=freecad_profile(str(sec.get("designation", ""))),
                   material=str(sec.get("steel_id", "")))  # fmt: skip
        out["section"] = str(sec.get("designation", ""))
        return out
    return f"section kind {kind!r} is not drawn by the add-on"


def model_changes(members: dict[str, Any], model: dict[str, Any],
                  tol_mm: float = TOL_MM) -> list[dict[str, Any]]:  # fmt: skip
    """Differences between the member list read in FreeCAD (``members``, as sent) and the
    analysis model (``model``, the Project Graph as JSON): a list of
    {action: redraw | add | remove | manual, object, element, text, target}."""
    nodes: dict[str, Vec] = {n["id"]: (float(n["x"]), float(n["y"]), float(n["z"]))
                             for n in model.get("nodes") or []}  # fmt: skip
    secs = {s["id"]: s for s in model.get("sections") or []}
    els = list(model.get("elements") or [])
    by_src: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for e in els:
        if e.get("source_id"):
            by_src[str(e["source_id"])].append(e)
    out: list[dict[str, Any]] = []
    sent = {str(m.get("guid") or m.get("label")): m for m in members.get("members") or []}
    surf_src = {str(s.get("guid") or s.get("label")) for s in members.get("surfaces") or []}
    cos_tol = math.cos(math.radians(TOL_DEG))
    for guid, m in sent.items():
        name = str(m.get("label"))
        mine = by_src.get(guid) or []
        if not mine:
            out.append({"action": "remove", "object": name, "element": None,
                        "text": f"{name}: not in the analysis model any more, delete it"})  # fmt: skip
            continue
        start = tuple(float(v) for v in m["start"])
        end = tuple(float(v) for v in m["end"])
        if len(mine) > 1:  # split by the import at intermediate nodes
            ends = [nodes[n] for e in mine for n in (e["node_i"], e["node_j"])]
            axis = _sub(end, start)  # type: ignore[arg-type]
            length = _norm(axis)
            on_line = all(_norm(_cross(_sub(p, start), axis)) / length <= tol_mm  # type: ignore[arg-type]
                          for p in ends)  # fmt: skip
            t = [_dot(_sub(p, start), axis) / length for p in ends]  # type: ignore[arg-type]
            same_place = on_line and abs(min(t)) <= tol_mm and abs(max(t) - length) <= tol_mm
            sids = {e["section_id"] for e in mine}
            changed_sec = any(_differs(m, _target(model, e, nodes, secs)) for e in mine)
            if same_place and not changed_sec:
                continue
            out.append({"action": "manual", "object": name, "element": mine[0]["id"],
                        "text": f"{name}: split into {len(mine)} members by the analysis "
                                "model and changed" + (" (several sections)" if len(sids) > 1
                                                       else "") + ": change it by hand"})  # fmt: skip
            continue
        e = mine[0]
        tgt = _target(model, e, nodes, secs)
        if isinstance(tgt, str):
            out.append({"action": "manual", "object": name, "element": e["id"],
                        "text": f"{name}: {tgt}"})  # fmt: skip
            continue
        p_i, p_j = tuple(tgt["start"]), tuple(tgt["end"])
        what: list[str] = []
        if not (
            (_same(p_i, start, tol_mm) and _same(p_j, end, tol_mm))  # type: ignore[arg-type]
            or (_same(p_i, end, tol_mm) and _same(p_j, start, tol_mm))
        ):  # type: ignore[arg-type]
            what.append("moved")
        if _differs(m, tgt):
            what.append(f"section {_sent_section(m)} → {tgt['section']}")
        elif tgt["kind"] == "steel" and m.get("depth_dir") and "moved" not in what:
            z = local_axes(p_i, p_j, tgt["roll"])[2]  # type: ignore[arg-type]
            dd = _unit(tuple(float(v) for v in m["depth_dir"]))  # type: ignore[arg-type]
            if abs(_dot(z, dd)) < cos_tol:
                what.append("turned")
        if what:
            out.append({"action": "redraw", "object": name, "element": e["id"], "target": tgt,
                        "text": f"{name}: {', '.join(what)}"})  # fmt: skip
    for e in els:
        if e.get("source_id") and str(e["source_id"]) in sent:
            continue
        if e.get("source_id") and str(e["source_id"]) in surf_src:
            continue  # a member a slab or wall gave (not drawn as a member)
        tgt = _target(model, e, nodes, secs)
        if isinstance(tgt, str):
            out.append({"action": "manual", "object": None, "element": e["id"],
                        "text": f"new member {e['id']}: {tgt}"})  # fmt: skip
            continue
        a, b = tgt["start"], tgt["end"]
        out.append({"action": "add", "object": None, "element": e["id"], "target": tgt,
                    "text": f"new {tgt['ifc_type'].lower()} {e['id']}: {tgt['section']} from "
                            f"({a[0]:.0f}, {a[1]:.0f}, {a[2]:.0f}) to "
                            f"({b[0]:.0f}, {b[1]:.0f}, {b[2]:.0f}) mm"})  # fmt: skip
    return out + surface_changes(members, model, tol_mm)


def _sent_section(m: dict[str, Any]) -> str:
    if m.get("profile"):
        return str(m["profile"])
    return f"{float(m.get('b', 0)):.0f} × {float(m.get('h', 0)):.0f} mm"


def _differs(m: dict[str, Any], tgt: dict[str, Any] | str) -> bool:
    if isinstance(tgt, str):
        return True
    if tgt["kind"] == "steel":
        return str(m.get("profile") or "").upper().replace(" ", "") != tgt["profile"]
    if m.get("profile"):
        return True
    return abs(float(m.get("b", 0)) - tgt["b"]) > 0.5 or abs(float(m.get("h", 0)) - tgt["h"]) > 0.5


# ---------------------------------------------------------------- slabs and walls
def _frame(c: list[Vec]) -> tuple[Vec, Vec, Vec, Vec]:
    """(origin, unit along edge 0→1, unit in plane, unit normal) of four corners."""
    ex = _unit(_sub(c[1], c[0]))
    n = _unit(_cross(ex, _sub(c[3], c[0])))
    return c[0], ex, _cross(n, ex), n


def _rect(o: Vec, ex: Vec, ey: Vec, a: Vec, b: Vec) -> tuple[float, float, float, float]:
    (u0, u1) = sorted((_dot(_sub(a, o), ex), _dot(_sub(b, o), ex)))
    (v0, v1) = sorted((_dot(_sub(a, o), ey), _dot(_sub(b, o), ey)))
    return u0, u1, v0, v1


def _class(model: dict[str, Any], mid: str) -> str:
    m = next((x for x in model.get("materials") or [] if x.get("id") == mid), {})
    return str(m.get("strength_class") or mid.replace("_", "/"))


def _removed_by_edit(model: dict[str, Any]) -> set[str]:
    """BIM objects of the slabs and walls removed with project_edit (edit log)."""
    out: set[str] = set()
    for rec in model.get("edit_log") or []:
        for op in rec.get("ops") or []:
            if op.get("op") == "remove_surfaces":
                out |= {str(r)[4:] for r in op.get("ids") or [] if str(r).startswith("src:")}
    return out | {g.replace(".", "$") for g in out}


def _moves(model: dict[str, Any]) -> list[tuple[Vec, Vec]]:
    """(first, last) position of every node the edit log moved (``move_node`` keeps the
    node by its position before the move, "at:x_y_z")."""
    chains: list[list[Vec]] = []
    for rec in model.get("edit_log") or []:
        for op in rec.get("ops") or []:
            ref = str(op.get("id", ""))
            if op.get("op") != "move_node" or not ref.startswith("at:"):
                continue
            try:
                old = _v([float(x) for x in ref[3:].split("_")])
            except (ValueError, IndexError):
                continue
            new = (float(op.get("x_mm", 0.0)), float(op.get("y_mm", 0.0)),
                   float(op.get("z_mm", 0.0)))  # fmt: skip
            for ch in chains:
                if _same(ch[-1], old, 0.5):
                    ch.append(new)
                    break
            else:
                chains.append([old, new])
    return [(ch[0], ch[-1]) for ch in chains]


def surface_changes(members: dict[str, Any], model: dict[str, Any],
                    tol_mm: float = TOL_MM) -> list[dict[str, Any]]:  # fmt: skip
    """Differences between the slabs and walls read in FreeCAD (``members["surfaces"]``)
    and the analysis model: {action: redraw | add | remove | manual, object, element,
    text, target} with ``target["kind"] == "surface"``."""
    nodes: dict[str, Vec] = {n["id"]: (float(n["x"]), float(n["y"]), float(n["z"]))
                             for n in model.get("nodes") or []}  # fmt: skip
    sent = {str(s.get("guid") or s.get("label")): s for s in members.get("surfaces") or []}
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    moves = _moves(model)
    for sf in model.get("surfaces") or []:
        corners = [nodes[n] for n in sf["nodes"]]
        holes = [(tuple(float(v) for v in o["corner_a"]), tuple(float(v) for v in o["corner_b"]))
                 for o in sf.get("openings") or []]  # fmt: skip
        src = str(sf.get("source_id") or "")
        m = sent.get(src) or sent.get(src.replace(".", "$"))
        curved = sf.get("centre_point") is not None or any(
            p is not None for p in sf.get("edge_points") or ())  # fmt: skip
        if curved:  # curved surfaces (Aedis register FEA3D-19) are not redrawn yet
            if m is not None:
                seen.add(str(m.get("guid") or m.get("label")))
            out.append({"action": "manual", "object": None if m is None else str(m.get("label")),
                        "element": sf["id"],
                        "text": f"curved {sf['role']} {sf['id']}: not redrawn, change it by "
                                "hand in FreeCAD if needed"})  # fmt: skip
            continue
        if m is None:
            o, ex, ey, n = _frame(corners)
            a, b = _norm(_sub(corners[1], corners[0])), _norm(_sub(corners[3], corners[0]))
            square = abs(_dot(_unit(_sub(corners[3], corners[0])), ex)) < 1e-3 and \
                _norm(_sub(_sub(corners[2], corners[1]), _sub(corners[3], corners[0]))) <= tol_mm  # fmt: skip
            tgt = {"kind": "surface", "role": sf["role"], "origin": list(o), "ex": list(ex),
                   "ey": list(ey), "n": list(n), "a": a, "b": b,
                   "outline": None if square else [[_dot(_sub(p, o), ex), _dot(_sub(p, o), ey)]
                                                   for p in corners],
                   "thickness": float(sf["thickness"]),
                   "material": _class(model, str(sf["material_id"])),
                   "cut": [list(_rect(o, ex, ey, p, q)) for p, q in holes], "uncut": []}  # fmt: skip
            out.append({"action": "add", "object": None, "element": sf["id"], "target": tgt,
                        "text": f"new {sf['role']} {sf['id']}: "
                                + (f"{a:.0f} × {b:.0f} mm, " if square else "four-sided, ")
                                + f"{float(sf['thickness']):.0f} mm thick"
                                + (f", {len(holes)} opening(s)" if holes else "")})  # fmt: skip
            continue
        seen.add(str(m.get("guid") or m.get("label")))
        name = str(m.get("label"))
        mc = [tuple(float(v) for v in p) for p in m["corners"]]
        deltas = []
        for p in corners:
            first = next((a for a, b in moves if _same(b, p, tol_mm)), p)
            deltas.append(_sub(p, first))
        delta = deltas[0]
        if any(not _same(d_, delta, tol_mm) for d_ in deltas):
            out.append({"action": "manual", "object": name, "element": sf["id"],
                        "text": f"{name}: its corners were moved differently by the edits "
                                "(reshaped): change it by hand"})  # fmt: skip
            continue
        far = max(min(_norm(_sub(_sub(p, delta), q)) for q in mc)  # type: ignore[arg-type]
                  for p in corners)  # fmt: skip
        if far > SNAP_MM:
            out.append({"action": "manual", "object": name, "element": sf["id"],
                        "text": f"{name}: moved by the analysis model ({far:.0f} mm): change "
                                "it by hand"})  # fmt: skip
            continue
        o, ex, ey, n = _frame(mc)  # type: ignore[arg-type]
        moved = _norm(delta) > tol_mm
        o_new = (o[0] + delta[0], o[1] + delta[1], o[2] + delta[2])
        old = [_rect(o, ex, ey, tuple(map(float, p)), tuple(map(float, q)))  # type: ignore[arg-type]
               for p, q in m.get("openings") or []]  # fmt: skip
        new = [_rect(o_new, ex, ey, p, q) for p, q in holes]  # type: ignore[arg-type]

        def same(r: tuple[float, ...], s_: tuple[float, ...]) -> bool:
            return max(abs(x - y) for x, y in zip(r, s_, strict=True)) <= tol_mm

        cut = [r for r in new if not any(same(r, x) for x in old)]
        uncut = [r for r in old if not any(same(r, x) for x in new)]
        t0, t1 = float(m["thickness"]), float(sf["thickness"])
        what = []
        if moved:
            what.append(f"moved by ({delta[0]:.0f}, {delta[1]:.0f}, {delta[2]:.0f}) mm")
        if abs(t1 - t0) > 0.5:
            what.append(f"thickness {t0:.0f} → {t1:.0f} mm")
        if cut:
            what.append(f"{len(cut)} opening(s) added")
        if uncut:
            what.append(f"{len(uncut)} opening(s) removed")
        if what:
            tgt = {"kind": "surface", "role": sf["role"], "origin": list(o_new),
                   "move": list(delta) if moved else None,
                   "ex": list(ex), "ey": list(ey), "n": list(n), "thickness": t1,
                   "old_thickness": t0, "cut": [list(r) for r in cut],
                   "uncut": [list(r) for r in uncut]}  # fmt: skip
            out.append({"action": "redraw", "object": name, "element": sf["id"],
                        "target": tgt, "text": f"{name}: {', '.join(what)}"})  # fmt: skip
    gone = _removed_by_edit(model)
    for guid, m in sent.items():
        if guid not in seen and guid in gone:
            name = str(m.get("label"))
            out.append({"action": "remove", "object": name, "element": None,
                        "text": f"{name}: removed from the analysis model, delete it"})  # fmt: skip
    return out


def remaining_edits(edits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The kept changes once the geometry changes are drawn in FreeCAD."""
    return [op for op in edits if op.get("op") not in GEOMETRY_OPS]


# ---------------------------------------------------------------- drawing (FreeCAD)
def _presets() -> dict[str, list[Any]]:
    import ArchProfile

    return {str(p[2]).upper(): p for p in ArchProfile.readPresets()}


def _kind(obj: Any) -> str | None:
    """ "rc": a plain BIM structure box (no base, no additions or subtractions);
    "steel": a structure on a FreeCAD profile; else None."""
    if getattr(getattr(obj, "Proxy", None), "Type", None) != "Structure":
        return None
    if getattr(obj, "Additions", None) or getattr(obj, "Subtractions", None):
        return None
    base = getattr(obj, "Base", None)
    if base is None:
        return "rc"
    if getattr(getattr(base, "Proxy", None), "Type", None) == "Profile":
        return "steel"
    return None


def problems(doc: Any, changes: list[dict[str, Any]]) -> list[str]:
    """Why some changes cannot be drawn (empty: all can)."""
    out = [c["text"] for c in changes if c["action"] == "manual"]
    presets: dict[str, list[Any]] | None = None
    for c in changes:
        if c["action"] not in ("redraw", "add"):
            continue
        tgt = c["target"]
        if tgt["kind"] == "surface":
            out += _surface_problems(doc, c)
            continue
        if c["action"] == "redraw":
            obj = doc.getObject(c["object"])
            if obj is None:
                out.append(f"{c['object']}: not in the document any more")
                continue
            if _kind(obj) != tgt["kind"]:
                out.append(f"{c['object']}: not a plain RC box or FreeCAD steel profile "
                           f"({tgt['kind']} in the analysis model): change it by hand")  # fmt: skip
                continue
        length = _norm(_sub(tuple(tgt["end"]), tuple(tgt["start"])))  # type: ignore[arg-type]
        if tgt["kind"] == "rc" and length <= max(tgt["b"], tgt["h"]):
            out.append(f"{c['object'] or c['element']}: shorter than its section, not drawn")
        if tgt["kind"] == "steel":
            presets = presets if presets is not None else _presets()
            if tgt["profile"] not in presets:
                out.append(f"{c['object'] or c['element']}: FreeCAD has no profile "
                           f"{tgt['profile']}: change it by hand")  # fmt: skip
    return out


def _placement(start: Vec, cols: tuple[Vec, Vec, Vec], parent: Any) -> Any:
    """Placement whose local X, Y, Z are ``cols`` at ``start`` (global), relative to the
    object's container ``parent``."""
    import FreeCAD as App

    (a, b, c) = cols
    m = App.Matrix(a[0], b[0], c[0], start[0], a[1], b[1], c[1], start[1],
                   a[2], b[2], c[2], start[2], 0, 0, 0, 1)  # fmt: skip
    pl = App.Placement(m)
    if parent is not None:
        from freecad.aedis.members import _global_placement

        pl = _global_placement(parent).inverse().multiply(pl)
    return pl


def _material(doc: Any, name: str, kind: str) -> Any:
    import Arch

    for o in doc.Objects:
        if getattr(getattr(o, "Proxy", None), "Type", None) == "Material" and name and \
                name.upper() in str(o.Label).upper():  # fmt: skip
            return o
    return Arch.makeMaterial(f"{'Concrete' if kind == 'rc' else 'Steel'} {name}".strip())


def _draw(doc: Any, obj: Any, tgt: dict[str, Any], presets: dict[str, list[Any]]) -> Any:
    import Arch

    p_i = tuple(float(v) for v in tgt["start"])
    p_j = tuple(float(v) for v in tgt["end"])
    x, y, z = local_axes(p_i, p_j, tgt["roll"])  # type: ignore[arg-type]
    length = _norm(_sub(p_j, p_i))  # type: ignore[arg-type]
    parent = obj.getParentGeoFeatureGroup() if obj is not None else None
    if tgt["kind"] == "rc":
        if obj is None:
            obj = Arch.makeStructure(length=10.0, width=10.0, height=10.0)
        if tgt["ifc_type"] == "Column":  # FreeCAD's column: axis along Z, Length along X
            obj.Length, obj.Width, obj.Height = tgt["h"], tgt["b"], length
            cols = (z, _scale(y, -1.0), x)
        else:  # FreeCAD's beam: axis along X, Height vertical
            obj.Length, obj.Width, obj.Height = length, tgt["b"], tgt["h"]
            cols = (x, y, z)
    else:
        preset = presets[tgt["profile"]]
        prof = Arch.makeProfile(preset)
        if obj is None:
            obj = Arch.makeStructure(prof, height=length)
        else:
            old = obj.Base
            obj.Base = prof
            obj.Height = length
            if old is not None and not [o for o in old.InList if o is not obj]:
                doc.removeObject(old.Name)
        # I sections: web along the profile's Y; rectangular tubes: height along X
        cols = (y, z, x)
        if str(preset[3]).upper() == "RH":
            cols = (z, _scale(y, -1.0), x)
    obj.Placement = _placement(p_i, cols, parent)  # type: ignore[arg-type]
    obj.IfcType = tgt["ifc_type"]
    return obj


def _surface_kind(obj: Any) -> str | None:
    """ "wall": a BIM wall; "box": a BIM structure box (no base, no additions);
    "extruded": a BIM structure extruded from a sketch or face (thickness = Height);
    else None."""
    t = getattr(getattr(obj, "Proxy", None), "Type", None)
    if getattr(obj, "Additions", None):
        return None
    if t == "Wall":
        return "wall"
    if t == "Structure":
        base = getattr(obj, "Base", None)
        if base is None:
            return "box"
        if getattr(getattr(base, "Proxy", None), "Type", None) != "Profile":
            return "extruded"
    return None


def _hosted(obj: Any) -> list[Any]:
    """BIM windows and doors hosted by ``obj``."""
    return [o for o in obj.InList if getattr(getattr(o, "Proxy", None), "Type", None)
            == "Window" and obj in (getattr(o, "Hosts", None) or [])]  # fmt: skip


def _v(p: Any) -> Vec:
    return (float(p[0]), float(p[1]), float(p[2]))


def _at(tgt: dict[str, Any], u: float, v: float, w: float = 0.0) -> Vec:
    o, ex, ey, n = (_v(tgt[k]) for k in ("origin", "ex", "ey", "n"))
    return (o[0] + ex[0] * u + ey[0] * v + n[0] * w, o[1] + ex[1] * u + ey[1] * v + n[1] * w,
            o[2] + ex[2] * u + ey[2] * v + n[2] * w)  # fmt: skip


def _cut_box(obj: Any, tgt: dict[str, Any], r: list[float]) -> Any:
    """The box in ``obj.Subtractions`` that makes the opening ``r`` (u0, u1, v0, v1)."""
    import FreeCAD as App

    c = _at(tgt, (r[0] + r[1]) / 2, (r[2] + r[3]) / 2)
    for b in getattr(obj, "Subtractions", None) or []:
        if b.TypeId != "Part::Box":
            continue
        shape = b.Shape.copy()
        parent = b.getParentGeoFeatureGroup()
        if parent is not None:
            from freecad.aedis.members import _global_placement

            shape.Placement = _global_placement(parent).multiply(shape.Placement)
        if shape.isInside(App.Vector(*c), 0.5, True):
            return b
    return None


def _opening(obj: Any, tgt: dict[str, Any], r: list[float]) -> Any:
    """What makes the opening ``r`` of ``obj``: an Aedis cut box, or a BIM window or door
    hosted by it whose box contains the opening's centre; None if neither."""
    import FreeCAD as App

    box = _cut_box(obj, tgt, r)
    if box is not None:
        return box
    c = App.Vector(*_at(tgt, (r[0] + r[1]) / 2, (r[2] + r[3]) / 2))
    for w in _hosted(obj):
        shapes = []
        # the volume the window or door cuts from its host (older FreeCAD: its own shape)
        with contextlib.suppress(Exception):
            shapes.append(w.Proxy.getSubVolume(w))
        shapes.append(w.Shape)
        for sh in shapes:
            if sh is None or sh.isNull() or not sh.BoundBox.isValid():
                continue
            bb = sh.BoundBox
            bb.enlarge(float(tgt["thickness"]) + 50.0)
            if bb.isInside(c):
                return w
    return None


def _surface_problems(doc: Any, c: dict[str, Any]) -> list[str]:
    tgt = c["target"]
    if c["action"] == "add":
        if tgt.get("outline"):
            return []
        if tgt["a"] <= tgt["thickness"] or tgt["b"] <= tgt["thickness"]:
            return [f"{c['element']}: smaller than its thickness, not drawn"]
        return []
    if c["action"] != "redraw":
        return []
    obj = doc.getObject(c["object"])
    if obj is None:
        return [f"{c['object']}: not in the document any more"]
    out = []
    kind = _surface_kind(obj)
    thick = abs(tgt["thickness"] - tgt["old_thickness"]) > 0.5
    if kind is None:
        out.append(f"{c['object']}: not a BIM wall or a BIM structure: change it by hand")
    elif thick and kind == "box":
        dims = [float(obj.Length), float(obj.Width), float(obj.Height)]
        if min(abs(d - tgt["old_thickness"]) for d in dims) > 0.5:
            out.append(f"{c['object']}: its thickness is not one of its box sizes: change it "
                       "by hand")  # fmt: skip
    elif thick and kind == "extruded" and abs(float(obj.Height) - tgt["old_thickness"]) > 0.5:
        out.append(f"{c['object']}: not extruded by its thickness: change it by hand")
    if tgt.get("move") and kind is not None and getattr(obj, "Base", None) is not None:
        out.append(f"{c['object']}: drawn on a base object: move it by hand")
    if tgt.get("move"):
        tgt0 = {**tgt, "origin": list(_sub(_v(tgt["origin"]), _v(tgt["move"])))}
    else:
        tgt0 = tgt
    for r in tgt["uncut"]:
        if _opening(obj, tgt0, r) is None:
            out.append(f"{c['object']}: an opening removed in the analysis model is neither "
                       "an Aedis cut nor a BIM window or door: remove it by hand")  # fmt: skip
    return out


def _new_cut(doc: Any, tgt: dict[str, Any], r: list[float], t: float, parent: Any) -> Any:
    b = doc.addObject("Part::Box", "AedisOpening")
    b.Length, b.Width, b.Height = r[1] - r[0], r[3] - r[2], 3.0 * t + 100.0
    start = _at(tgt, r[0], r[2], -(1.5 * t + 50.0))
    b.Placement = _placement(start, (_v(tgt["ex"]), _v(tgt["ey"]), _v(tgt["n"])), parent)
    b.Visibility = False
    return b


def _recentre(doc: Any, obj: Any, centre: Vec, along: list[Vec]) -> None:
    """Move ``obj`` so that the centre of its shape is at ``centre`` along the ``along``
    directions (global): FreeCAD's boxes start at 0 or are centred depending on their
    type, and a wall grows from its base line by its alignment."""
    import FreeCAD as App

    doc.recompute()
    now = obj.Shape.BoundBox.Center
    d = _sub(centre, (now.x, now.y, now.z))
    move = (0.0, 0.0, 0.0)
    for a in along:
        k = _dot(d, a)
        move = (move[0] + a[0] * k, move[1] + a[1] * k, move[2] + a[2] * k)
    vec = App.Vector(*move)
    parent = obj.getParentGeoFeatureGroup()
    if parent is not None:
        from freecad.aedis.members import _global_placement

        vec = _global_placement(parent).Rotation.inverted().multVec(vec)
    pl = obj.Placement
    pl.Base = pl.Base + vec
    obj.Placement = pl


def _draw_surface(doc: Any, c: dict[str, Any]) -> Any:
    import Arch

    tgt = c["target"]
    t = float(tgt["thickness"])
    if c["action"] == "add" and tgt.get("outline"):
        import FreeCAD as App
        import Part

        pts = [App.Vector(*_at(tgt, u, v, -t / 2)) for u, v in tgt["outline"]]
        base = doc.addObject("Part::Feature", "AedisOutline")
        base.Shape = Part.Face(Part.makePolygon([*pts, pts[0]]))
        base.Visibility = False
        obj = Arch.makeStructure(base, height=t)
        obj.Normal = App.Vector(*_v(tgt["n"]))
        obj.IfcType = "Slab" if tgt["role"] == "slab" else "Wall"
        cu = sum(u for u, _ in tgt["outline"]) / 4
        cv = sum(v for _, v in tgt["outline"]) / 4
        _recentre(doc, obj, _at(tgt, cu, cv), [_v(tgt["n"])])
        obj.Label = f"Aedis {c['element']}"
        obj.Material = _material(doc, tgt["material"], "rc")
        parent = None
    elif c["action"] == "add":
        obj = Arch.makeStructure(length=tgt["a"], width=tgt["b"], height=t)
        obj.IfcType = "Slab" if tgt["role"] == "slab" else "Wall"
        # box sizes along the placement's X, Y, Z; its offsets depend on the type
        obj.Placement = _placement(_at(tgt, 0.0, 0.0), (_v(tgt["ex"]), _v(tgt["ey"]),
                                                        _v(tgt["n"])), None)  # fmt: skip
        _recentre(doc, obj, _at(tgt, tgt["a"] / 2, tgt["b"] / 2),
                  [_v(tgt["ex"]), _v(tgt["ey"]), _v(tgt["n"])])  # fmt: skip
        obj.Label = f"Aedis {c['element']}"
        obj.Material = _material(doc, tgt["material"], "rc")
        parent = None
    else:
        obj = doc.getObject(c["object"])
        parent = obj.getParentGeoFeatureGroup()
        if tgt.get("move"):  # the object, its cuts and its windows and doors
            import FreeCAD as App

            d = App.Vector(*_v(tgt["move"]))
            for o in [obj, *(getattr(obj, "Subtractions", None) or []), *_hosted(obj)]:
                par = o.getParentGeoFeatureGroup()
                if par is not None:
                    from freecad.aedis.members import _global_placement

                    dl = _global_placement(par).Rotation.inverted().multVec(d)
                else:
                    dl = d
                pl = o.Placement
                pl.Base = pl.Base + dl
                o.Placement = pl
            doc.recompute()
        t0 = float(tgt["old_thickness"])
        if abs(t - t0) > 0.5:
            mid = obj.Shape.BoundBox.Center
            if _surface_kind(obj) == "wall":
                obj.Width = t
            elif _surface_kind(obj) == "extruded":
                obj.Height = t
            else:
                dims = {"Length": float(obj.Length), "Width": float(obj.Width),
                        "Height": float(obj.Height)}  # fmt: skip
                setattr(obj, min(dims, key=lambda k: abs(dims[k] - t0)), t)
            _recentre(doc, obj, (mid.x, mid.y, mid.z), [_v(tgt["n"])])  # same mid-surface
        subs = list(getattr(obj, "Subtractions", None) or [])
        for r in tgt["uncut"]:
            b = _opening(obj, tgt, r)
            if b in subs:
                subs = [x for x in subs if x is not b]
                obj.Subtractions = subs
            base = getattr(b, "Base", None)
            doc.removeObject(b.Name)
            if base is not None and not base.InList:  # the window's sketch
                doc.removeObject(base.Name)
    subs = list(getattr(obj, "Subtractions", None) or [])
    for r in tgt["cut"]:
        subs.append(_new_cut(doc, tgt, r, t, parent))
    if tgt["cut"]:
        obj.Subtractions = subs
    return obj


def apply_changes(doc: Any, changes: list[dict[str, Any]]) -> list[str]:
    """Draw ``changes`` in ``doc`` (all or nothing, one Undo step); returns what was done.
    Raises ValueError listing what cannot be drawn."""
    bad = problems(doc, changes)
    if bad:
        raise ValueError("Cannot be drawn automatically:\n" + "\n".join(bad))
    presets = _presets() if any(c.get("target", {}).get("kind") == "steel" for c in changes) else {}
    done: list[str] = []
    doc.openTransaction("Aedis: redraw the changed members, slabs and walls")
    try:
        for c in changes:
            if c.get("target", {}).get("kind") == "surface":
                obj = _draw_surface(doc, c)
                done.append(
                    f"{'Added ' + obj.Name + ': ' if c['action'] == 'add' else 'Redrawn '}"
                    f"{c['text']}"
                )
            elif c["action"] == "redraw":
                _draw(doc, doc.getObject(c["object"]), c["target"], presets)
                done.append(f"Redrawn {c['text']}")
            elif c["action"] == "add":
                obj = _draw(doc, None, c["target"], presets)
                obj.Label = f"Aedis {c['element']}"
                obj.Material = _material(doc, c["target"]["material"], c["target"]["kind"])
                done.append(f"Added {obj.Name}: {c['text']}")
            elif c["action"] == "remove":
                obj = doc.getObject(c["object"])
                cuts = [b for b in getattr(obj, "Subtractions", None) or []
                        if b.Name.startswith("AedisOpening")]  # fmt: skip
                doc.removeObject(c["object"])
                for b in cuts:  # the boxes Aedis cut its openings with
                    if not b.InList:
                        doc.removeObject(b.Name)
                done.append(f"Deleted {c['object']}")
        doc.recompute()
    except Exception:
        doc.abortTransaction()
        raise
    doc.commitTransaction()
    return done


__all__ = [
    "GEOMETRY_OPS",
    "apply_changes",
    "freecad_profile",
    "local_axes",
    "model_changes",
    "problems",
    "remaining_edits",
    "surface_changes",
]
