# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: 2026 Alter Ego Engineering
"""Read the beams and columns of a FreeCAD BIM document into the member list the Aedis
server takes (format ``aedis-members/1``).

Only what the calculation needs leaves the computer:

* the internal object name (e.g. ``Structure001``) and the IFC GlobalId, to put the
  results back on the right object; never the labels or the document name;
* the two end points of the structural axis, in mm, in global coordinates; for a curved
  beam, also the middle point of its arc;
* the section width b and depth h, measured on the solid; or, for a steel member drawn
  from one of FreeCAD's profiles (IPE, HEA, HEB, HEM, RHS, SHS, CHS), the profile name
  (e.g. ``HEB200``) and the direction of its web in space;
* the concrete class or steel grade found in the material name (e.g. ``C30/37``,
  ``S355``), not the name itself;
* the joint stiffness the user typed in the Aedis properties, if any;
* for a concrete wall or slab: the four corners of its middle surface, its thickness and
  two opposite corners of each opening; for a curved one, also a point of each curved
  edge of its middle surface.
* the nominal cover and exposure classes the IFC properties give, the roof flag of roof
  slabs, the site's country as an ISO code (not the address) and elevation, and the use
  categories the spaces suggest (letters only, not the space names): see ``context``.

A member is read only if it is a BIM ``Structure`` with IFC type Beam, Column or Member,
its axis lies inside its solid, and its solid is a rectangular prism along the axis (volume
b·h·L within 1 %) or a steel profile whose height matches the solid; every other object is
listed as skipped, with the reason. A concrete beam whose solid has cylindrical faces about
one axis is a curved beam: a ring beam or a beam curved in plan (vertical axis, h along
it) or an arch (any other axis, h radial in the plane of the arc, sent as "depth_dir"): its
two axis points (Nodes, set by the user) on a circle about that axis in a plane across it,
its end face a b × h rectangle, volume = b·h × arc length within 1 %. Curved steel
profiles are not read from FreeCAD (an Arch structure swept along an arc is built flat by
headless FreeCAD 1.0); they come through IFC.

A wall or slab (a BIM ``Wall``, or a ``Structure`` with IFC type Slab or Wall) is read if
its material is concrete (a class such as ``C30/37`` or the word "concrete" in its name:
a wall with no material may be a partition) and its solid has a constant thickness: two
large parallel faces, volume = area × thickness within 1 %, a four-sided outline (a
rectangle, or any plane quadrilateral with straight sides) and rectangular openings
(windows, doors, shafts), which are sent as two opposite corners.

Curved walls and slabs: a wall on a circular arc — two coaxial vertical cylindrical faces,
plane ends, top, bottom and opening reveals, volume = angle × mean radius × thickness ×
height less its openings within 1 % — with openings that are rectangles in angle and
height (two opposite corners on the middle surface); and a slab whose plane outline has
four sides, straight or circular arcs; openings only in an annular sector (two arcs about one
centre, radial sides), as polar rectangles about the same centre; and a dome: the shell
between two concentric spherical faces with plane sides, its outer face bounded by four
circular arcs, sent with its centre point and points of its middle surface
(the sphere of the mean radius) for the server to check its shape, and openings that
are spherical rectangles (vertical sides parallel in plan to the dome's sides), sent as
two opposite corners on the middle surface. The middle surface of a wall is
the cylinder of the mean radius; each curved edge is sent with its middle point.
"""

from __future__ import annotations

import math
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


