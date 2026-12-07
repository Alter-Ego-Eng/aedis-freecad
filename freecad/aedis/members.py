# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: 2026 Alter Ego Engineering
"""Read the beams and columns of a FreeCAD BIM document into the member list the Aedis
server takes (format ``aedis-members/1``).

Only what the calculation needs leaves the computer:

* the internal object name (e.g. ``Structure001``) and the IFC GlobalId, to put the
  results back on the right object; never the labels or the document name;
* the two end points of the structural axis, in mm, in global coordinates;
* the section width b and depth h, measured on the solid; or, for a steel member drawn
  from one of FreeCAD's profiles (IPE, HEA, HEB, HEM, RHS, SHS, CHS), the profile name
  (e.g. ``HEB200``) and the direction of its web in space;
* the concrete class or steel grade found in the material name (e.g. ``C30/37``,
  ``S355``), not the name itself;
* the joint stiffness the user typed in the Aedis properties, if any.

A member is read only if it is a BIM ``Structure`` with IFC type Beam, Column or Member,
its axis lies inside its solid, and its solid is a rectangular prism along the axis (volume
b·h·L within 1 %) or a steel profile whose height matches the solid; every other object is
listed as skipped, with the reason.
"""

from __future__ import annotations

import re
from typing import Any

FORMAT = "aedis-members/1"
MEMBER_TYPES = ("Beam", "Column", "Member")
VOLUME_RTOL = 0.01
CLASS_RE = re.compile(r"C\s?(\d{2,3})\s?/\s?(\d{2,3})")
GRADE_RE = re.compile(r"\bS\s?(235|275|355|420|460)")
#: trailing "_" or "_001" FreeCAD adds to profile labels
LABEL_SUFFIX = re.compile(r"_\d*$")
#: Aedis properties (kN·m/rad, 0 = hinge) -> server keys
SPRING_PROPS = {
    "AedisSpringStartY": "spring_i_y",
    "AedisSpringEndY": "spring_j_y",
    "AedisSpringStartZ": "spring_i_z",
    "AedisSpringEndZ": "spring_j_z",
}


def _global_placement(obj: Any) -> Any:
    """Object placement composed with its containers' placements (App::Part)."""
    pl = obj.Placement
    parent = obj.getParentGeoFeatureGroup()
    while parent is not None:
        pl = parent.Placement.multiply(pl)
        parent = parent.getParentGeoFeatureGroup()
    return pl


def _global_points(obj: Any) -> list[Any]:
    """Vertices of the solid in global coordinates."""
    pts = [v.Point for v in obj.Shape.Vertexes]
    parent = obj.getParentGeoFeatureGroup()
    if parent is None:
        return pts
    m = _global_placement(parent)
    return [m.multVec(p) for p in pts]


def _section_axes(d: Any, vector: Any) -> tuple[Any, Any]:
    """(depth direction, width direction), perpendicular to the unit axis ``d``: depth
    along the most vertical direction (along global X for vertical members)."""
    z = vector(0, 0, 1)
    if abs(d.dot(z)) > 1.0 - 1e-6:
        h_dir = vector(1, 0, 0)
    else:
        h_dir = z - d * z.dot(d)
        h_dir.normalize()
    return h_dir, d.cross(h_dir)


def _material_names(obj: Any) -> list[str]:
    mats = []
    m = getattr(obj, "Material", None)
    if m is not None:
        mats.append(m)
        mats.extend(getattr(m, "Materials", None) or [])
    out = []
    for mat in mats:
        data = getattr(mat, "Material", None) or {}
        out += [str(getattr(mat, "Label", "") or ""), str(data.get("Name", "") or ""),
                str(data.get("StandardCode", "") or "")]  # fmt: skip
    return out


def concrete_class(obj: Any) -> str | None:
    """First concrete class (``C30/37``) in the names of the object's material(s)."""
    for name in _material_names(obj):
        if found := CLASS_RE.search(name):
            return f"C{found.group(1)}/{found.group(2)}"
    return None


def steel_grade(obj: Any) -> str | None:
    """First structural steel grade (``S355``) in the names of the object's material(s)."""
    for name in _material_names(obj):
        if found := GRADE_RE.search(name.upper()):
            return f"S{found.group(1)}"
    return None


