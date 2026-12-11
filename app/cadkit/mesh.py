"""Editing meshes without remodelling them, with manifold3d.

Everything takes and returns trimesh meshes in millimetres. Axes are "x", "y" or "z".

    from cadkit import mesh as M
    part = M.stretch(part, "x", plane=10.0, delta=13.0)      # 13 mm longer, features kept
    part = M.recut(part, (-5, 12, 4), (5, 16, 9), offset=(0, -6, 0))  # move a window 6 mm
    part = M.fill_footprint(part, "z", lo=0, hi=3)           # close a pocket in the floor
    part = M.union(part, M.teardrop_tunnel((-40, 0, 6), (40, 0, 6), radius=2))  # lanyard tunnel
    print(M.report(part))                                    # watertight? one body? bad edges?

Notes from real use:
- Stretch at a plane where the cross-section is constant (see constant_ranges), or the
  inserted slab won't match chamfers, bores and bosses on either side.
- Polygons must be counter-clockwise before they become a CrossSection; a clockwise
  outline silently gives an empty solid, and subtracting that is a no-op that looks like
  success (or a union that wipes a part). ccw() and cross_section() take care of it.
"""

from __future__ import annotations

from typing import Iterable, Sequence

import numpy as np

AXES = {"x": 0, "y": 1, "z": 2}
EPS = 1e-3  # mm of overlap between pieces joined by a union, so faces never just touch


def _manifold():
    import manifold3d

    return manifold3d


# ---- conversions ----------------------------------------------------------------------
def to_manifold(mesh):
    """A trimesh mesh as a manifold3d Manifold (raises if it isn't a closed solid)."""
    m3 = _manifold()
    man = m3.Manifold(m3.Mesh(vert_properties=np.asarray(mesh.vertices, np.float32),
                              tri_verts=np.asarray(mesh.faces, np.uint32)))
    if man.status() != m3.Error.NoError:
        raise ValueError(f"mesh isn't a closed manifold solid ({man.status()}); run clean() first")
    return man


def to_trimesh(man):
    import trimesh

    mm = man.to_mesh()
    return trimesh.Trimesh(np.asarray(mm.vert_properties)[:, :3].astype(float), np.asarray(mm.tri_verts).astype(int), process=False)


def _m(x):
    return x if hasattr(x, "to_mesh") else to_manifold(x)


def union(*meshes):
    return to_trimesh(_manifold().Manifold.batch_boolean([_m(x) for x in meshes], _manifold().OpType.Add))


def difference(a, *cutters):
    out = _m(a)
    for c in cutters:
        out = out - _m(c)
    return to_trimesh(out)


def intersection(a, b):
    return to_trimesh(_m(a) ^ _m(b))


def volume(mesh) -> float:
    return float(_m(mesh).volume())


def overlap_volume(a, b) -> float:
    """Volume where two solids overlap (0 when they only touch or are apart)."""
    return float((_m(a) ^ _m(b)).volume())


# ---- axes -----------------------------------------------------------------------------
def _to_z(axis: str) -> np.ndarray:
    """A 4x3 affine matrix that turns `axis` into +Z (and its inverse is _from_z)."""
    i = AXES[axis]
    if i == 2:
        r = np.eye(3)
    elif i == 0:  # x -> z
        r = np.array([[0, 0, 1], [0, 1, 0], [-1, 0, 0]], float).T
    else:  # y -> z
        r = np.array([[1, 0, 0], [0, 0, 1], [0, -1, 0]], float).T
    return r


def _rotate(man, r: np.ndarray):
    m = np.zeros((3, 4))
    m[:, :3] = r
    return man.transform(m)


def _unit(axis: str) -> np.ndarray:
    v = np.zeros(3)
    v[AXES[axis]] = 1
    return v


# ---- polygons -------------------------------------------------------------------------
def signed_area(poly) -> float:
    p = np.asarray(poly, float)
    return 0.5 * float(np.sum(p[:, 0] * np.roll(p[:, 1], -1) - np.roll(p[:, 0], -1) * p[:, 1]))


