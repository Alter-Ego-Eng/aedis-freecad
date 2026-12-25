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

Curved slabs and walls (Aedis register FEA3D-21), the shapes the import reads: a
vertical wall on a circular arc (arcs at the bottom and the top, vertical straight ends),
a slab curved in plan (plane, sides straight or circular arcs) and a dome (the
sphere through its corners, edge points and centre point, all within 5 mm of it, bounded
by the planes of its four edge arcs). One added in the analysis model is drawn as a solid
(a BIM wall or a BIM structure on it); one whose thickness or openings changed, or that
the edits moved, has its solid rebuilt from its FreeCAD geometry (moved by the edits) with
the new thickness about the same middle surface and the openings of the analysis model,
when it is a BIM wall or structure on a plain solid with no windows, doors or cuts (a slab
extruded from its outline face takes a new thickness as its height). Openings are cut in
walls (rectangles in angle and height) and in level slabs that are annular sectors (polar
rectangles about the centre of their arcs, as the import reads them) and in domes (the
vertical prism on the plan rectangle through the two corners, sides parallel to the
dome's sides in plan: the spherical rectangle the import reads, 2026-12-25); openings in
other slabs curved in plan, and other curved shapes, are listed to be changed by hand.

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
#: a dome is redrawn as a sphere when its points are this close to one [mm] (the 5 mm
#: of aedis.bim_parser.surfaces)
DOME_TOL_MM = 5.0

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
        if curved:  # FEA3D-21
            if m is not None:
                seen.add(str(m.get("guid") or m.get("label")))
            c = _curved_change(sf, m, corners, holes, moves, model, tol_mm)
            if c is not None:
                out.append(c)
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


def _sphere(pts: list[Vec], tol: float) -> tuple[Vec, float] | None:
    """(centre, radius) of the sphere through ``pts`` (least squares), or None when a
    point is more than ``tol`` from it."""
    import numpy as np

    X = np.array(pts, dtype=float)
    o = X.mean(axis=0)
    Y = X - o
    A = np.c_[2 * Y, np.ones(len(Y))]
    sol, *_ = np.linalg.lstsq(A, (Y * Y).sum(axis=1), rcond=None)
    r2 = float(sol[3] + sol[:3] @ sol[:3])
    if not np.all(np.isfinite(sol)) or r2 <= 0:
        return None
    r = float(np.sqrt(r2))
    if float(np.max(np.abs(np.linalg.norm(Y - sol[:3], axis=1) - r))) > tol:
        return None
    c = sol[:3] + o
    return (float(c[0]), float(c[1]), float(c[2])), r


def _polar(corners: list[Vec], eps: list[Any], tol: float) -> Vec | None:
    """The centre of a level slab that is an annular sector (two opposite edges arcs
    about one centre, the other two straight on lines through it): the openings of such a
    slab are polar rectangles about that centre (``members._polar_holes``); else None."""
    z = corners[0][2]
    if any(abs(p[2] - z) > tol for p in [*corners, *(q for q in eps if q is not None)]):
        return None
    arcs = [i for i in range(4) if eps[i] is not None]
    if len(arcs) != 2 or arcs[1] - arcs[0] != 2:
        return None
    c0, c1 = (_arc_frame(corners[i], eps[i], corners[(i + 1) % 4])[0] for i in arcs)
    if not _same(c0, c1, tol):
        return None
    for j in (arcs[0] + 1, arcs[1] + 1):
        a, b = corners[j % 4], corners[(j + 1) % 4]
        d = _sub(b, a)
        if abs(_cross(_sub(a, c0), d)[2]) > tol * _norm(d):
            return None
    return c0


def curved_shape(corners: list[Vec], eps: list[Any], centre: Any = None,
                 tol: float = TOL_MM) -> tuple[str, list[Vec], list[Any]] | None:  # fmt: skip
    """("wall" | "slab" | "dome", corners, edge points) rolled so that a wall's arcs are
    edges 0 (bottom) and 2 (top), for the curved shapes that can be drawn (module doc);
    None for another shape."""
    if centre is not None:  # a dome on four arcs (a sphere: _curved_target)
        if any(p is None for p in eps):
            return None
        return "dome", corners, eps
    pts = [*corners, *(p for p in eps if p is not None)]
    o, _ex, _ey, n = _frame(corners)
    if all(abs(_dot(_sub(_v(p), o), n)) <= tol for p in pts):
        return "slab", corners, eps
    for k in range(4):
        c = corners[k:] + corners[:k]
        e = eps[k:] + eps[:k]
        if e[1] is not None or e[3] is not None or e[0] is None or e[2] is None:
            continue
        dz = c[3][2] - c[0][2]
        up = (0.0, 0.0, dz)
        same = [(c[3], c[0]), (c[2], c[1]), (e[2], e[0])]
        if dz > tol and all(_same(_sub(_v(a), _v(b)), up, tol) for a, b in same):
            return "wall", c, e
    return None


def _curved_target(shp: tuple[str, list[Vec], list[Any]], centre: Any,
                   holes: list[tuple[Vec, Vec]], t: float, role: str,
                   tol: float) -> dict[str, Any] | str:  # fmt: skip
    """The drawing target of a curved shape, or why it cannot be drawn."""
    tgt: dict[str, Any] = {"kind": "surface", "curved": shp[0],
                           "corners": [list(p) for p in shp[1]],
                           "edge_points": [None if p is None else list(p) for p in shp[2]],
                           "thickness": t, "openings": [[list(a), list(b)] for a, b in holes],
                           "role": role}  # fmt: skip
    if shp[0] == "dome":
        sph = _sphere([*shp[1], *shp[2], _v(centre)], DOME_TOL_MM)
        if sph is None:
            return "a doubly curved surface that is not a sphere"
        for a, b in holes:
            box = _plan_box(shp[1], a, b)
            if box is None or box[1] - box[0] <= tol or box[3] - box[2] <= tol:
                return "an opening of the dome with no area in plan"
        tgt["sphere"] = [list(sph[0]), sph[1]]
        tgt["centre_point"] = list(_v(centre))
    elif shp[0] == "slab" and holes and _polar(shp[1], shp[2], tol) is None:
        return "openings in a curved slab that is not a level annular sector"
    return tgt


def _curved_change(sf: dict[str, Any], m: dict[str, Any] | None, corners: list[Vec],
                   holes: list[tuple[Vec, Vec]], moves: list[tuple[Vec, Vec]],
                   model: dict[str, Any], tol: float) -> dict[str, Any] | None:  # fmt: skip
    """The change of a curved slab or wall (module doc), or None when nothing changed."""
    eps = [None if p is None else _v(p) for p in sf.get("edge_points") or [None] * 4]
    name = None if m is None else str(m.get("label"))
    manual = {"action": "manual", "object": name, "element": sf["id"]}
    t1 = float(sf["thickness"])
    if m is None:
        shp = curved_shape(corners, eps, sf.get("centre_point"), tol)
        got = "a shape Aedis does not draw" if shp is None else _curved_target(
            shp, sf.get("centre_point"), holes, t1, sf["role"], tol)  # fmt: skip
        if isinstance(got, str):
            return {**manual, "text": f"curved {sf['role']} {sf['id']}: {got}: draw it by hand "
                                      "in FreeCAD"}  # fmt: skip
        tgt = {**got, "material": _class(model, str(sf["material_id"]))}
        return {"action": "add", "object": None, "element": sf["id"], "target": tgt,
                "text": f"new curved {sf['role']} {sf['id']}: {t1:.0f} mm thick"
                        + (f", {len(holes)} opening(s)" if holes else "")}  # fmt: skip
    deltas = [_sub(p, next((a for a, b in moves if _same(b, p, tol)), p)) for p in corners]
    delta = deltas[0]
    if any(not _same(d_, delta, tol) for d_ in deltas):
        return {**manual, "text": f"{name}: its corners were moved differently by the edits "
                                  "(reshaped): change it by hand"}  # fmt: skip
    mc = [_v(p) for p in m["corners"]]
    me = [None if p is None else _v(p) for p in m.get("edge_points") or [None] * 4]

    def mv(p: Vec) -> Vec:
        return (p[0] + delta[0], p[1] + delta[1], p[2] + delta[2])

    old = [(mv(_v(a)), mv(_v(b))) for a, b in m.get("openings") or []]

    dome = m.get("centre_point") is not None and sf.get("centre_point") is not None
    plan_c = [mv(p) for p in mc]

    def same_hole(h: tuple[Vec, Vec], g: tuple[Vec, Vec]) -> bool:
        if dome:  # either diagonal of the same spherical rectangle (FEA3D-21)
            bh, bg = _plan_box(plan_c, *h), _plan_box(plan_c, *g)
            return bh is not None and bg is not None and max(
                abs(x - y) for x, y in zip(bh, bg, strict=True)) <= tol  # fmt: skip
        return (_same(h[0], g[0], tol) and _same(h[1], g[1], tol)) or (
            _same(h[0], g[1], tol) and _same(h[1], g[0], tol)
        )

    new = [h for h in holes if not any(same_hole(h, g) for g in old)]
    gone = [g for g in old if not any(same_hole(h, g) for h in holes)]
    t0 = float(m["thickness"])
    what = []
    if _norm(delta) > tol:
        what.append(f"moved by ({delta[0]:.0f}, {delta[1]:.0f}, {delta[2]:.0f}) mm")
    if abs(t1 - t0) > 0.5:
        what.append(f"thickness {t0:.0f} → {t1:.0f} mm")
    if new:
        what.append(f"{len(new)} opening(s) added")
    if gone:
        what.append(f"{len(gone)} opening(s) removed")
    if not what:
        return None
    mcp = m.get("centre_point")
    centre = None if mcp is None else mv(_v(mcp))
    shp = curved_shape([mv(p) for p in mc], [None if p is None else mv(p) for p in me], centre)
    got = "a shape Aedis does not redraw" if shp is None else _curved_target(
        shp, centre, holes, t1, sf["role"], tol)  # fmt: skip
    if isinstance(got, str):
        return {**manual, "text": f"{name}: curved, {', '.join(what)}: {got}: change it by "
                                  "hand"}  # fmt: skip
    tgt = {**got, "only_thickness": what == [f"thickness {t0:.0f} → {t1:.0f} mm"]}
    return {
        "action": "redraw",
        "object": name,
        "element": sf["id"],
        "target": tgt,
        "text": f"{name}: {', '.join(what)}",
    }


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
    if tgt.get("curved"):
        if c["action"] != "redraw":
            return []
        obj = doc.getObject(c["object"])
        if obj is None:
            return [f"{c['object']}: not in the document any more"]
        base = getattr(obj, "Base", None)
        if (
            tgt["curved"] == "slab"
            and _surface_kind(obj) == "extruded"
            and tgt.get("only_thickness")
        ):  # a face extruded by its thickness
            return []
        plain = (getattr(getattr(obj, "Proxy", None), "Type", None) in ("Wall", "Structure")
                 and base is not None and base.TypeId == "Part::Feature"
                 and bool(base.Shape.Solids) and not getattr(obj, "Subtractions", None)
                 and not getattr(obj, "Additions", None) and not _hosted(obj)
                 and obj.Placement.isIdentity())  # fmt: skip
        return [] if plain else [f"{c['object']}: curved, not a BIM wall or structure on a "
                                 "plain solid (or it has windows, doors or cuts): change it "
                                 "by hand"]  # fmt: skip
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


def _arc_frame(a: Vec, m: Vec, b: Vec) -> tuple[Vec, float, float, float, float]:
    """(centre, radius, start angle, sweep (signed), z) of the plan arc a → m → b (all at
    one level)."""
    ax, ay, bx, by, mx, my = a[0], a[1], b[0], b[1], m[0], m[1]
    d = 2 * (ax * (my - by) + mx * (by - ay) + bx * (ay - my))
    ux = ((ax**2 + ay**2) * (my - by) + (mx**2 + my**2) * (by - ay)
          + (bx**2 + by**2) * (ay - my)) / d  # fmt: skip
    uy = ((ax**2 + ay**2) * (bx - mx) + (mx**2 + my**2) * (ax - bx)
          + (bx**2 + by**2) * (mx - ax)) / d  # fmt: skip
    r = math.hypot(ax - ux, ay - uy)
    f0, fm, f1 = (math.atan2(p[1] - uy, p[0] - ux) for p in (a, m, b))
    sw = (f1 - f0) % (2 * math.pi)
    if (fm - f0) % (2 * math.pi) > sw:
        sw -= 2 * math.pi
    return (ux, uy, a[2]), r, f0, sw, a[2]


def _sector(c: Vec, r0: float, r1: float, f0: float, f1: float, z0: float, z1: float) -> Any:
    """Solid annular sector r0 – r1, angles f0 → f1 (either way), z0 to z1."""
    import FreeCAD as App
    import Part

    def p(r: float, f: float) -> Any:
        return App.Vector(c[0] + r * math.cos(f), c[1] + r * math.sin(f), z0)

    fm = (f0 + f1) / 2
    w = Part.Wire([Part.Arc(p(r1, f0), p(r1, fm), p(r1, f1)).toShape(),
                   Part.makeLine(p(r1, f1), p(r0, f1)),
                   Part.Arc(p(r0, f1), p(r0, fm), p(r0, f0)).toShape(),
                   Part.makeLine(p(r0, f0), p(r1, f0))])  # fmt: skip
    return Part.Face(w).extrude(App.Vector(0, 0, z1 - z0))


def _polar_cut(solid: Any, c: Vec, f0: float, sw: float, r0: float, r1: float,
               a: Vec, b: Vec, za: float, zb: float) -> Any:  # fmt: skip
    """``solid`` less the polar rectangle about ``c`` with opposite corners ``a`` and
    ``b`` (their angles taken within the sweep f0 → f0 + sw), radii r0 – r1, z za – zb."""
    s = 1 if sw > 0 else -1
    lo, hi = sorted(((math.atan2(q[1] - c[1], q[0] - c[0]) - f0) * s) % (2 * math.pi)
                    for q in (a, b))  # fmt: skip
    return solid.cut(_sector(c, r0, r1, f0 + s * lo, f0 + s * hi, za, zb))


def _plan_box(corners: list[Vec], a: Vec, b: Vec) -> tuple[float, float, float, float] | None:
    """(s0, s1, r0, r1) [mm]: the plan rectangle (parallelogram) with opposite corners
    ``a`` and ``b`` and sides along the dome's first two sides in plan (corner 0 → 1 and
    0 → 3), as distances along them from corner 0; None for a degenerate outline. An
    opening of a dome is the part of it inside the vertical prism on it (FEA3D-21: the
    rectangle of the surface's parameters through the two corners)."""
    p0 = corners[0]
    d0 = (corners[1][0] - p0[0], corners[1][1] - p0[1])
    d1 = (corners[3][0] - p0[0], corners[3][1] - p0[1])
    det = d0[0] * d1[1] - d0[1] * d1[0]
    l0, l1 = math.hypot(*d0), math.hypot(*d1)
    if abs(det) <= 1e-9 * l0 * l1:
        return None

    def sr(q: Vec) -> tuple[float, float]:
        w = (q[0] - p0[0], q[1] - p0[1])
        return ((w[0] * d1[1] - w[1] * d1[0]) / det * l0, (d0[0] * w[1] - d0[1] * w[0]) / det * l1)

    (sa, ra), (sb, rb) = sr(a), sr(b)
    return min(sa, sb), max(sa, sb), min(ra, rb), max(ra, rb)


def _dome_solid(tgt: dict[str, Any]) -> Any:
    """The spherical shell of ``tgt["sphere"]`` (radius ± t/2) on the side of the plane
    of each edge arc where the centre point is, the piece through the centre point, less
    the vertical prism of each opening (:func:`_plan_box`)."""
    import FreeCAD as App
    import Part

    P = [_v(p) for p in tgt["corners"]]
    E = [_v(p) for p in tgt["edge_points"]]
    c, r = _v(tgt["sphere"][0]), float(tgt["sphere"][1])
    t = float(tgt["thickness"])
    inside = _v(tgt["centre_point"])
    cv = App.Vector(*c)
    solid = Part.makeSphere(r + t / 2, cv).cut(Part.makeSphere(r - t / 2, cv))
    big = 4.0 * (r + t)
    for i in range(4):
        a, m, b = P[i], E[i], P[(i + 1) % 4]
        nn = _unit(_cross(_sub(m, a), _sub(b, a)))
        if _dot(_sub(inside, a), nn) < 0:
            nn = _scale(nn, -1.0)
        rot = App.Rotation(App.Vector(0, 0, 1), App.Vector(*nn))
        box = Part.makeBox(big, big, big)  # the half-space on the inner side of the plane
        box.Placement = App.Placement(
            App.Vector(*a) - rot.multVec(App.Vector(big / 2, big / 2, 0)), rot
        )
        solid = solid.common(box)
    # the prism of the four planes also cuts the far side of the sphere: keep the dome
    cp = App.Vector(*inside)
    solid = min(solid.Solids, key=lambda x: x.distToShape(Part.Vertex(cp))[0])
    if tgt.get("openings"):
        p0 = P[0]
        u0, u1 = _unit((P[1][0] - p0[0], P[1][1] - p0[1], 0.0)), _unit(
            (P[3][0] - p0[0], P[3][1] - p0[1], 0.0))  # fmt: skip
        bb = solid.BoundBox
        z0, h = bb.ZMin - t - 100.0, bb.ZLength + 2 * t + 200.0
        for a, b in tgt["openings"]:
            box = _plan_box(P, _v(a), _v(b))
            assert box is not None  # checked by _curved_target
            s0, s1, r0, r1 = box

            def at(s_: float, r_: float) -> Any:
                return App.Vector(p0[0] + u0[0] * s_ + u1[0] * r_,
                                  p0[1] + u0[1] * s_ + u1[1] * r_, z0)  # fmt: skip

            ring = [at(s0, r0), at(s1, r0), at(s1, r1), at(s0, r1)]
            prism = Part.Face(Part.makePolygon([*ring, ring[0]])).extrude(App.Vector(0, 0, h))
            solid = solid.cut(prism)
    return solid


def curved_solid(tgt: dict[str, Any]) -> Any:
    """The solid of a curved wall, slab or dome target (module doc), openings cut."""
    import FreeCAD as App
    import Part

    if tgt["curved"] == "dome":
        return _dome_solid(tgt)
    P = [_v(p) for p in tgt["corners"]]
    E = [None if p is None else _v(p) for p in tgt["edge_points"]]
    t = float(tgt["thickness"])
    if tgt["curved"] == "wall":
        c, r, f0, sw, z0 = _arc_frame(P[0], E[0], P[1])  # type: ignore[arg-type]
        z1 = P[3][2]
        solid = _sector(c, r - t / 2, r + t / 2, f0, f0 + sw, z0, z1)
        for a, b in tgt.get("openings") or []:
            za, zb = sorted((float(a[2]), float(b[2])))
            solid = _polar_cut(solid, c, f0, sw, r - t, r + t, a, b, za, zb)
        return solid
    edges = []
    for i in range(4):
        a, b = App.Vector(*P[i]), App.Vector(*P[(i + 1) % 4])
        edges.append(Part.makeLine(a, b) if E[i] is None
                     else Part.Arc(a, App.Vector(*E[i]), b).toShape())  # type: ignore[misc]  # fmt: skip
    face = Part.Face(Part.Wire(edges))
    n = face.normalAt(0, 0)
    n.normalize()
    solid = face.extrude(n * t).translated(n * (-t / 2))
    if tgt.get("openings"):  # polar rectangles about the centre of the arcs (level slab)
        k = next(i for i in range(4) if E[i] is not None)
        c, _r, f0, sw, z = _arc_frame(P[k], E[k], P[(k + 1) % 4])  # type: ignore[arg-type]
        for a, b in tgt["openings"]:
            ra, rb = sorted(math.hypot(q[0] - c[0], q[1] - c[1]) for q in (a, b))
            solid = _polar_cut(solid, c, f0, sw, ra, rb, a, b, z - t, z + t)
    return solid


def _draw_curved(doc: Any, c: dict[str, Any]) -> Any:
    import Arch

    tgt = c["target"]
    solid = curved_solid(tgt)
    if c["action"] == "add":
        base = doc.addObject("Part::Feature", "AedisCurved")
        base.Shape = solid
        base.Visibility = False
        if tgt["curved"] == "wall":
            obj = Arch.makeWall(base)
        else:
            obj = Arch.makeStructure(base)
            obj.IfcType = "Slab"
        obj.Label = f"Aedis {c['element']}"
        obj.Material = _material(doc, tgt["material"], "rc")
        return obj
    obj = doc.getObject(c["object"])
    if tgt["curved"] == "slab" and _surface_kind(obj) == "extruded" and tgt.get("only_thickness"):
        mid = obj.Shape.BoundBox.Center
        obj.Height = float(tgt["thickness"])
        n = _frame([_v(p) for p in tgt["corners"]])[3]
        _recentre(doc, obj, (mid.x, mid.y, mid.z), [n])
        return obj
    base = obj.Base
    parent = base.getParentGeoFeatureGroup()
    if parent is not None:
        from freecad.aedis.members import _global_placement

        solid = solid.transformGeometry(_global_placement(parent).inverse().toMatrix())
    base.Placement = type(base.Placement)()
    base.Shape = solid
    return obj


def _draw_surface(doc: Any, c: dict[str, Any]) -> Any:
    import Arch

    tgt = c["target"]
    if tgt.get("curved"):
        return _draw_curved(doc, c)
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
    "curved_shape",
    "curved_solid",
    "freecad_profile",
    "local_axes",
    "model_changes",
    "problems",
    "remaining_edits",
    "surface_changes",
]