def curved_mid_surface(obj: Any, tol_mm: float = 1.0) -> dict[str, Any] | str | None:
    """For a curved wall or slab (module doc): {"corners", "thickness", "edge_points"} in
    global mm; a reason when it is curved but cannot be read; None when it is not curved
    (read by :func:`mid_surface`)."""
    shape = obj.Shape
    if not shape.Solids or not shape.Faces:
        return None
    parent = obj.getParentGeoFeatureGroup()
    m = _global_placement(parent) if parent is not None else None
    big = max(shape.Faces, key=lambda f: f.Area)
    kind = type(big.Surface).__name__
    if kind == "Cylinder":
        got = _curved_wall(shape, tol_mm)
    elif kind == "Plane" and any(type(e.Curve).__name__ == "Circle" for e in big.OuterWire.Edges):
        got = _curved_slab(shape, big, tol_mm)
    elif kind == "Sphere":
        got = _dome(shape, tol_mm)
    else:
        return None
    if isinstance(got, str):
        return got
    corners, t, eps, *rest = got
    holes = rest[0] if rest else []
    centre, samples = (rest[1], rest[2]) if len(rest) > 2 else (None, [])
    if m is not None:
        corners = [m.multVec(p) for p in corners]
        eps = [None if p is None else m.multVec(p) for p in eps]
        holes = [(m.multVec(p), m.multVec(q)) for p, q in holes]
        centre = None if centre is None else m.multVec(centre)
        samples = [m.multVec(p) for p in samples]
    out = {"corners": [[p.x, p.y, p.z] for p in corners], "thickness": t,
           "edge_points": [None if p is None else [p.x, p.y, p.z] for p in eps]}  # fmt: skip
    if holes:
        out["openings"] = [[[p.x, p.y, p.z], [q.x, q.y, q.z]] for p, q in holes]
    if centre is not None:
        out["centre_point"] = [centre.x, centre.y, centre.z]
        out["surface_points"] = [[p.x, p.y, p.z] for p in samples]
    return out


def _four_arcs(w: Any, tol_mm: float) -> Any:
    """(corners, middle points of the sides) of a wire made of four circular arcs, in
    order around it, from its geometry: FreeCAD may split a side into several edges (the
    seam of a sphere) or give its curve no type, so the corners are the sharp turns
    (more than 5°) and each side is checked against the circle through its ends and its
    middle point (within ``tol_mm``); or a reason."""
    import itertools
    import math

    chain: list[list[Any]] = []
    edges = list(w.OrderedEdges)
    for i, e in enumerate(edges):
        # a seam (of a sphere) runs into the face and back: listed twice, not a side
        if e.Length <= tol_mm or any(e.isSame(x) for j, x in enumerate(edges) if j != i):
            continue
        chain.append(list(e.discretize(Number=17)))
    if len(chain) < 2:
        return "a dome must have four sides, each a circular arc"
    a0, a1, b0, b1 = chain[0][0], chain[0][-1], chain[1][0], chain[1][-1]
    if min((a0 - b0).Length, (a0 - b1).Length) < min((a1 - b0).Length, (a1 - b1).Length):
        chain[0].reverse()
    for k in range(1, len(chain)):
        if (chain[k][-1] - chain[k - 1][-1]).Length < (chain[k][0] - chain[k - 1][-1]).Length:
            chain[k].reverse()

    def turn(k: int) -> float:  # angle at the end of piece k
        u = chain[k][-1] - chain[k][-2]
        v = chain[(k + 1) % len(chain)][1] - chain[(k + 1) % len(chain)][0]
        return math.degrees(u.getAngle(v))

    ends = [k for k in range(len(chain)) if turn(k) > 5.0]
    if len(ends) != 4:
        return "a dome must have four sides, each a circular arc"
    corners, mids = [], []
    for i in range(4):
        k0, k1 = (ends[i - 1] + 1) % len(chain), ends[i]
        ks = list(range(k0, k1 + 1)) if k0 <= k1 else [*range(k0, len(chain)), *range(k1 + 1)]
        pts = [chain[ks[0]][0]] + [q for k in ks for q in chain[k][1:]]
        lens = [0.0]
        for q0, q1 in itertools.pairwise(pts):
            lens.append(lens[-1] + (q1 - q0).Length)
        j = min(range(len(pts)), key=lambda j: abs(lens[j] - lens[-1] / 2))
        A, M, B = pts[0], pts[j], pts[-1]
        a, b = A - B, M - B
        axb = a.cross(b)
        if axb.Length <= tol_mm * a.Length:
            return "a dome must have four sides, each a circular arc"
        cc = B + (b * a.dot(a) - a * b.dot(b)).cross(axb) * (1 / (2 * axb.dot(axb)))
        R = (A - cc).Length
        n = axb
        n.normalize()
        if any(abs((q - cc).Length - R) > tol_mm or abs((q - cc).dot(n)) > tol_mm for q in pts):
            return "a dome must have four sides, each a circular arc"
        h = (A - cc) + (B - cc)  # the middle of the arc (shorter than a half circle)
        if h.Length <= tol_mm:
            return "a dome must have four sides, each a circular arc"
        h.normalize()
        corners.append(A)
        mids.append(cc + h * R)
    return corners, mids