def ccw(poly) -> np.ndarray:
    """The polygon wound counter-clockwise."""
    p = np.asarray(poly, float)
    return p if signed_area(p) >= 0 else p[::-1]


def cross_section(outer, holes: Iterable = ()):
    """A CrossSection from an outer outline (and holes), wound correctly."""
    m3 = _manifold()
    polys = [ccw(outer)] + [ccw(h)[::-1] for h in holes]
    cs = m3.CrossSection([np.asarray(p, float) for p in polys])
    if cs.is_empty() or cs.area() <= 0:
        raise ValueError("the outline gives an empty shape; check it is a simple closed polygon")
    return cs


def section(mesh, axis: str, value: float) -> list[np.ndarray]:
    """The cross-section of a solid at axis = value, as polygons in the plane
    (counter-clockwise outlines, clockwise holes). For axis z the plane coordinates are
    (x, y); for x they are (y, z) rotated as manifold sees them; use section_shapely for
    measurements."""
    man = _rotate(_m(mesh), _to_z(axis))
    return [np.asarray(p) for p in man.slice(float(value)).to_polygons()]


def section_shapely(mesh, axis: str, value: float):
    """The cross-section as a shapely (Multi)Polygon, holes included."""
    from shapely.geometry import Polygon
    from shapely.ops import unary_union

    polys = section(mesh, axis, value)
    outers = [Polygon(p) for p in polys if signed_area(p) > 0]
    holes = [Polygon(p) for p in polys if signed_area(p) < 0]
    shape = unary_union(outers) if outers else Polygon()
    for h in holes:
        shape = shape.difference(h)
    return shape


def section_profile(mesh, axis: str, samples: int = 200) -> tuple[np.ndarray, np.ndarray]:
    """Cross-section area along an axis: (positions, areas)."""
    man = _rotate(_m(mesh), _to_z(axis))
    lo, hi = man.bounding_box()[2], man.bounding_box()[5]
    pos = np.linspace(lo, hi, samples + 2)[1:-1]
    return pos, np.array([man.slice(float(z)).area() for z in pos])


def constant_ranges(mesh, axis: str, samples: int = 400, rel_tol: float = 0.002, min_len: float = 1.0) -> list[tuple[float, float]]:
    """Ranges along an axis where the cross-section stays the same: safe places to stretch."""
    pos, area = section_profile(mesh, axis, samples)
    out, start = [], 0
    for i in range(1, len(pos) + 1):
        if i == len(pos) or abs(area[i] - area[start]) > rel_tol * max(area[start], 1e-9):
            if pos[i - 1] - pos[start] >= min_len:
                out.append((float(pos[start]), float(pos[i - 1])))
            start = i
    return out


# ---- edits ----------------------------------------------------------------------------
def stretch(mesh, axis: str, plane: float, delta: float):
    """Lengthen (or, with negative delta, shorten) a part along an axis by cutting it at a
    plane and inserting the cross-section there, so features on either side keep their
    shape. Everything beyond the plane moves by delta."""
    m3 = _manifold()
    man = _m(mesh)
    n = _unit(axis)
    if delta < 0:
        # remove a slab [plane, plane - delta] and close the gap
        keep_lo = man.trim_by_plane((-n).tolist(), -float(plane))
        keep_hi = man.trim_by_plane(n.tolist(), float(plane - delta)).translate((n * delta).tolist())
        return to_trimesh(keep_lo + keep_hi)
    lo = man.trim_by_plane((-n).tolist(), -float(plane))  # keeps axis < plane
    hi = man.trim_by_plane(n.tolist(), float(plane)).translate((n * delta).tolist())  # axis > plane, moved
    r = _to_z(axis)
    cs = _rotate(man, r).slice(float(plane))
    if cs.is_empty():
        raise ValueError(f"nothing to stretch: the part has no cross-section at {axis} = {plane}")
    slab = m3.Manifold.extrude(cs, float(delta) + 2 * EPS).translate((0, 0, float(plane) - EPS))
    slab = _rotate(slab, r.T)
    return to_trimesh(lo + slab + hi)