def steel_profile(obj: Any, vector: Any) -> tuple[str, Any, float] | None:
    """(profile name, depth direction in the profile's plane, height) when the object is
    built from one of FreeCAD's profiles, else None. The depth is the axis of the profile
    whose extent is its Height (FreeCAD draws I sections with the web along the profile's
    Y and rectangular tubes with the height along X); none for a circular tube."""
    base = getattr(obj, "Base", None)
    if base is None or getattr(getattr(base, "Proxy", None), "Type", None) != "Profile":
        return None
    name = LABEL_SUFFIX.sub("", str(base.Label)).replace(" ", "")
    if hasattr(base, "OutsideDiameter"):
        return name, None, float(base.OutsideDiameter)
    height = float(getattr(base, "Height", 0.0))
    inv = base.Placement.inverse()
    pts = [inv.multVec(v.Point) for v in base.Shape.Vertexes]
    ext = [max(p[i] for p in pts) - min(p[i] for p in pts) for i in (0, 1)]
    on_x, on_y = (abs(e - height) <= 0.5 for e in ext)
    if hasattr(base, "FlangeThickness"):  # I/H: web along Y unless only X matches
        local = vector(1, 0, 0) if on_x and not on_y else vector(0, 1, 0)
    else:  # rectangular tube: height along X unless only Y matches
        local = vector(0, 1, 0) if on_y and not on_x else vector(1, 0, 0)
    return name, base.Placement.Rotation.multVec(local), height


def read_members(doc: Any, tol_mm: float = 1.0) -> tuple[dict[str, Any], list[str]]:
    """The member list of ``doc`` and the list of skipped objects (with reasons)."""
    import FreeCAD as App

    members: list[dict[str, Any]] = []
    skipped: list[str] = []
    for obj in doc.Objects:
        if getattr(getattr(obj, "Proxy", None), "Type", None) != "Structure":
            continue
        ifc_type = getattr(obj, "IfcType", None)
        name = obj.Name
        if ifc_type not in MEMBER_TYPES:
            skipped.append(f"{name}: IFC type {ifc_type}, not a beam, column or member")
            continue
        nodes = list(getattr(obj, "Nodes", []) or [])
        if len(nodes) < 2:
            skipped.append(f"{name}: no structural axis (Nodes)")
            continue
        gpl = _global_placement(obj)
        start, end = gpl.multVec(nodes[0]), gpl.multVec(nodes[-1])
        pts = _global_points(obj)
        if not pts:
            skipped.append(f"{name}: no solid")
            continue
        lo = [min(p[i] for p in pts) - tol_mm for i in range(3)]
        hi = [max(p[i] for p in pts) + tol_mm for i in range(3)]
        if not all(lo[i] <= q[i] <= hi[i] for q in (start, end) for i in range(3)):
            skipped.append(f"{name}: the structural axis lies outside the solid")
            continue
        length = (end - start).Length
        if length <= tol_mm:
            skipped.append(f"{name}: zero-length axis")
            continue
        d = (end - start) * (1.0 / length)
        props = set(getattr(obj, "PropertiesList", []) or [])
        springs = {key: float(getattr(obj, p)) for p, key in SPRING_PROPS.items() if p in props}
        steel = steel_profile(obj, App.Vector)
        if steel is not None:
            name_p, depth_local, height = steel
            item: dict[str, Any] = {"label": name, "guid": str(getattr(obj, "GlobalId", "") or name),
                                    "ifc_type": ifc_type, "start": [start.x, start.y, start.z],
                                    "end": [end.x, end.y, end.z], "profile": name_p}  # fmt: skip
            if depth_local is not None:
                depth = gpl.Rotation.multVec(depth_local)
                depth = depth - d * depth.dot(d)
                if depth.Length < 1e-6:
                    skipped.append(f"{name}: the profile is not across its axis")
                    continue
                depth.normalize()
                ext = max(p.dot(depth) for p in pts) - min(p.dot(depth) for p in pts)
                if abs(ext - height) > tol_mm + 0.5:
                    skipped.append(f"{name}: the solid ({ext:.1f} mm) does not match the "
                                   f"height of profile {name_p} ({height:g} mm)")  # fmt: skip
                    continue
                item["depth_dir"] = [depth.x, depth.y, depth.z]
            grade = steel_grade(obj)
            item["materials"] = [grade] if grade else []
            if springs:
                item["springs"] = springs
            members.append(item)
            continue
        h_dir, b_dir = _section_axes(d, App.Vector)
        h = max(p.dot(h_dir) for p in pts) - min(p.dot(h_dir) for p in pts)
        b = max(p.dot(b_dir) for p in pts) - min(p.dot(b_dir) for p in pts)
        volume = obj.Shape.Volume
        if abs(volume - b * h * length) > VOLUME_RTOL * b * h * length:
            skipped.append(f"{name}: the solid is not a rectangular prism along its axis")
            continue
        cls = concrete_class(obj)
        members.append(
            {
                "label": name,
                "guid": str(getattr(obj, "GlobalId", "") or name),
                "ifc_type": ifc_type,
                "start": [start.x, start.y, start.z],
                "end": [end.x, end.y, end.z],
                "b": b,
                "h": h,
                "materials": [cls] if cls else [],
                **({"springs": springs} if springs else {}),
            }
        )
    return {
        "format": FORMAT,
        "name": "FreeCAD model",
        "members": members,
        "skipped": skipped,
    }, skipped