def _dome(shape: Any, tol_mm: float) -> Any:
    """(corners, thickness, edge points, [], centre point, points of the middle surface) of
    a dome: the shell between two concentric spherical faces with plane sides, its outer
    face bounded by four circular arcs; or a reason. The middle surface is the sphere of
    the mean radius, its outline halfway between the outer and inner outlines; the centre
    point is the point of it nearest the middle of the patch of its edges (the server
    checks the surface through them against the points)."""
    sph = [f for f in shape.Faces if type(f.Surface).__name__ == "Sphere"]
    if len(sph) != 2 or any(type(f.Surface).__name__ not in ("Plane", "Sphere")
                            for f in shape.Faces):  # fmt: skip
        return "a dome must have two spherical faces (outer and inner) and plane sides"
    c = sph[0].Surface.Center
    if (sph[1].Surface.Center - c).Length > tol_mm:
        return "the two spherical faces of a dome must have one centre"
    inner, outer = sorted(sph, key=lambda f: f.Surface.Radius)
    r0, r1 = inner.Surface.Radius, outer.Surface.Radius
    t, rm = r1 - r0, 0.5 * (r0 + r1)
    if t <= tol_mm:
        return "the two spherical faces of a dome must be apart"
    if abs(shape.Volume - t * (outer.Area + inner.Area) / 2) > 0.01 * shape.Volume:
        return "the solid is not a shell of constant thickness between its spherical faces"
    loops_out, loops_in = _loops(outer), _loops(inner)
    got = _four_arcs(loops_out[0], tol_mm)
    got_in = _four_arcs(loops_in[0], tol_mm)
    if isinstance(got, str):
        return got
    if isinstance(got_in, str):
        return got_in
    pts, arc_mids = got

    def mid(p: Any) -> Any:
        d = p - c
        d.normalize()
        return c + d * rm

    def between(p: Any, others: list[Any]) -> Any:  # halfway to the inner face's point
        q = min(others, key=lambda x: (x - p).Length)
        return (p + q) * 0.5

    # the outline of the middle surface lies halfway between the outer and inner outlines
    # (sides of any direction: vertical, radial)
    eps = [between(q, got_in[1]) for q in arc_mids]
    corners = [between(p, got_in[0]) for p in pts]
    x0 = eps[0] + eps[1] + eps[2] + eps[3]
    x0.multiply(0.5)
    q = corners[0] + corners[1] + corners[2] + corners[3]
    q.multiply(0.25)
    centre = mid(x0 - q)
    holes = _dome_holes(loops_out[1:], loops_in[1:], corners, tol_mm)
    if isinstance(holes, str):
        return holes
    u0, u1, v0, v1 = outer.ParameterRange
    samples = []
    for i in range(9):
        for j in range(9):
            p = outer.Surface.value(u0 + (u1 - u0) * i / 8, v0 + (v1 - v0) * j / 8)
            if outer.isInside(p, tol_mm, True):
                samples.append(mid(p))
    return corners, t, eps, holes, centre, samples


def _loops(face: Any) -> list[Any]:
    """The boundary loops of a spherical face as wires, the outline first: the seam of
    the sphere (an edge listed twice) and the degenerate edge at a pole left out, the
    other edges chained by their ends (a seam crossing an opening joins the opening and
    the outline into one FreeCAD wire)."""
    import Part

    edges = [e for w in face.Wires for e in w.OrderedEdges]
    keep = [e for i, e in enumerate(edges) if e.Length > 1e-6
            and not any(e.isSame(x) for j, x in enumerate(edges) if j != i)]  # fmt: skip
    wires = [Part.Wire(g) for g in Part.sortEdges(keep)] if keep else []
    return sorted(wires, key=lambda w: -w.BoundBox.DiagonalLength) or [face.OuterWire]


