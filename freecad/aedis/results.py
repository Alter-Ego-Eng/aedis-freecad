# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: 2026 Alter Ego Engineering
"""Put the results of the Aedis server back on the FreeCAD objects.

Each checked object gets read-only properties in the group "Aedis": status, utilisation
η = E_d/R_d, governing check and load combination, every check, the DRAFT status, the
SHA-256 of the DRAFT report and the disclaimer. Objects are found by IFC GlobalId or by
object name; results with no matching object are listed, never guessed.

Colours (a display aid only): green (η = 0) to yellow (0.75) to orange (1.0); red when any
check fails; grey when not checked. "Clear results" removes the properties and restores
the colours.

Footings sized by the server are drawn as plain boxes in the group "Aedis footings": green
when they pass, red when they fail. They are a DRAFT proposal, not BIM objects; "Clear
results" deletes them.
"""

from __future__ import annotations

from typing import Any

PROPERTY_GROUP = "Aedis"
PROPERTIES: dict[str, tuple[str, str]] = {
    "AedisStatus": ("App::PropertyString", "PASS / FAIL / NOT CHECKED (DRAFT)"),
    "AedisUtilisation": ("App::PropertyFloat", "Highest utilisation eta = E_d/R_d"),
    "AedisGoverningCheck": ("App::PropertyString", "Check with the highest eta"),
    "AedisCombination": ("App::PropertyString", "Governing load combination"),
    "AedisChecks": ("App::PropertyStringList", "Every check: name, eta, status, combination"),
    "AedisReportStatus": ("App::PropertyString", "Always DRAFT until an engineer signs it"),
    "AedisReportSHA256": ("App::PropertyString", "Digest of the DRAFT report"),
    "AedisReportPath": ("App::PropertyString", "DRAFT report file"),
    "AedisDisclaimer": ("App::PropertyString", "Aedis disclaimer"),
}
#: original colours, restored by clear_results: document name -> object name -> colour
_ORIGINAL: dict[str, dict[str, Any]] = {}


def utilisation_colour(eta: float | None, status: str) -> tuple[float, float, float]:
    """RGB in [0, 1]."""
    if status == "FAIL":
        return (0.85, 0.0, 0.0)
    if status != "PASS" or eta is None:
        return (0.6, 0.6, 0.6)
    e = min(max(eta, 0.0), 1.0)
    if e <= 0.75:
        return (round(0.2 + 0.75 * e / 0.75, 6), 0.75, 0.2)
    return (0.95, round(0.75 - 0.3 * (e - 0.75) / 0.25, 6), 0.2)


def _check_lines(checks: dict[str, Any]) -> list[str]:
    out = []
    for name, c in checks.items():
        eta = "-" if c.get("eta") is None else f"{c['eta']:.3f}"
        comb = f" ({c['combination']})" if c.get("combination") else ""
        out.append(f"{name}: eta {eta} {c.get('status', '')}{comb}")
    return out


def annotate(
    doc: Any, elements: dict[str, Any], *, report_sha256: str, report_path: str, disclaimer: str
) -> dict[str, list[str]]:
    """Write the per-element results on the objects of ``doc``; colour them in the GUI."""
    idx: dict[str, Any] = {}
    for obj in doc.Objects:
        idx[obj.Name] = obj
        if gid := getattr(obj, "GlobalId", "") or "":
            idx[gid] = obj
    done: list[str] = []
    missing: list[str] = []
    for eid, e in elements.items():
        obj = idx.get(str(e.get("source_id") or ""))
        if obj is None:
            missing.append(eid)
            continue
        for prop, (ptype, text) in PROPERTIES.items():
            if prop not in obj.PropertiesList:
                obj.addProperty(ptype, prop, PROPERTY_GROUP, text)
            obj.setEditorMode(prop, 1)  # read-only
        eta = e.get("eta")
        obj.AedisStatus = str(e.get("status", ""))
        obj.AedisUtilisation = float("nan") if eta is None else float(eta)
        obj.AedisGoverningCheck = str(e.get("governing_check") or "")
        obj.AedisCombination = str(e.get("combination") or "")
        obj.AedisChecks = _check_lines(e.get("checks") or {})
        obj.AedisReportStatus = "DRAFT"
        obj.AedisReportSHA256 = report_sha256
        obj.AedisReportPath = report_path
        obj.AedisDisclaimer = disclaimer
        vo = getattr(obj, "ViewObject", None)
        if vo is not None and hasattr(vo, "ShapeColor"):
            _ORIGINAL.setdefault(doc.Name, {}).setdefault(obj.Name, vo.ShapeColor)
            vo.ShapeColor = utilisation_colour(None if eta is None else float(eta), obj.AedisStatus)
        done.append(obj.Name)
    return {"annotated": done, "unmatched": missing}


FOOTING_GROUP = "AedisFootings"


def draw_footings(doc: Any, footings: list[dict[str, Any]]) -> list[str]:
    """Draw ``footings`` (from frame3d_foundations: centre_mm, angle_deg, B_m, L_m, h_m,
    top_z_mm) as boxes in a new group, replacing the previous ones; returns their names."""
    import FreeCAD as App

    _remove_footings(doc)
    group = doc.addObject("App::DocumentObjectGroup", FOOTING_GROUP)
    group.Label = "Aedis footings (DRAFT)"
    names = []
    for f in footings:
        box = doc.addObject("Part::Box", "AedisFooting")
        box.Label = f"{f['id']} {f['B_m']:.2f}x{f['L_m']:.2f}x{f['h_m']:.2f} m (DRAFT)"
        length, width, h = f["L_m"] * 1e3, f["B_m"] * 1e3, f["h_m"] * 1e3
        box.Length, box.Width, box.Height = length, width, h
        rot = App.Rotation(App.Vector(0, 0, 1), float(f["angle_deg"]))
        c = App.Vector(f["centre_mm"][0], f["centre_mm"][1], float(f["top_z_mm"]))
        box.Placement = App.Placement(c + rot.multVec(App.Vector(-length / 2, -width / 2, -h)), rot)
        box.addProperty("App::PropertyString", "AedisStatus", PROPERTY_GROUP, "PASS / FAIL (DRAFT)")
        box.AedisStatus = str(f.get("status", ""))
        box.setEditorMode("AedisStatus", 1)
        vo = getattr(box, "ViewObject", None)
        if vo is not None and hasattr(vo, "ShapeColor"):
            vo.ShapeColor = (0.2, 0.75, 0.2) if f.get("status") == "PASS" else (0.85, 0.0, 0.0)
        group.addObject(box)
        names.append(box.Name)
    doc.recompute()
    return names


def _remove_footings(doc: Any) -> int:
    group = doc.getObject(FOOTING_GROUP)
    if group is None:
        return 0
    names = [o.Name for o in group.Group]
    for n in names:
        doc.removeObject(n)
    doc.removeObject(FOOTING_GROUP)
    return len(names)


def clear_results(doc: Any) -> int:
    """Remove the Aedis result properties and the drawn footings and restore the
    colours; returns the count of objects cleaned."""
    n = _remove_footings(doc)
    saved = _ORIGINAL.pop(doc.Name, {})
    for obj in doc.Objects:
        props = [p for p in PROPERTIES if p in getattr(obj, "PropertiesList", [])]
        for p in props:
            obj.removeProperty(p)
        if props:
            n += 1
        vo = getattr(obj, "ViewObject", None)
        if obj.Name in saved and vo is not None:
            vo.ShapeColor = saved[obj.Name]
    return n
