# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: 2026 Alter Ego Engineering
"""Masonry buildings drawn in FreeCAD, checked with the Aedis masonry pushover.

1. :func:`read_masonry` reads the BIM walls whose material is a masonry (named masonry,
   brick, stone, muratura…): the plan line of the middle surface, the base and top
   elevations, the thickness and the rectangular openings (doors, windows);
2. :func:`masonry_edits` turns them into the changes that build the analysis model:
   walls stacked on the same plan line become one wall with a floor level at the top
   of each piece (and a thickness per storey when it changes), every wall gets a level
   wherever another wall ends, the openings are measured along the wall; one masonry
   per FreeCAD material, with the values the engineer gives (Circolare 2019 Tab. C8.5.I
   type and knowledge level, or their own); one floor per level over the plan rectangle
   of the walls that reach it, of the type the engineer gives; the floor and roof loads
   in load cases (self-weight of the walls included);
3. :func:`run` uploads an empty model, applies those changes with ``project_edit`` and
   runs ``masonry_pushover`` (capacity curves, N2 verification, safety index ζ_E).

Nothing is guessed: what cannot be read or placed is listed, and the engineer's values
are required. DRAFT results for the responsible engineer.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import math
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from .members import MASONRY_RE, _material_names, is_concrete, mid_surface

#: Circolare 2019 Tab. C8.5.I masonry types (existing Italian masonry), as the server names them
CIRCOLARE_TYPES: list[tuple[str, str]] = [
    ("rubble_irregular", "Irregular rubble stone (pebbles, erratic stones)"),
    ("roughly_cut_stone", "Roughly cut stone, leaves of uneven thickness"),
    ("split_stone_good", "Split stone with good bond"),
    ("soft_stone_irregular", "Irregular soft stone (tuff, calcarenite…)"),
    ("soft_stone_regular", "Regular soft stone blocks (tuff, calcarenite…)"),
    ("squared_stone_blocks", "Squared stone blocks"),
    ("solid_brick_lime", "Solid bricks and lime mortar"),
    ("hollow_brick_cement", "Semi-solid bricks and cement mortar"),
]
FLOOR_TYPES: list[tuple[str, str]] = [
    ("rigid", "Rigid (RC or composite slab)"),
    ("timber_as_built", "Timber, single boarding (as built)"),
    ("timber_retrofit_1", "Timber, retrofitted (second boarding)"),
    ("timber_retrofit_2", "Timber, retrofitted (RC topping)"),
]
#: walls are matched, and levels merged, within this distance [mm]
TOL_MM = 10.0


def material_label(obj: Any) -> str:
    """The name of the object's material (the first one named)."""
    names = [n for n in _material_names(obj) if n]
    return names[0] if names else ""


def is_masonry(obj: Any) -> bool:
    return not is_concrete(obj) and any(MASONRY_RE.search(n) for n in _material_names(obj))


def read_wall(obj: Any, tol_mm: float = 1.0) -> dict[str, Any] | str:
    """One masonry wall piece, or why it cannot be read."""
    got = mid_surface(obj, tol_mm)
    if isinstance(got, str):
        return got
    corners, t, holes = got
    zs = [c[2] for c in corners]
    plan: list[list[float]] = []
    for c in corners:
        if all(math.dist(c[:2], p) > tol_mm for p in plan):
            plan.append([float(c[0]), float(c[1])])
    if len(plan) != 2 or max(zs) - min(zs) < tol_mm:
        return "not a vertical wall"
    start, end = sorted(plan)
    L = math.dist(start, end)
    ux, uy = (end[0] - start[0]) / L, (end[1] - start[1]) / L
    openings = []
    for a, b in holes:
        s = sorted(((p[0] - start[0]) * ux + (p[1] - start[1]) * uy) for p in (a, b))
        z = sorted((a[2], b[2]))
        openings.append([round(s[0], 1), round(s[1], 1), round(z[0], 1), round(z[1], 1)])
    return {"label": obj.Name, "guid": str(getattr(obj, "GlobalId", "") or obj.Name),
            "material": material_label(obj), "start": [round(v, 1) for v in start],
            "end": [round(v, 1) for v in end], "base_z": round(min(zs), 1),
            "top_z": round(max(zs), 1), "thickness": round(float(t), 1),
            "openings": sorted(openings)}  # fmt: skip


def read_masonry(doc: Any, tol_mm: float = 1.0) -> tuple[list[dict[str, Any]], list[str]]:
    """The masonry wall pieces of ``doc`` and the masonry objects skipped (with reasons)."""
    walls: list[dict[str, Any]] = []
    skipped: list[str] = []
    for obj in doc.Objects:
        kind = getattr(getattr(obj, "Proxy", None), "Type", None)
        if kind not in ("Structure", "Wall") or not is_masonry(obj):
            continue
        if kind == "Structure" and getattr(obj, "IfcType", None) not in (
            "Wall",
            "Wall Standard Case",
        ):
            skipped.append(f"{obj.Name}: masonry, but not a wall")
            continue
        item = read_wall(obj, tol_mm)
        if isinstance(item, str):
            skipped.append(f"{obj.Name}: {item}")
        else:
            walls.append(item)
    return walls, skipped