def fill_footprint(mesh, axis: str, lo: float, hi: float, at: float | None = None):
    """Close pockets and openings: add the part's filled outline (its cross-section at
    `at`, holes removed) as a solid from lo to hi along the axis."""
    m3 = _manifold()
    man = _m(mesh)
    r = _to_z(axis)
    rot = _rotate(man, r)
    at = (lo + hi) / 2 if at is None else at
    polys = [p for p in rot.slice(float(at)).to_polygons() if signed_area(p) > 0]
    if not polys:
        raise ValueError(f"no cross-section at {axis} = {at}")
    cs = m3.CrossSection([ccw(p) for p in polys])
    block = _rotate(m3.Manifold.extrude(cs, float(hi - lo)).translate((0, 0, float(lo))), r.T)
    return to_trimesh(man + block)


def box(lo: Sequence[float], hi: Sequence[float]):
    m3 = _manifold()
    lo, hi = np.asarray(lo, float), np.asarray(hi, float)
    return to_trimesh(m3.Manifold.cube((hi - lo).tolist()).translate(lo.tolist()))


def recut(mesh, lo: Sequence[float], hi: Sequence[float], offset: Sequence[float]):
    """Move a feature (a hole, window or button opening) by `offset`: take the empty space
    of the part inside the box lo..hi as the cutter, fill it, and cut it again at its new
    place. The cutter keeps the feature's exact profile and bevels. Make the box cover the
    feature and no outside air, or the air gets filled too."""
    man = _m(mesh)
    region = _m(box(lo, hi))
    cutter = region - man  # the feature's empty space
    if cutter.is_empty():
        raise ValueError("no empty space in that box: it doesn't contain a feature")
    return to_trimesh((man + cutter) - cutter.translate([float(x) for x in offset]))


def rounded_rect_prism(width: float, height: float, radius: float, length: float, axis: str = "z",
                       center: Sequence[float] = (0, 0, 0), segments: int = 32):
    """A rounded rectangle extruded `length` along an axis, centred on `center`. width runs
    along the first of the other two axes (in x, y, z order) and height along the second:
    for axis "x", width is along Y and height along Z."""
    m3 = _manifold()
    if axis == "x":  # the x-to-z rotation swaps the plane's axes
        width, height = height, width
    radius = min(radius, width / 2, height / 2)
    if radius > 0 and (width - 2 * radius < 1e-6 or height - 2 * radius < 1e-6):
        # fully rounded ends (a stadium or circle): the hull of two circles
        dx, dy = max(width / 2 - radius, 0), max(height / 2 - radius, 0)
        circles = [m3.CrossSection.circle(float(radius), segments).translate((sx * dx, sy * dy)) for sx, sy in ((-1, -1), (1, 1))]
        cs = m3.CrossSection.batch_hull(circles)
    elif radius > 0:
        core = m3.CrossSection.square((width - 2 * radius, height - 2 * radius), True)
        cs = core.offset(radius, m3.JoinType.Round, quality=segments)
    else:
        cs = m3.CrossSection.square((width, height), True)
    solid = m3.Manifold.extrude(cs, float(length)).translate((0, 0, -length / 2))
    return to_trimesh(_rotate(solid, _to_z(axis).T).translate([float(c) for c in center]))


def stadium_prism(slot_length: float, width: float, depth: float, axis: str = "z", center: Sequence[float] = (0, 0, 0)):
    """A slot (stadium) of overall length slot_length and width, extruded depth along an axis."""
    return rounded_rect_prism(slot_length, width, width / 2, depth, axis, center)