def _dome_holes(out_w: list[Any], in_w: list[Any], corners: list[Any], tol_mm: float) -> Any:
    """Openings of a dome (FEA3D-21): each a "spherical rectangle", the part of the shell
    inside a vertical prism whose sides are parallel in plan to the dome's sides (an inner
    wire of four circular arcs on each spherical face, the corners of the outer and inner
    faces one above the other). Sent as two opposite corners on the middle surface (halfway
    between the outer and inner corners): the one nearest the dome's first corner along
    its first two sides and the one farthest; the server takes the rectangle of its
    surface's parameters through them, which for a dome is that prism. ``out_w``,
    ``in_w``: the inner loops (:func:`_loops`) of the outer and inner spherical faces. Or
    a reason."""
    import FreeCAD

    why = ("an opening of a dome must be a spherical rectangle: vertical sides parallel "
           "in plan to the dome's sides (other shapes are not supported yet)")  # fmt: skip

    def plan(p: Any) -> Any:
        return FreeCAD.Vector(p.x, p.y, 0.0)

    d0, d1 = plan(corners[1] - corners[0]), plan(corners[3] - corners[0])
    det = d0.x * d1.y - d0.y * d1.x
    if abs(det) <= tol_mm * max(d0.Length, d1.Length):
        return why

    def sr(p: Any) -> tuple[float, float]:  # plan coordinates along d0, d1 (0 to 1)
        w = plan(p - corners[0])
        return ((w.x * d1.y - w.y * d1.x) / det, (d0.x * w.y - d0.y * w.x) / det)

    if len(out_w) != len(in_w):
        return why
    in_corners = []
    for w in in_w:
        got = _four_arcs(w, tol_mm)
        if isinstance(got, str):
            return why
        in_corners += got[0]
    holes = []
    for w in out_w:
        got = _four_arcs(w, tol_mm)
        if isinstance(got, str):
            return why
        mids = []
        for p in got[0]:
            q = min(in_corners, key=lambda x: (plan(x) - plan(p)).Length)
            if (plan(q) - plan(p)).Length > tol_mm:  # not one above the other
                return why
            mids.append((p + q) * 0.5)
        st = [sr(p) for p in mids]
        for k in range(4):  # each side along d0 or d1 in plan
            a, b = st[k], st[(k + 1) % 4]
            if min(abs(a[0] - b[0]) * d0.Length, abs(a[1] - b[1]) * d1.Length) > tol_mm:
                return why
        lo = min(range(4), key=lambda k: st[k][0] + st[k][1])
        hi = max(range(4), key=lambda k: st[k][0] + st[k][1])
        holes.append((mids[lo], mids[hi]))
    return holes


