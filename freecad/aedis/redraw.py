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

Nothing is changed until the user has seen the list and agreed; then everything is drawn
in one step that Edit > Undo takes back. If one change cannot be drawn, none is (the
FreeCAD model and the kept changes stay as they are). Once drawn, the geometry changes
are in the FreeCAD model, so they are taken out of the changes kept in the document (the
loads, supports, releases… stay). Slabs and walls are not redrawn.

The comparison (:func:`model_changes`) is plain Python; drawing needs FreeCAD.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from typing import Any

TOL_MM = 1.0
#: turned when the depth direction differs by more than this [deg]
TOL_DEG = 0.5
#: operations that change the geometry: dropped from the kept changes once drawn
GEOMETRY_OPS = frozenset({"add_node", "move_node", "remove_nodes", "add_member",
                          "remove_members", "set_section", "copy_section"})  # fmt: skip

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
    return out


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


def apply_changes(doc: Any, changes: list[dict[str, Any]]) -> list[str]:
    """Draw ``changes`` in ``doc`` (all or nothing, one Undo step); returns what was done.
    Raises ValueError listing what cannot be drawn."""
    bad = problems(doc, changes)
    if bad:
        raise ValueError("Cannot be drawn automatically:\n" + "\n".join(bad))
    presets = _presets() if any(c.get("target", {}).get("kind") == "steel" for c in changes) else {}
    done: list[str] = []
    doc.openTransaction("Aedis: redraw changed members")
    try:
        for c in changes:
            if c["action"] == "redraw":
                _draw(doc, doc.getObject(c["object"]), c["target"], presets)
                done.append(f"Redrawn {c['text']}")
            elif c["action"] == "add":
                obj = _draw(doc, None, c["target"], presets)
                obj.Label = f"Aedis {c['element']}"
                obj.Material = _material(doc, c["target"]["material"], c["target"]["kind"])
                done.append(f"Added {obj.Name}: {c['text']}")
            elif c["action"] == "remove":
                doc.removeObject(c["object"])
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
]
