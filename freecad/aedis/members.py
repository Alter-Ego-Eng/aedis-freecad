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
* the joint stiffness the user typed in the Aedis properties, if any;
* for a concrete wall or slab: the four corners of its middle surface, its thickness and
  two opposite corners of each opening.

A member is read only if it is a BIM ``Structure`` with IFC type Beam, Column or Member,
its axis lies inside its solid, and its solid is a rectangular prism along the axis (volume
b·h·L within 1 %) or a steel profile whose height matches the solid; every other object is
listed as skipped, with the reason.

A wall or slab (a BIM ``Wall``, or a ``Structure`` with IFC type Slab or Wall) is read if
its material is concrete (a class such as ``C30/37`` or the word "concrete" in its name:
a wall with no material may be a partition) and its solid has a constant thickness: two
large parallel faces, volume = area × thickness within 1 %, a four-sided outline (a
rectangle, or any plane quadrilateral with straight sides) and rectangular openings
(windows, doors, shafts), which are sent as two opposite corners.
"""

from __future__ import annotations

import re
from typing import Any

FORMAT = "aedis-members/1"
MEMBER_TYPES = ("Beam", "Column", "Member")
SURFACE_TYPES = ("Slab", "Wall")
CONCRETE_WORDS = ("concrete", "beton", "béton", "calcestruzzo", "hormigón", "hormigon", "betão")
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


def is_concrete(obj: Any) -> bool:
    low = " ".join(_material_names(obj)).lower()
    return concrete_class(obj) is not None or any(w in low for w in CONCRETE_WORDS)


def mid_surface(obj: Any, tol_mm: float = 1.0) -> tuple[list[list[float]], float, list[Any]] | str:
    """(four corners of the middle surface in global mm, thickness, openings as pairs of
    opposite corners), or why the object cannot be read. Openings are the parts missing
    from the rectangle around the main face; each must be a rectangle."""
    import Part

    shape = obj.Shape
    if not shape.Solids:
        return "no solid"
    parent = obj.getParentGeoFeatureGroup()
    m = _global_placement(parent) if parent is not None else None
    faces = [f for f in shape.Faces if type(f.Surface).__name__ == "Plane"]
    if not faces:
        return "no flat faces"
    big = max(faces, key=lambda f: f.Area)
    n = big.normalAt(0, 0)
    n.normalize()
    opposite = [f for f in faces if f is not big and abs(f.Area - big.Area) <= 0.01 * big.Area
                and f.normalAt(0, 0).dot(n) < -0.999]  # fmt: skip
    if not opposite:
        return "no opposite face of the same size"
    o = big.Vertexes[0].Point
    t = abs((opposite[0].Vertexes[0].Point - o).dot(n))
    if t <= tol_mm or abs(shape.Volume - big.Area * t) > 0.01 * big.Area * t:
        return "the solid is not a plain slab or wall of constant thickness"
    edge = max(big.OuterWire.Edges, key=lambda e: e.Length)
    u = edge.Vertexes[-1].Point - edge.Vertexes[0].Point
    u.normalize()
    v = n.cross(u)
    pts = [p.Point for p in big.Vertexes]
    us, vs = [(p - o).dot(u) for p in pts], [(p - o).dot(v) for p in pts]

    def at(a: float, b: float) -> Any:
        return o + u * a + v * b - n * (t / 2)  # on the middle surface

    rect = [at(min(us), min(vs)), at(max(us), min(vs)), at(max(us), max(vs)), at(min(us), max(vs))]
    holes: list[Any] = []
    quad = _quad(big, n, t, tol_mm)
    if isinstance(quad, str):
        return quad
    if quad is not None:  # a four-sided outline that is not a rectangle
        rect, holes = quad
    elif abs((max(us) - min(us)) * (max(vs) - min(vs)) - big.Area) > 1e-3 * big.Area:
        frame = Part.Face(
            Part.makePolygon([*(p + n * (t / 2) for p in rect), rect[0] + n * (t / 2)])
        )
        for part in frame.cut(big).Faces:
            pu = [(x.Point - o).dot(u) for x in part.Vertexes]
            pv = [(x.Point - o).dot(v) for x in part.Vertexes]
            if abs((max(pu) - min(pu)) * (max(pv) - min(pv)) - part.Area) > 1e-3 * part.Area + 1:
                return ("it has an opening or an outline that is not a rectangle (not "
                        "supported yet)")  # fmt: skip
            holes.append((at(min(pu), min(pv)), at(max(pu), max(pv))))
    if m is not None:
        rect = [m.multVec(p) for p in rect]
        holes = [(m.multVec(a), m.multVec(b)) for a, b in holes]
    return ([[p.x, p.y, p.z] for p in rect], t,
            [[[a.x, a.y, a.z], [b.x, b.y, b.z]] for a, b in holes])  # fmt: skip


def _quad(big: Any, n: Any, t: float, tol_mm: float) -> Any:
    """For an outline of four straight sides that is not a rectangle: (corners of the
    middle surface in the order around it, openings from the inner wires: rectangles with
    sides along the first side and across it); None for a rectangle or another outline;
    a reason when an opening is not such a rectangle."""
    import Part

    w = big.OuterWire
    if len(w.Edges) != 4 or any(type(e.Curve).__name__ not in ("Line", "LineSegment")
                                for e in w.Edges):  # fmt: skip
        return None
    pts = [v.Point for v in w.OrderedVertexes]
    a, b, d = pts[1] - pts[0], pts[2] - pts[1], pts[3] - pts[0]
    rect_like = abs(a.dot(d)) <= 1e-6 * a.Length * d.Length and abs((pts[2] - pts[3]).Length
                                                                    - a.Length) <= tol_mm  # fmt: skip
    if rect_like and abs(b.Length - d.Length) <= tol_mm:
        return None
    u = a.normalize()
    v = n.cross(u)
    o = pts[0]
    mid = [p - n * (t / 2) for p in pts]
    holes: list[Any] = []
    for iw in big.Wires:
        if iw.isSame(w):
            continue
        q = [x.Point for x in iw.Vertexes]
        pu, pv = [(x - o).dot(u) for x in q], [(x - o).dot(v) for x in q]
        if len(q) != 4 or abs((max(pu) - min(pu)) * (max(pv) - min(pv))
                              - Part.Face(iw).Area) > 1e-3 * Part.Face(iw).Area + 1:  # fmt: skip
            return ("it has an opening that is not a rectangle along its first side (not "
                    "supported yet)")  # fmt: skip
        holes.append((o + u * min(pu) + v * min(pv) - n * (t / 2),
                      o + u * max(pu) + v * max(pv) - n * (t / 2)))  # fmt: skip
    return mid, holes


#: words that mark a masonry material (English, Italian, French, German, Spanish)
MASONRY_RE = re.compile(r"masonry|brick|block|stone|muratura|mattoni|tufo|ma[cç]onnerie|"
                        r"brique|mauerwerk|ziegel|mamposter|ladrillo", re.IGNORECASE)  # fmt: skip


def read_surface(obj: Any, kind: str, tol_mm: float = 1.0) -> dict[str, Any] | str:
    """The surface item of a concrete wall or slab, or why it is skipped."""
    if not is_concrete(obj) and any(MASONRY_RE.search(n) for n in _material_names(obj)):
        return ("masonry wall: the frame check covers concrete walls and slabs only "
                "(masonry buildings are checked with the Aedis masonry tools, which need "
                "the engineer's masonry values)")  # fmt: skip
    if not is_concrete(obj):
        return ("no concrete material (to include it, give it a material whose name says "
                "concrete and its class, e.g. C30/37)")  # fmt: skip
    got = mid_surface(obj, tol_mm)
    if isinstance(got, str):
        return got
    corners, t, holes = got
    cls = concrete_class(obj)
    item = {"label": obj.Name, "guid": str(getattr(obj, "GlobalId", "") or obj.Name),
            "ifc_type": kind, "corners": corners, "thickness": t,
            "materials": [cls] if cls else ["concrete"]}  # fmt: skip
    if holes:
        item["openings"] = holes
    return item


def read_members(doc: Any, tol_mm: float = 1.0) -> tuple[dict[str, Any], list[str]]:
    """The member list of ``doc`` and the list of skipped objects (with reasons)."""
    import FreeCAD as App

    members: list[dict[str, Any]] = []
    surfaces: list[dict[str, Any]] = []
    skipped: list[str] = []
    for obj in doc.Objects:
        kind = getattr(getattr(obj, "Proxy", None), "Type", None)
        if kind not in ("Structure", "Wall"):
            continue
        ifc_type = getattr(obj, "IfcType", None)
        name = obj.Name
        if kind == "Wall" or ifc_type in SURFACE_TYPES:
            item = read_surface(obj, "Wall" if kind == "Wall" else str(ifc_type), tol_mm)
            if isinstance(item, str):
                skipped.append(f"{name}: {item}")
            else:
                surfaces.append(item)
            continue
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
        "surfaces": surfaces,
        "skipped": skipped,
    }, skipped
