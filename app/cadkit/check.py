"""Fit checks for an assembly: interference, wall thickness, fasteners.

    from cadkit import check as C
    C.interference({"case": case, "lid": lid, "board": board_standin})   # overlapping pairs
    C.wall_thickness(case)                     # {"min_mm", "p5_mm", "median_mm", "thin_spots"}
    C.fasteners({"bottom": bottom, "top": top}, axis="z")  # screw columns, edge distances, lengths

Fastener lengths are a starting point: they assume a screw from the top of the stack
that must not poke out of the bottom, and list standard metric lengths that fit.
"""

from __future__ import annotations

import math

import numpy as np

from . import assembly as A
from . import mesh as M

STANDARD_LENGTHS = (3, 4, 5, 6, 8, 10, 12, 14, 16, 18, 20, 22, 25, 30, 35, 40)


def interference(parts: dict, min_volume: float = 0.01) -> list[dict]:
    """Pairs of parts (and stand-in components) that overlap: [] means everything fits."""
    return A.interference(parts, min_volume)


def wall_thickness(mesh, samples: int = 3000, thin: float = 1.2, seed: int = 0) -> dict:
    """Wall thickness measured by rays cast inward from points on the surface."""
    import trimesh

    pts, idx = trimesh.sample.sample_surface(mesh, samples, seed=seed)
    normals = mesh.face_normals[idx]
    origins = pts - normals * 1e-4
    locs, ray_idx, _ = mesh.ray.intersects_location(origins, -normals, multiple_hits=False)
    if not len(ray_idx):
        return {"min_mm": None, "p5_mm": None, "median_mm": None, "thin_spots": 0}
    d = np.linalg.norm(locs - origins[ray_idx], axis=1)
    d = d[d > 1e-3]
    thin_pts = origins[ray_idx][: len(d)][d < thin] if len(d) else np.zeros((0, 3))
    return {"min_mm": round(float(d.min()), 3), "p5_mm": round(float(np.percentile(d, 5)), 3),
            "median_mm": round(float(np.median(d)), 3), "thin_spots": int((d < thin).sum()),
            "thin_examples": [tuple(round(float(c), 2) for c in p) for p in thin_pts[:5]]}


def _solid_length_along(parts: dict, axis: str, center: tuple[float, float], step: float = 0.05) -> tuple[float, float, float]:
    """(material length, lowest, highest) along a line parallel to the axis through center."""
    i = M.AXES[axis]
    others = [k for k in range(3) if k != i]
    lo = min(p.bounds[0][i] for p in parts.values())
    hi = max(p.bounds[1][i] for p in parts.values())
    ts = np.arange(lo + step / 2, hi, step)
    pts = np.zeros((len(ts), 3))
    pts[:, i] = ts
    pts[:, others[0]], pts[:, others[1]] = center
    inside = np.zeros(len(ts), bool)
    for p in parts.values():
        inside |= p.contains(pts)
    return float(inside.sum() * step), float(lo), float(hi)


def fasteners(parts: dict, axis: str = "z", max_diameter: float = 4.5, min_edge: float = 1.2) -> list[dict]:
    """Screw columns through a stack of placed parts. For each: which parts it passes,
    the hole size in each, the distance from the hole to the part's outer edge, the stack
    height it spans and the standard screw lengths that fit without poking out."""
    from shapely.geometry import Point

    i = M.AXES[axis]
    found: list[dict] = []
    for name, part in parts.items():
        lo, hi = part.bounds[0][i], part.bounds[1][i]
        for frac in (0.25, 0.5, 0.75):
            at = lo + (hi - lo) * frac
            for h in A.holes(part, axis, at, max_diameter):
                col = next((c for c in found if math.dist(c["center"], h["center"]) < 0.5), None)
                if col is None:
                    col = {"center": h["center"], "parts": {}}
                    found.append(col)
                rec = col["parts"].setdefault(name, {"diameters": set(), "edge_mm": None})
                rec["diameters"].add(round(h["diameter"], 2))
                shape = M.section_shapely(part, axis, at)
                if not shape.is_empty:
                    outer = shape.convex_hull.exterior if hasattr(shape.convex_hull, "exterior") else None
                    if outer is not None:
                        edge = outer.distance(Point(h["center"])) - h["diameter"] / 2
                        rec["edge_mm"] = round(edge, 2) if rec["edge_mm"] is None else min(rec["edge_mm"], round(edge, 2))
    out = []
    for col in found:
        material, lo, hi = _solid_length_along(parts, axis, col["center"])
        span = hi - lo
        fits = [L for L in STANDARD_LENGTHS if L <= span - 0.5]
        warnings = [f"{n}: only {r['edge_mm']} mm from the hole to the outside" for n, r in col["parts"].items()
                    if r["edge_mm"] is not None and r["edge_mm"] < min_edge]
        out.append({
            "center": col["center"],
            "parts": {n: {"diameters": sorted(r["diameters"]), "edge_mm": r["edge_mm"]} for n, r in col["parts"].items()},
            "stack_mm": round(span, 2), "material_mm": round(material, 2),
            "longest_screw_mm": fits[-1] if fits else None, "warnings": warnings,
        })
    return out