def _cluster(values: Sequence[float]) -> list[float]:
    """Distinct values, those within TOL_MM taken as the lowest of them."""
    out: list[float] = []
    for v in sorted(values):
        if not out or v - out[-1] > TOL_MM:
            out.append(v)
    return out


def _snap(v: float, levels: Sequence[float]) -> float:
    return min(levels, key=lambda lv: abs(lv - v))


def masonry_edits(walls: Sequence[Mapping[str, Any]], values: Mapping[str, Any]
                  ) -> tuple[list[dict[str, Any]], list[str], list[str]]:  # fmt: skip
    """(changes that build the model, notes on how it was built, problems). ``values``:
    ``materials`` {FreeCAD material name: masonry values of ``add_masonry_material``};
    ``floor_type`` (and ``E1_MPa``, ``E2_MPa`` for timber floors, ``span``);
    ``floor_g1_kN_m2``, ``floor_g2_kN_m2``, ``floor_q_kN_m2``, ``use_category``,
    ``roof_g1_kN_m2``, ``roof_g2_kN_m2``, ``roof_q_kN_m2``. Problems block the check."""
    problems: list[str] = []
    notes: list[str] = []
    if not walls:
        return [], notes, ["no masonry walls"]
    levels = _cluster([w["top_z"] for w in walls])
    bases = _cluster([w["base_z"] for w in walls])
    # stacks: pieces on the same plan line, bottom up
    lines: list[list[Mapping[str, Any]]] = []
    for w in sorted(walls, key=lambda w: w["base_z"]):
        for ln in lines:
            if (math.dist(ln[0]["start"], w["start"]) <= TOL_MM
                    and math.dist(ln[0]["end"], w["end"]) <= TOL_MM):  # fmt: skip
                ln.append(w)
                break
        else:
            lines.append([w])
    mats: dict[str, str] = {}
    given = values.get("materials") or {}
    edits: list[dict[str, Any]] = []
    for name in sorted({w["material"] for w in walls}):
        if name not in given:
            problems.append(f"no masonry values for the material '{name}'")
            continue
        mats[name] = f"M{len(mats) + 1}"
        edits.append({"op": "add_masonry_material", "id": mats[name], **given[name]})
        notes.append(f"masonry {mats[name]}: FreeCAD material '{name}'")
    floors_at: dict[float, list[list[float]]] = {}
    for ln in lines:
        wid = ln[0]["label"]
        names = ", ".join(p["label"] for p in ln)
        if len({p["material"] for p in ln}) > 1:
            problems.append(f"{names}: one wall line with different materials (give the "
                            "walls of one line the same material)")  # fmt: skip
            continue
        gap = [b for a, b in itertools.pairwise(ln) if abs(b["base_z"] - a["top_z"]) > TOL_MM]
        if gap:
            problems.append(f"{names}: the pieces of this wall line do not stand on each other")
            continue
        base = _snap(ln[0]["base_z"], bases)
        top = _snap(ln[-1]["top_z"], levels)
        lv = [z for z in levels if base + TOL_MM < z <= top]
        thick = [next(p["thickness"] for p in ln if p["base_z"] - TOL_MM < z <= p["top_z"] + TOL_MM)
                 for z in lv]  # fmt: skip
        if ln[0]["material"] not in mats:
            continue
        op: dict[str, Any] = {"op": "add_masonry_wall", "id": wid,
                              "material_id": mats[ln[0]["material"]],
                              "thickness_mm": thick[0], "start_mm": ln[0]["start"],
                              "end_mm": ln[0]["end"], "levels_mm": lv, "base_z_mm": base}  # fmt: skip
        if len(set(thick)) > 1:
            op["storey_thickness_mm"] = thick
        edits.append(op)
        if len(ln) > 1:
            notes.append(f"wall {wid}: FreeCAD walls {names} on one line")
        k = 0
        for p in ln:
            for s0, s1, z0, z1 in p["openings"]:
                k += 1
                edits.append({"op": "add_wall_opening", "wall_id": wid, "id": f"{wid}_O{k}",
                              "s0_mm": s0, "s1_mm": s1, "z0_mm": z0, "z1_mm": z1})  # fmt: skip
        for z in lv:
            floors_at.setdefault(z, []).extend([ln[0]["start"], ln[0]["end"]])
    ftype = values.get("floor_type")
    if ftype is None:
        problems.append("no floor type")
    top = max(floors_at) if floors_at else None
    floor_ids: dict[float, str] = {}
    for z in sorted(floors_at):
        pts = floors_at[z]
        x0, x1 = min(p[0] for p in pts), max(p[0] for p in pts)
        y0, y1 = min(p[1] for p in pts), max(p[1] for p in pts)
        if x1 - x0 < TOL_MM or y1 - y0 < TOL_MM:
            problems.append(f"level {z:g} mm: the walls are all on one line, no floor to "
                            "span between them")  # fmt: skip
            continue
        fid = f"F{len(floor_ids) + 1}"
        floor_ids[z] = fid
        fl: dict[str, Any] = {"op": "add_masonry_floor", "id": fid, "z_mm": z,
                              "floor_type": ftype or "rigid",
                              "corners_mm": [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]}  # fmt: skip
        for k in ("E1_MPa", "E2_MPa", "span"):
            if values.get(k) is not None:
                fl[k] = values[k]
        edits.append(fl)
        notes.append(f"floor {fid} at {z:g} mm{' (roof)' if z == top else ''}: the plan "
                     f"rectangle of the walls reaching it, {(x1 - x0) / 1000:g} × "
                     f"{(y1 - y0) / 1000:g} m")  # fmt: skip
    floors = [fid for z, fid in floor_ids.items() if z != top]
    roof = [floor_ids[top]] if top in floor_ids else []
    edits.append({"op": "add_load_case", "id": "G1", "name": "self-weight", "category": "G",
                  "masonry_self_weight": True})  # fmt: skip
    edits.append({"op": "add_load_case", "id": "G2", "name": "finishes", "category": "G2"})
    edits.append({"op": "add_load_case", "id": "Q", "name": "imposed, floors", "category": "Q",
                  "variable_type": values.get("use_category") or "A"})  # fmt: skip
    edits.append({"op": "add_load_case", "id": "QR", "name": "imposed, roof", "category": "Q",
                  "variable_type": "H"})  # fmt: skip
    for case, key, ids in (("G1", "floor_g1_kN_m2", floors), ("G2", "floor_g2_kN_m2", floors),
                           ("Q", "floor_q_kN_m2", floors), ("G1", "roof_g1_kN_m2", roof),
                           ("G2", "roof_g2_kN_m2", roof), ("QR", "roof_q_kN_m2", roof)):  # fmt: skip
        q = float(values.get(key) or 0.0)
        if q > 0 and ids:
            edits.append({"op": "add_floor_load", "case": case, "floor_ids": ids,
                          "q_kN_m2": -q})  # fmt: skip
    return edits, notes, problems