def _curved_wall(shape: Any, tol_mm: float) -> Any:
    """(corners, thickness, edge points) of a wall on a circular arc, or a reason."""
    import FreeCAD

    cyl = sorted((f for f in shape.Faces if type(f.Surface).__name__ == "Cylinder"),
                 key=lambda f: -f.Area)  # fmt: skip
    if len(cyl) != 2 or any(type(f.Surface).__name__ not in ("Plane", "Cylinder")
                            for f in shape.Faces):  # fmt: skip
        return ("a curved wall must have two cylindrical faces and plane ends, top, bottom "
                "and opening reveals (other shapes are not supported yet)")  # fmt: skip
    s1, s2 = cyl[0].Surface, cyl[1].Surface
    a = FreeCAD.Vector(s1.Axis)
    a.normalize()
    if abs(a.z) < 0.999:
        return "a curved wall must stand vertical (its cylinder axis vertical)"
    d = s2.Center - s1.Center
    if abs(abs(FreeCAD.Vector(s2.Axis).normalize().dot(a)) - 1) > 1e-9 or (
            d - a * d.dot(a)).Length > tol_mm:  # fmt: skip
        return "the two faces of a curved wall must be coaxial"
    r1, r2 = float(s1.Radius), float(s2.Radius)
    t, rm = abs(r1 - r2), 0.5 * (r1 + r2)
    if t <= tol_mm:
        return "the curved wall has no thickness"
    bb = shape.BoundBox
    zb, zt = bb.ZMin, bb.ZMax
    c = s1.Center

    def radial(p: Any) -> Any:
        r = p - c
        r = r - a * r.dot(a)
        r.normalize()
        return r

    u0, u1 = cyl[0].ParameterRange[:2]
    ends = [radial(s1.value(u, 0.0)) for u in (u0, u1, 0.5 * (u0 + u1))]
    ang = u1 - u0
    e0 = ends[0]
    ep = a.cross(e0)
    if ep.dot(ends[2]) < 0:  # angles grow from the first end through the middle
        ep = ep * -1.0

    def phi(p: Any) -> float:
        r = radial(p)
        return math.atan2(r.dot(ep), r.dot(e0)) % (2 * math.pi)

    def at(r: Any, z: float) -> Any:
        q = c + r * rm
        return FreeCAD.Vector(q.x, q.y, z)

    def at_phi(f: float, z: float) -> Any:
        return at(e0 * math.cos(f) + ep * math.sin(f), z)

    holes: list[Any] = []
    lost = 0.0
    for iw in cyl[0].Wires:  # openings: the inner wires of the larger face
        if iw.isSame(cyl[0].OuterWire):
            continue
        q = [v.Point for v in iw.Vertexes]
        fs, zs = [phi(p) for p in q], [p.z for p in q]
        f0, f1, z0, z1 = min(fs), max(fs), min(zs), max(zs)
        flat = all(min(abs(f - f0), abs(f - f1)) <= 1e-6 and min(abs(z - z0), abs(z - z1))
                   <= tol_mm for f, z in zip(fs, zs, strict=True))  # fmt: skip
        if len(q) != 4 or not flat or f1 - f0 <= 0 or z1 - z0 <= tol_mm:
            return ("an opening of the curved wall is not a rectangle in angle and height "
                    "(not supported yet)")  # fmt: skip
        holes.append((at_phi(f0, z0), at_phi(f1, z1)))
        lost += (f1 - f0) * rm * t * (z1 - z0)
    if abs(shape.Volume - (ang * rm * t * (zt - zb) - lost)) > 0.01 * shape.Volume:
        return "the curved wall is not of constant thickness and height"
    corners = [at(ends[0], zb), at(ends[1], zb), at(ends[1], zt), at(ends[0], zt)]
    return corners, t, [at(ends[2], zb), None, at(ends[2], zt), None], holes


def _curved_slab(shape: Any, big: Any, tol_mm: float) -> Any:
    """(corners, thickness, edge points) of a plane slab whose four-sided outline has
    circular arcs, or a reason."""
    n = big.normalAt(0, 0)
    n.normalize()
    w = big.OuterWire
    if len(w.Edges) != 4 or any(type(e.Curve).__name__ not in ("Line", "LineSegment", "Circle")
                                for e in w.Edges):  # fmt: skip
        return "a curved slab must have four sides, straight or circular arcs"
    opposite = [f for f in shape.Faces if f is not big
                and type(f.Surface).__name__ == "Plane"
                and abs(f.Area - big.Area) <= 0.01 * big.Area
                and f.normalAt(0, 0).dot(n) < -0.999]  # fmt: skip
    if not opposite:
        return "no opposite face of the same size"
    t = abs((opposite[0].Vertexes[0].Point - big.Vertexes[0].Point).dot(n))
    if t <= tol_mm or abs(shape.Volume - big.Area * t) > 0.01 * big.Area * t:
        return "the solid is not a plain slab of constant thickness"
    pts = [v.Point for v in w.OrderedVertexes]
    eps: list[Any] = []
    for k in range(4):
        a, b = pts[k], pts[(k + 1) % 4]
        e = next((e for e in w.Edges
                  if {_key(e.Vertexes[0].Point), _key(e.Vertexes[-1].Point)}
                  == {_key(a), _key(b)}), None)  # fmt: skip
        if e is None:
            return "the outline of the curved slab could not be followed"
        if type(e.Curve).__name__ == "Circle":
            eps.append(e.valueAt(0.5 * (e.FirstParameter + e.LastParameter)) - n * (t / 2))
        else:
            eps.append(None)
    holes = []
    inner = [x for x in big.Wires if not x.isSame(w)]
    if inner:
        got = _polar_holes(w, inner, n, tol_mm)
        if isinstance(got, str):
            return got
        holes = [(a - n * (t / 2), b - n * (t / 2)) for a, b in got]
    return [p - n * (t / 2) for p in pts], t, eps, holes


