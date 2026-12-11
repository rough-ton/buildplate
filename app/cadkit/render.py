"""Pictures for reviewing a design: views, multi-view sheets and cross-sections.

    from cadkit import render as V
    V.sheet({"case": case, "lid": lid}).save("review.png")         # iso, front, right, top
    V.view({"case": case}, "front", size=600).save("front.png")
    V.section_image({"case": case}, "z", 6.0, standins={"board": board}).save("section.png")

A real z-buffer renderer in numpy (no OpenGL, no display): each pixel shows the nearest
surface, so overlapping parts are drawn correctly (sorting faces, as matplotlib does,
gets this wrong). Views follow the usual convention, with Z up: front looks along +Y,
right looks along -X, top looks down -Z, and X always increases to the right in front
and top views, so nothing comes out mirrored.
"""

from __future__ import annotations

import numpy as np

PALETTE = [(70, 130, 200), (230, 140, 50), (90, 170, 100), (200, 80, 90), (150, 110, 190), (120, 120, 120)]
VIEWS = {
    "front": (0, -1, 0), "back": (0, 1, 0), "right": (1, 0, 0), "left": (-1, 0, 0),
    "top": (0, 0, 1), "bottom": (0, 0, -1), "iso": (1, -1, 0.8), "back_iso": (-1, 1, 0.8),
}


def _camera(view: str) -> np.ndarray:
    """Rows: screen right, screen up, towards the viewer."""
    toward = np.asarray(VIEWS[view], float)
    toward /= np.linalg.norm(toward)
    up_world = np.array([0, 1.0, 0]) if abs(toward[2]) > 0.99 else np.array([0, 0, 1.0])
    right = np.cross(up_world, toward)
    right /= np.linalg.norm(right)
    up = np.cross(toward, right)
    return np.array([right, up, toward])


def view(meshes: dict, view: str = "iso", size: int = 512, colors: dict | None = None, background=(255, 255, 255)):
    """One view of the parts as a PIL image."""
    from PIL import Image

    cam = _camera(view)
    items = list(meshes.items())
    allv = np.vstack([m.vertices for _, m in items]) @ cam.T
    lo, hi = allv.min(0), allv.max(0)
    span = max(hi[0] - lo[0], hi[1] - lo[1], 1e-6)
    scale = (size * 0.9) / span
    off = np.array([size / 2 - (lo[0] + hi[0]) / 2 * scale, size / 2 + (lo[1] + hi[1]) / 2 * scale])
    zbuf = np.full((size, size), -np.inf)
    img = np.empty((size, size, 3), float)
    img[:] = background
    light = np.array([0.3, 0.4, 1.0])
    light /= np.linalg.norm(light)
    for k, (name, m) in enumerate(items):
        base = np.array((colors or {}).get(name, PALETTE[k % len(PALETTE)]), float)
        v = np.asarray(m.vertices, float) @ cam.T
        sx = v[:, 0] * scale + off[0]
        sy = -v[:, 1] * scale + off[1]
        normals = np.asarray(m.face_normals) @ cam.T
        shade = 0.35 + 0.65 * np.clip(np.abs(normals @ light), 0, 1)
        for f, s in zip(np.asarray(m.faces), shade):
            x, y, z = sx[f], sy[f], v[f, 2]
            x0, x1 = max(int(np.floor(x.min())), 0), min(int(np.ceil(x.max())), size - 1)
            y0, y1 = max(int(np.floor(y.min())), 0), min(int(np.ceil(y.max())), size - 1)
            if x0 > x1 or y0 > y1:
                continue
            den = (y[1] - y[2]) * (x[0] - x[2]) + (x[2] - x[1]) * (y[0] - y[2])
            if abs(den) < 1e-12:
                continue
            px, py = np.meshgrid(np.arange(x0, x1 + 1) + 0.5, np.arange(y0, y1 + 1) + 0.5)
            a = ((y[1] - y[2]) * (px - x[2]) + (x[2] - x[1]) * (py - y[2])) / den
            b = ((y[2] - y[0]) * (px - x[2]) + (x[0] - x[2]) * (py - y[2])) / den
            c = 1 - a - b
            inside = (a >= -1e-6) & (b >= -1e-6) & (c >= -1e-6)
            if not inside.any():
                continue
            depth = a * z[0] + b * z[1] + c * z[2]
            region = zbuf[y0:y1 + 1, x0:x1 + 1]
            nearer = inside & (depth > region)
            region[nearer] = depth[nearer]
            img[y0:y1 + 1, x0:x1 + 1][nearer] = base * s
    return Image.fromarray(np.clip(img, 0, 255).astype(np.uint8))


