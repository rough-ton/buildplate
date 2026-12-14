"""Print layout: each part oriented for printing and arranged on as many plates as needed.

A design opts in with a `// buildplate: parts` comment. Each top-level shape is then one
printed part, modelled wherever it belongs in the assembly. Designs without the comment
are left exactly as they were written.

`// buildplate: keep-orientation 2, 3` keeps parts 2 and 3 (counted in source order) the
way they were modelled, for parts whose strength depends on the layer direction.
"""

from __future__ import annotations

import math
import re
import zipfile
from dataclasses import dataclass
from typing import Any

import numpy as np

from .cadkit import check
from .cadkit.project3mf import PLATE_STRIDE

SPACING = 5.0  # mm between parts and from the plate edge
OVERHANG_Z = -math.cos(math.radians(45)) - 1e-3  # a face whose normal points lower needs support
_MARKER = re.compile(r"^\s*//\s*buildplate:\s*parts\b", re.M)
_KEEP = re.compile(r"^\s*//\s*buildplate:\s*keep-orientation\s+([\d ,]+)", re.M)


def uses_layout(code: str) -> bool:
    return bool(_MARKER.search(code or ""))


def kept(code: str) -> set[int]:
    return {int(n) for m in _KEEP.finditer(code or "") for n in re.findall(r"\d+", m.group(1))}


@dataclass
class Layout:
    parts: list[Any]  # trimesh meshes, placed; plate 1 starts at the origin
    plate_of: list[int]  # 1-based, one per part
    origins: list[tuple[float, float]]  # each plate's corner
    bed: tuple[float, float]
    issues: list[str]

    def info(self) -> dict[str, Any]:
        return {"parts": len(self.parts), "plates": len(self.origins), "origins": [list(o) for o in self.origins],
                "bed": list(self.bed)}


def orient(mesh) -> np.ndarray:
    """The rotation that prints this part best: least area needing support, then a
    broad, stable footing, then low height. The modelled pose wins ties."""
    import trimesh

    downs = [(0, 0, -1), (0, 0, 1), (1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0)]
    hull = mesh.convex_hull
    if len(hull.facets):
        order = np.argsort(hull.facets_area)[::-1][:24]
        downs += [tuple(n) for n in hull.facets_normal[order]]
    normals, areas = mesh.face_normals, mesh.area_faces
    centres, total = mesh.triangles_center, float(areas.sum())
    best, best_cost = np.eye(4), None
    for down in downs:
        R = trimesh.geometry.align_vectors(down, (0, 0, -1))
        up = R[2, :3]
        z = mesh.vertices @ up
        nz = normals @ up
        on_bed = (nz < -0.99) & (centres @ up - z.min() < 0.1)
        contact = float(areas[on_bed].sum())
        overhang = float(areas[(nz < OVERHANG_Z) & ~on_bed].sum())
        height = float(np.ptp(z))
        cost = overhang - 0.2 * contact + 0.01 * height * math.sqrt(total)
        cost += max(0.0, height - 6 * math.sqrt(contact)) * math.sqrt(total) * 0.1  # would topple
        if contact < 1:
            cost += total  # balanced on an edge or a point
        if best_cost is None or cost < best_cost - 0.005 * total:
            best, best_cost = R, cost
    return best


def _square_up(mesh) -> None:
    """Turn about Z to the smallest rectangle, long side along X."""
    import trimesh
    from scipy.spatial import ConvexHull

    pts = mesh.vertices[:, :2]
    ring = pts[ConvexHull(pts).vertices]
    best = None
    for a, b in zip(ring, np.roll(ring, -1, axis=0)):
        angle = -math.atan2(b[1] - a[1], b[0] - a[0])
        c, s = math.cos(angle), math.sin(angle)
        w, d = np.ptp(ring @ np.array([[c, s], [-s, c]]), axis=0)
        if w < d:
            angle, w, d = angle + math.pi / 2, d, w
        if best is None or w * d < best[0] - 1e-6:
            best = (w * d, angle)
    mesh.apply_transform(trimesh.transformations.rotation_matrix(best[1], (0, 0, 1)))


def arrange(sizes: list[tuple[float, float]], area: tuple[float, float]) -> list[tuple[int, float, float]]:
    """Shelf packing. Returns (plate, x, y) of each footprint's corner inside an
    area-sized plate, in the order given. A part too big for the area gets its own plate."""
    w_max, d_max = area
    out: list[tuple[int, float, float]] = [(0, 0.0, 0.0)] * len(sizes)
    shelves: list[list[float]] = []  # plate, y, depth, used width
    used_depth: list[float] = []  # per plate
    for i in sorted(range(len(sizes)), key=lambda i: (-sizes[i][1], -sizes[i][0])):
        w, d = sizes[i]
        if w > w_max or d > d_max:
            used_depth.append(d_max)
            out[i] = (len(used_depth), (w_max - w) / 2, (d_max - d) / 2)
            continue
        shelf = next((s for s in shelves if s[3] + w <= w_max and d <= s[2]), None)
        if shelf is None:
            plate = next((p for p, u in enumerate(used_depth, 1) if u + SPACING + d <= d_max), None)
            if plate is None:
                used_depth.append(-SPACING)
                plate = len(used_depth)
            shelf = [plate, used_depth[plate - 1] + SPACING, d, 0.0]
            used_depth[plate - 1] = shelf[1] + d
            shelves.append(shelf)
        out[i] = (int(shelf[0]), shelf[3], shelf[1])
        shelf[3] += w + SPACING
    return out