def chamfered_opening(outline, depth: float, chamfer: float, axis: str = "z", at: float = 0.0, outward: bool = True):
    """A cutter for an opening with a chamfered mouth: the outline straight through
    `depth`, and a hull from the outline grown by `chamfer` at the surface (axis = at) to
    the outline itself `chamfer` deeper. outward=True opens towards +axis."""
    m3 = _manifold()
    inner = cross_section(outline)
    outer = inner.offset(float(chamfer), m3.JoinType.Miter)
    thin = 1e-3
    s = 1 if outward else -1
    mouth = m3.Manifold.batch_hull([
        m3.Manifold.extrude(outer, thin).translate((0, 0, at - (thin if s > 0 else 0))),
        m3.Manifold.extrude(inner, thin).translate((0, 0, at - s * chamfer - (thin if s > 0 else 0))),
    ])
    shaft = m3.Manifold.extrude(inner, float(depth) + 2 * EPS).translate((0, 0, at - (depth if s > 0 else 0) - EPS))
    return to_trimesh(_rotate(mouth + shaft, _to_z(axis).T))


def teardrop_tunnel(start: Sequence[float], end: Sequence[float], radius: float, up: Sequence[float] = (0, 0, 1),
                    segments: int = 48):
    """A cutter for a round tunnel between two points with a 45-degree pointed roof
    towards `up`, so it prints without supports at any angle."""
    m3 = _manifold()
    a, b = np.asarray(start, float), np.asarray(end, float)
    d = b - a
    length = float(np.linalg.norm(d))
    if length <= 0:
        raise ValueError("start and end are the same point")
    w = d / length
    upv = np.asarray(up, float)
    upv = upv - w * float(np.dot(upv, w))
    if np.linalg.norm(upv) < 1e-6:  # vertical tunnel: no roof needed
        upv = np.cross(w, [1, 0, 0]) if abs(w[0]) < 0.9 else np.cross(w, [0, 1, 0])
    v = upv / np.linalg.norm(upv)
    u = np.cross(v, w)
    circle = m3.CrossSection.circle(float(radius), segments)
    k = radius * np.sqrt(2)
    roof = m3.CrossSection([np.array([[-radius / np.sqrt(2), radius / np.sqrt(2)], [radius / np.sqrt(2), radius / np.sqrt(2)], [0, k]])])
    cs = circle + roof
    solid = m3.Manifold.extrude(cs, length)
    m = np.zeros((3, 4))
    m[:, 0], m[:, 1], m[:, 2], m[:, 3] = u, v, w, a
    return to_trimesh(solid.transform(m))


# ---- checks and cleanup ---------------------------------------------------------------
def bad_edges(mesh) -> int:
    """Edges shared by more than two faces (solids that only touch along an edge or face,
    common after a stretch at the wrong plane)."""
    from collections import Counter

    e = np.sort(np.asarray(mesh.edges), axis=1)
    counts = Counter(map(tuple, e))
    return sum(1 for c in counts.values() if c > 2)


def report(mesh) -> dict:
    """Is it printable as one solid?"""
    try:
        bodies = len(mesh.split(only_watertight=False))
    except Exception:
        bodies = None
    return {"watertight": bool(mesh.is_watertight), "bodies": bodies, "bad_edges": bad_edges(mesh),
            "volume_mm3": round(float(mesh.volume), 2) if mesh.is_watertight else None,
            "faces": int(len(mesh.faces)), "extents_mm": [round(float(x), 3) for x in mesh.extents]}


def clean(mesh, simplify: float = 0.0):
    """Merge duplicate vertices, drop degenerate faces, rebuild through manifold3d (which
    also resolves edges shared by four faces), and optionally simplify within `simplify` mm."""
    import trimesh

    m = trimesh.Trimesh(mesh.vertices, mesh.faces, process=True)
    m.update_faces(m.nondegenerate_faces())
    m.remove_unreferenced_vertices()
    trimesh.repair.fix_normals(m)
    try:
        man = to_manifold(m)
    except ValueError:
        # last resort: union the separate bodies, which welds touching solids
        parts = [p for p in m.split(only_watertight=False) if p.is_watertight]
        if not parts:
            raise
        man = _manifold().Manifold.batch_boolean([to_manifold(p) for p in parts], _manifold().OpType.Add)
    if simplify > 0:
        man = man.simplify(float(simplify))
    return to_trimesh(man)