def sheet(meshes: dict, views=("iso", "front", "right", "top"), size: int = 400, colors: dict | None = None):
    """Several views in a grid, labelled."""
    from PIL import Image, ImageDraw

    cols = 2 if len(views) > 1 else 1
    rows = (len(views) + cols - 1) // cols
    out = Image.new("RGB", (cols * size, rows * size), (255, 255, 255))
    draw = ImageDraw.Draw(out)
    for i, name in enumerate(views):
        x, y = (i % cols) * size, (i // cols) * size
        out.paste(view(meshes, name, size, colors), (x, y))
        draw.text((x + 8, y + 6), name.upper(), fill=(60, 60, 60))
        draw.rectangle([x, y, x + size - 1, y + size - 1], outline=(220, 220, 220))
    return out


def section_image(meshes: dict, axis: str, value: float, size: int = 600, standins: dict | None = None,
                  colors: dict | None = None, path: list | None = None):
    """A cross-section at axis = value: parts filled, stand-in components outlined in red,
    and optionally a cable path (list of 3D points) projected onto the plane."""
    from PIL import Image, ImageDraw

    from . import mesh as M

    shapes = {n: M.section_shapely(m, axis, value) for n, m in meshes.items()}
    extra = {n: M.section_shapely(m, axis, value) for n, m in (standins or {}).items()}
    # section_shapely works in manifold's rotated plane for x and y; map back to (u, v) via the meshes' bounds
    allm = list(meshes.values()) + list((standins or {}).values())
    lo = np.min([m.bounds[0] for m in allm], axis=0)
    hi = np.max([m.bounds[1] for m in allm], axis=0)
    rot = M._to_z(axis)
    pl = np.array([lo, hi]) @ rot.T
    bx0, bx1 = pl[:, 0].min(), pl[:, 0].max()
    by0, by1 = pl[:, 1].min(), pl[:, 1].max()
    span = max(bx1 - bx0, by1 - by0, 1e-6)
    s = size * 0.9 / span
    tx = lambda x, y: ((x - (bx0 + bx1) / 2) * s + size / 2, size / 2 - (y - (by0 + by1) / 2) * s)  # noqa: E731
    img = Image.new("RGB", (size, size), (255, 255, 255))
    d = ImageDraw.Draw(img)

    def polys(shape):
        geoms = getattr(shape, "geoms", [shape])
        for g in geoms:
            if g.is_empty:
                continue
            yield [tx(*p) for p in g.exterior.coords], [[tx(*p) for p in r.coords] for r in g.interiors]

    for k, (name, shape) in enumerate(shapes.items()):
        col = tuple((colors or {}).get(name, PALETTE[k % len(PALETTE)]))
        for ext, holes in polys(shape):
            d.polygon(ext, fill=col)
            for hole in holes:
                d.polygon(hole, fill=(255, 255, 255))
    for shape in extra.values():
        for ext, holes in polys(shape):
            d.polygon(ext, outline=(220, 30, 30), width=2)
    if path:
        p3 = np.asarray(path, float) @ rot.T
        d.line([tx(x, y) for x, y, _ in p3], fill=(20, 20, 20), width=2)
    d.text((8, 6), f"section {axis} = {value:g} mm", fill=(60, 60, 60))
    return img