def folder(walls: Any, values: Any, seismic: Any) -> str:
    text = json.dumps({"walls": walls, "values": values, "seismic": seismic}, sort_keys=True)
    return f"freecad-masonry/{hashlib.sha256(text.encode()).hexdigest()[:16]}"


def run(cloud: Any, walls: list[dict[str, Any]], values: dict[str, Any],
        progress: Callable[[str], None] = lambda _m: None) -> dict[str, Any]:  # fmt: skip
    """Build the masonry model and run the pushover; ``values`` as :func:`masonry_edits`
    plus ``country``, ``seismic`` (NTC: a_g, F_0, T_C_star, soil, topography; EN: a_gR,
    ground, importance), ``gamma_M`` (EN, existing masonry) and ``main_only``."""
    edits, notes, problems = masonry_edits(walls, values)
    if problems:
        raise ValueError("The masonry model cannot be built:\n" + "\n".join(problems))
    base = folder(walls, values, values.get("seismic"))
    progress("Building the masonry model…")
    cloud.upload(json.dumps({"name": "Masonry building from FreeCAD"}), f"{base}/model.json")
    ed = cloud.call("project_edit", {"project_path": f"{base}/model.json", "edits": edits,
                                     "note": "masonry walls read from the FreeCAD document"})  # fmt: skip
    progress("Pushover analysis of the walls (this can take several minutes)…")
    args: dict[str, Any] = {"project_path": f"{base}/model.json",
                            "report_path": f"{base}/masonry.md",
                            "seismic": values["seismic"], "country": values["country"],
                            "main_only": bool(values.get("main_only"))}  # fmt: skip
    if values.get("gamma_M") is not None:
        args["gamma_M"] = values["gamma_M"]
    po = cloud.call("masonry_pushover", args)
    res = po["result"]
    progress("Reading the DRAFT report…")
    return {"verification": res, "report": cloud.read(res["report_path"]),
            "disclaimer": po.get("disclaimer", ""), "cached": bool(po.get("cached")),
            "changes": list((ed.get("result") or {}).get("changes") or []), "notes": notes}  # fmt: skip