def _polar_holes(outer: Any, inner: list[Any], n: Any, tol_mm: float) -> Any:
    """Openings of a slab curved in plan (FEA3D-21): an annular sector (two arcs about
    one centre and two straight sides through it) with openings that are polar rectangles
    about the same centre (two arcs, two radial sides), which are rectangles in the
    parameters of the curved surface. Two opposite corners of each, or a reason."""
    arcs = [e for e in outer.Edges if type(e.Curve).__name__ == "Circle"]
    if len(arcs) != 2:
        return "openings in a curved slab: the slab must be an annular sector"
    c = arcs[0].Curve.Location
    if (arcs[1].Curve.Location - c).Length > tol_mm:
        return "openings in a curved slab: the slab must be an annular sector"

    def radial(e: Any) -> bool:  # a straight side on a line through the centre
        a, b = e.Vertexes[0].Point, e.Vertexes[-1].Point
        d = b - a
        return (a - c).cross(d).dot(n) ** 2 <= (tol_mm * d.Length) ** 2

    if not all(radial(e) for e in outer.Edges if not any(e.isSame(x) for x in arcs)):
        return "openings in a curved slab: the slab must be an annular sector"
    out = []
    for hw in inner:
        es = hw.Edges
        ha = [e for e in es if type(e.Curve).__name__ == "Circle"]
        hl = [e for e in es if not any(e.isSame(x) for x in ha)]
        if (len(es) != 4 or len(ha) != 2 or any((e.Curve.Location - c).Length > tol_mm for e in ha)
                or not all(radial(e) for e in hl)):  # fmt: skip
            return ("openings in a curved slab must be polar rectangles about the slab's "
                    "centre (two arcs and two radial sides)")  # fmt: skip
        a0 = ha[0].Vertexes[0].Point
        far = max((v.Point for v in ha[1].Vertexes), key=lambda q: (q - a0).Length)
        out.append((a0, far))
    return out


def _key(p: Any) -> tuple[int, int, int]:
    return round(p.x * 100), round(p.y * 100), round(p.z * 100)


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


def curved_member(obj: Any, start: Any, end: Any, tol_mm: float = 1.0) -> Any:
    """For a curved beam (module doc): (arc point, b, h, depth direction or None) in global
    mm; a reason when it is curved but cannot be read; None when its solid has no
    cylindrical face. About a vertical axis (in plan) h is along the axis; about any other
    axis (an arch) h is radial, in the plane of the arc, and its direction is returned."""
    import FreeCAD as App
    import Part

    shape = obj.Shape
    cyl = [f for f in shape.Faces if type(f.Surface).__name__ == "Cylinder"]
    if not cyl or not shape.Solids:
        return None
    parent = obj.getParentGeoFeatureGroup()
    m = _global_placement(parent) if parent is not None else App.Placement()
    s, e = m.inverse().multVec(start), m.inverse().multVec(end)  # in the shape's frame
    ax, c = App.Vector(cyl[0].Surface.Axis), App.Vector(cyl[0].Surface.Center)
    ax.normalize()

    def radial(p: Any) -> Any:
        v = p - c
        return v - ax * v.dot(ax)

    coaxial = all(App.Vector(f.Surface.Axis).cross(ax).Length <= 1e-6
                  and radial(f.Surface.Center).Length <= tol_mm for f in cyl)  # fmt: skip
    if not coaxial:
        return "a curved member must be curved about one axis"
    in_plan = abs(abs(ax.z) - 1.0) <= 1e-6
    rs, re = radial(s), radial(e)
    if abs(rs.Length - re.Length) > tol_mm or abs((e - s).dot(ax)) > tol_mm:
        return ("the axis points (Nodes) are not on one circle about the curved faces, in "
                "a plane across their axis")  # fmt: skip
    r = rs.Length
    phi = math.atan2(rs.cross(re).dot(ax), rs.dot(re))
    mid = None
    for half in (phi / 2, phi / 2 - math.copysign(math.pi, phi)):  # the arc inside the solid
        q = c + ax * (s - c).dot(ax) + App.Rotation(ax, math.degrees(half)).multVec(rs)
        if shape.isInside(q, tol_mm, True):
            mid, phi = q, 2 * half
            break
    if mid is None:
        return "the arc between the axis points is not inside the solid"
    tan = ax.cross(rs)
    tan.normalize()
    ends = [f for f in shape.Faces if type(f.Surface).__name__ == "Plane"
            and abs(f.normalAt(0, 0).dot(tan)) > 1 - 1e-6 and f.distToShape(Part.Vertex(s))[0] <= tol_mm]  # fmt: skip
    if len(ends) != 1:
        return "no plane end face across the axis at its start"
    pts = [v.Point for v in ends[0].Vertexes]
    if in_plan:
        h_dir, b_dir = _section_axes(tan, App.Vector)
    else:  # an arch: depth in the plane of the arc (radial), width along the axis
        h_dir, b_dir = App.Vector(rs), App.Vector(ax)
        h_dir.normalize()
    h = max(p.dot(h_dir) for p in pts) - min(p.dot(h_dir) for p in pts)
    b = max(p.dot(b_dir) for p in pts) - min(p.dot(b_dir) for p in pts)
    arc = r * abs(phi)
    rect = abs(ends[0].Area - b * h) <= VOLUME_RTOL * b * h
    if not rect or abs(shape.Volume - b * h * arc) > VOLUME_RTOL * b * h * arc:
        return "the solid is not a rectangular section along the arc of its axis"
    depth = None
    if not in_plan:
        depth = m.Rotation.multVec(radial(mid))
        depth.normalize()
    return m.multVec(mid), b, h, depth


