"""Check that a cable fits: route it through the inside of an assembly.

    from cadkit import route as R
    res = R.route_cable({"bottom": bottom, "top": top}, start=(10, 5, 6), end=(-30, 2, 8),
                        diameter=1.4, plugs=[((-60, -3, 2), (-55, 3, 8))])   # plug the USB slot
    res["ok"], res["length_mm"], res["tightest_mm"]

How it works: the parts are turned into voxels (pitch 0.5 mm by default) by slicing them
and filling each slice. Known openings are plugged, and a morphological closing seals
small gaps between parts so the inside doesn't leak to the outside. A distance transform
gives each free voxel its clearance, and an A* search finds the shortest path whose
clearance is at least the cable's radius. The result sets the minimum cable (pigtail)
length and shows the tightest spot.

A 120 x 65 x 30 mm assembly at 0.5 mm is about 1.9 million voxels and takes seconds;
finer pitches grow quickly (0.25 mm is 8 times as many).
"""

from __future__ import annotations

import heapq
import math
from typing import Sequence

import numpy as np

from . import mesh as M


def voxelize(meshes: dict, pitch: float = 0.5, pad: int = 3, bounds: tuple | None = None) -> tuple[np.ndarray, np.ndarray]:
    """Solid voxels for all parts: (grid[x, y, z] bool, origin of voxel 0,0,0)."""
    from PIL import Image, ImageDraw

    if bounds is None:
        lo = np.min([m.bounds[0] for m in meshes.values()], axis=0)
        hi = np.max([m.bounds[1] for m in meshes.values()], axis=0)
    else:
        lo, hi = np.asarray(bounds[0], float), np.asarray(bounds[1], float)
    origin = lo - pad * pitch
    shape = np.ceil((hi - lo) / pitch).astype(int) + 2 * pad
    grid = np.zeros(shape, bool)
    mans = [M.to_manifold(m) for m in meshes.values()]
    for k in range(shape[2]):
        z = origin[2] + (k + 0.5) * pitch
        img = Image.new("1", (int(shape[0]), int(shape[1])), 0)
        draw = ImageDraw.Draw(img)
        polys = [p for man in mans for p in man.slice(float(z)).to_polygons()]
        for p in sorted(polys, key=lambda q: -abs(M.signed_area(q))):
            pix = [((x - origin[0]) / pitch, (y - origin[1]) / pitch) for x, y in p]
            if len(pix) >= 3:
                draw.polygon(pix, fill=1 if M.signed_area(p) > 0 else 0)
        grid[:, :, k] = np.asarray(img, bool).T
    return grid, origin


def _box_to_voxels(box, origin, pitch, shape):
    lo = np.clip(np.floor((np.asarray(box[0]) - origin) / pitch).astype(int), 0, shape)
    hi = np.clip(np.ceil((np.asarray(box[1]) - origin) / pitch).astype(int), 0, shape)
    return tuple(slice(a, b) for a, b in zip(lo, hi))


def inside_space(solid: np.ndarray, pitch: float, plugs: Sequence = (), origin=None, close_mm: float = 2.0) -> np.ndarray:
    """Free voxels enclosed by the parts, after plugging openings and sealing gaps up to
    about 2 * close_mm wide."""
    from scipy import ndimage

    walls = solid.copy()
    for box in plugs:
        walls[_box_to_voxels(box, origin, pitch, np.array(walls.shape))] = True
    r = close_mm / pitch
    dilated = ndimage.distance_transform_edt(~walls) <= r
    closed = ndimage.distance_transform_edt(dilated) > r
    closed |= walls
    labels, n = ndimage.label(~closed)
    border = set(np.unique(np.concatenate([labels[0].ravel(), labels[-1].ravel(), labels[:, 0].ravel(), labels[:, -1].ravel(),
                                           labels[:, :, 0].ravel(), labels[:, :, -1].ravel()])))
    cavity = np.isin(labels, [i for i in range(1, n + 1) if i not in border])
    # the closing also shaved free space next to the walls: give that back, inside only
    grown = ndimage.distance_transform_edt(~cavity) <= r + 1
    return grown & ~walls


_STEPS = [(dx, dy, dz) for dx in (-1, 0, 1) for dy in (-1, 0, 1) for dz in (-1, 0, 1) if (dx, dy, dz) != (0, 0, 0)]