def overlaps(meshes: list[Any]) -> list[str]:
    """Parts modelled through each other are usually one part written as two shapes."""
    try:
        found = check.interference({str(n): m for n, m in enumerate(meshes, 1)}, min_volume=1.0)
    except Exception:  # a mesh that isn't solid; the watertight check reports that
        return []
    return [f"Parts {o['a']} and {o['b']} overlap. If they are one part, wrap them in one union()." for o in found]


def write_3mf(lay: Layout, path) -> None:
    """A Bambu Studio / OrcaSlicer project: one object per part, each assigned to its plate."""
    objects, items, names, plates = [], [], [], {}
    for n, (mesh, plate) in enumerate(zip(lay.parts, lay.plate_of), 1):
        centre = mesh.bounds.mean(axis=0)
        v = "".join(f'<vertex x="{x:.5f}" y="{y:.5f}" z="{z:.5f}"/>' for x, y, z in mesh.vertices - centre)
        t = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in mesh.faces)
        objects.append(f'<object id="{n}" name="part-{n}" type="model"><mesh><vertices>{v}</vertices>'
                       f'<triangles>{t}</triangles></mesh></object>')
        items.append(f'<item objectid="{n}" transform="1 0 0 0 1 0 0 0 1 {centre[0]:.5f} {centre[1]:.5f} {centre[2]:.5f}"/>')
        names.append(f'<object id="{n}"><metadata key="name" value="part-{n}"/></object>')
        plates.setdefault(plate, []).append(
            f'<model_instance><metadata key="object_id" value="{n}"/><metadata key="instance_id" value="0"/></model_instance>')
    head = '<?xml version="1.0" encoding="UTF-8"?>'
    # Bambu Studio and OrcaSlicer read plate assignments only from files that name this application
    model = (f'{head}<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
             f'<metadata name="Application">BambuStudio-01.10.00.00</metadata>'
             f'<resources>{"".join(objects)}</resources><build>{"".join(items)}</build></model>')
    config = head + "<config>" + "".join(names) + "".join(
        f'<plate><metadata key="plater_id" value="{p}"/>{"".join(m)}</plate>' for p, m in sorted(plates.items())) + "</config>"
    types = (f'{head}<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
             '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
             '<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/></Types>')
    rels = (f'{head}<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Target="/3D/3dmodel.model" Id="rel-1" '
            'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/></Relationships>')
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", types)
        z.writestr("_rels/.rels", rels)
        z.writestr("3D/3dmodel.model", model)
        z.writestr("Metadata/model_settings.config", config)


def write_zip(lay: Layout, path) -> None:
    """One STL per plate, each in that plate's own coordinates: an STL can't say which
    plate a part is on, so all plates in one file would be wider than the bed."""
    import trimesh

    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for plate, (ox, oy) in enumerate(lay.origins, 1):
            mesh = trimesh.util.concatenate([m for m, p in zip(lay.parts, lay.plate_of) if p == plate])
            mesh.apply_translation((-ox, -oy, 0))
            z.writestr(f"plate-{plate}.stl", mesh.export(file_type="stl"))


def build(meshes: list[Any], code: str, printer: dict[str, Any]) -> Layout:
    bx, by, bz = float(printer["bed_x"]), float(printer["bed_y"]), float(printer["bed_z"])
    round_bed = printer.get("shape") == "round"
    keep, placed = kept(code), []
    clashes = overlaps(meshes)
    for n, mesh in enumerate(meshes, 1):
        m = mesh.copy()
        if n not in keep:
            m.apply_transform(orient(m))
            _square_up(m)
            w, d = m.extents[0], m.extents[1]
            if w > bx - 2 * SPACING and d <= bx - 2 * SPACING and w <= by - 2 * SPACING:
                m.apply_transform(np.array([[0, -1, 0, 0], [1, 0, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]))
        m.apply_translation(-m.bounds[0])
        placed.append(m)
    # the usable rectangle: inside the margin, or the square inside a round bed
    usable = (bx / math.sqrt(2),) * 2 if round_bed else (bx - 2 * SPACING, by - 2 * SPACING)
    spots = arrange([(float(m.extents[0]), float(m.extents[1])) for m in placed], usable)
    count = max(p for p, _, _ in spots)
    cols = max(1, math.ceil(math.sqrt(count)))
    origins = [((i % cols) * bx * PLATE_STRIDE, -(i // cols) * by * PLATE_STRIDE) for i in range(count)]
    issues = clashes
    for n, (m, (plate, x, y)) in enumerate(zip(placed, spots), 1):
        w, d, h = (float(v) for v in m.extents)
        fits = math.hypot(w, d) <= bx if round_bed else (w <= bx and d <= by)
        if not fits or h > bz:
            issues.append(f"Part {n} ({w:.1f} x {d:.1f} x {h:.1f} mm) exceeds the build volume "
                          f"({bx:.0f} x {by:.0f} x {bz:.0f} mm). Split it or make it smaller.")
        ox, oy = origins[plate - 1]
        m.apply_translation((ox + (bx - usable[0]) / 2 + x, oy + (by - usable[1]) / 2 + y, 0))
    return Layout(placed, [p for p, _, _ in spots], origins, (bx, by), issues)