def read_surface(obj: Any, kind: str, tol_mm: float = 1.0) -> dict[str, Any] | str:
    """The surface item of a concrete wall or slab, or why it is skipped."""
    if not is_concrete(obj) and any(MASONRY_RE.search(n) for n in _material_names(obj)):
        return ("masonry wall: the frame check covers concrete walls and slabs only "
                "(masonry buildings are checked with the Aedis masonry tools, which need "
                "the engineer's masonry values)")  # fmt: skip
    if not is_concrete(obj):
        return ("no concrete material (to include it, give it a material whose name says "
                "concrete and its class, e.g. C30/37)")  # fmt: skip
    curved = curved_mid_surface(obj, tol_mm)
    if isinstance(curved, str):
        return curved
    cls = concrete_class(obj)
    if curved is not None:
        return {"label": obj.Name, "guid": str(getattr(obj, "GlobalId", "") or obj.Name),
                "ifc_type": kind, **curved, "materials": [cls] if cls else ["concrete"]}  # fmt: skip
    got = mid_surface(obj, tol_mm)
    if isinstance(got, str):
        return got
    corners, t, holes = got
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
        curved = curved_member(obj, start, end, tol_mm) if steel is None else None
        if isinstance(curved, str):
            skipped.append(f"{name}: {curved}")
            continue
        if curved is not None:
            mid, b, h, depth_c = curved
            cls = concrete_class(obj)
            members.append({"label": name, "guid": str(getattr(obj, "GlobalId", "") or name),
                            "ifc_type": ifc_type, "start": [start.x, start.y, start.z],
                            "end": [end.x, end.y, end.z], "arc_point": [mid.x, mid.y, mid.z],
                            "b": b, "h": h, "materials": [cls] if cls else [],
                            **({"depth_dir": [depth_c.x, depth_c.y, depth_c.z]}
                               if depth_c is not None else {}),
                            **({"springs": springs} if springs else {})})  # fmt: skip
            continue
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
    from .context import document_hints, item_hints

    for items, surface in ((members, False), (surfaces, True)):
        for item in items:
            obj = doc.getObject(item["label"])
            if obj is not None:
                item.update(item_hints(obj, surface))
    return {
        "format": FORMAT,
        "name": "FreeCAD model",
        "members": members,
        "surfaces": surfaces,
        "skipped": skipped,
        **document_hints(doc),
    }, skipped