def _astar(passable: np.ndarray, start: tuple, goal: tuple) -> list[tuple] | None:
    shape = passable.shape
    g = {start: 0.0}
    came: dict = {}
    open_ = [(0.0, start)]
    while open_:
        _, cur = heapq.heappop(open_)
        if cur == goal:
            path = [cur]
            while cur in came:
                cur = came[cur]
                path.append(cur)
            return path[::-1]
        gc = g[cur]
        for dx, dy, dz in _STEPS:
            nb = (cur[0] + dx, cur[1] + dy, cur[2] + dz)
            if not (0 <= nb[0] < shape[0] and 0 <= nb[1] < shape[1] and 0 <= nb[2] < shape[2]) or not passable[nb]:
                continue
            ng = gc + math.sqrt(dx * dx + dy * dy + dz * dz)
            if ng < g.get(nb, math.inf):
                g[nb] = ng
                came[nb] = cur
                h = math.dist(nb, goal)
                heapq.heappush(open_, (ng + h, nb))
    return None


def _snap(passable, idx, max_vox):
    if passable[idx]:
        return idx, 0.0
    pts = np.argwhere(passable)
    if not len(pts):
        return None, None
    d = np.linalg.norm(pts - np.array(idx), axis=1)
    j = int(np.argmin(d))
    return (tuple(int(v) for v in pts[j]), float(d[j])) if d[j] <= max_vox else (None, float(d[j]))


def route_cable(meshes: dict, start: Sequence[float], end: Sequence[float], diameter: float, pitch: float = 0.5,
                plugs: Sequence = (), close_mm: float = 2.0, snap_mm: float = 3.0) -> dict:
    """Route a cable of the given diameter between two points inside the assembly."""
    from scipy import ndimage

    solid, origin = voxelize(meshes, pitch)
    space = inside_space(solid, pitch, plugs, origin, close_mm)
    clearance = ndimage.distance_transform_edt(space) * pitch
    radius = diameter / 2
    passable = clearance >= radius
    to_idx = lambda p: tuple(int(v) for v in np.clip(np.floor((np.asarray(p, float) - origin) / pitch), 0, np.array(solid.shape) - 1))  # noqa: E731
    s, ds = _snap(passable, to_idx(start), snap_mm / pitch)
    e, de = _snap(passable, to_idx(end), snap_mm / pitch)
    base = {"diameter_mm": diameter, "pitch_mm": pitch, "voxels": int(solid.size), "inside_voxels": int(space.sum())}
    if not space.any():
        return {**base, "ok": False, "message": "No enclosed space found: the parts don't close around a cavity (or an opening is unplugged)."}
    if s is None or e is None:
        which = "start" if s is None else "end"
        return {**base, "ok": False, "message": f"No room for a {diameter} mm cable within {snap_mm} mm of the {which} point."}
    path = _astar(passable, s, e)
    if path is None:
        return {**base, "ok": False, "message": f"No path for a {diameter} mm cable: somewhere between the two points the gap is narrower."}
    pts = origin + (np.array(path) + 0.5) * pitch
    length = float(np.sum(np.linalg.norm(np.diff(pts, axis=0), axis=1))) + (ds + de) * pitch
    tight = min(float(clearance[p]) for p in path)
    tight_at = pts[int(np.argmin([clearance[p] for p in path]))]
    # straight run from the start, before the first change of direction (room for a plug's bend)
    run = 0.0
    if len(path) > 2:
        d0 = np.subtract(path[1], path[0])
        for a, b in zip(path[1:], path[2:]):
            if not np.array_equal(np.subtract(b, a), d0):
                break
            run += float(np.linalg.norm(d0)) * pitch
        run += float(np.linalg.norm(d0)) * pitch
    return {**base, "ok": True, "length_mm": round(length, 1), "tightest_mm": round(2 * tight, 2),
            "tightest_at": [round(float(c), 1) for c in tight_at], "straight_run_from_start_mm": round(run, 1),
            "path": [[round(float(c), 2) for c in p] for p in pts[:: max(1, len(pts) // 200)]],
            "message": f"Fits: {length:.0f} mm long; the narrowest gap on the way is {2 * tight:.1f} mm wide."}
