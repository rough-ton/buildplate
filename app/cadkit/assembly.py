"""Rebuild an assembly from parts exported each in its own frame.

STL and 3MF parts usually come out of CAD centred on their own origin, with nothing
saying how they stack. To put them back together:

    from cadkit import assembly as A, mesh as M
    top_holes = A.holes(top, "z")                 # screw holes in a mid-height section
    base_holes = A.holes(base, "z")
    dx, dy, n = A.match_holes(base_holes, top_holes)   # offset that lines most holes up
    top = top.copy(); top.apply_translation((dx, dy, 0))
    top.apply_translation(A.stack(base, top, "z"))      # down onto the base until they touch
    print(A.interference({"base": base, "top": top}))   # [] when nothing overlaps

Don't assume mirroring or orientation: check the result against photos of the product.
"""

from __future__ import annotations

import itertools
import math
from typing import Sequence

import numpy as np

from . import mesh as M


def holes(mesh, axis: str = "z", at: float | None = None, max_diameter: float = 8.0, min_circularity: float = 0.85) -> list[dict]:
    """Round holes in the cross-section at axis = at (default: mid-way), as
    {center: (u, v), diameter} in the section plane's coordinates, sorted by position."""
    lo, hi = mesh.bounds[0][M.AXES[axis]], mesh.bounds[1][M.AXES[axis]]
    at = (lo + hi) / 2 if at is None else at
    out = []
    for poly in M.section(mesh, axis, at):
        if M.signed_area(poly) >= 0:
            continue  # an outline, not a hole
        p = np.asarray(poly, float)
        area = -M.signed_area(p)
        perim = float(np.sum(np.linalg.norm(p - np.roll(p, -1, axis=0), axis=1)))
        circ = 4 * math.pi * area / (perim * perim) if perim else 0
        d = 2 * math.sqrt(area / math.pi)
        if circ >= min_circularity and d <= max_diameter:
            c = p.mean(axis=0)
            out.append({"center": (round(float(c[0]), 3), round(float(c[1]), 3)), "diameter": round(d, 3)})
    return sorted(out, key=lambda h: h["center"])


def match_holes(fixed: Sequence[dict], moving: Sequence[dict], tol: float = 0.3, same_size: float = 0.6) -> tuple[float, float, int]:
    """The (du, dv) offset to add to `moving` so the most holes line up with `fixed`
    (comparing differences between hole pairs, so it works whatever each part's origin).
    Returns (du, dv, holes matched)."""
    best = (0.0, 0.0, 0)
    f = [np.array(h["center"]) for h in fixed]
    m = [np.array(h["center"]) for h in moving]
    for (i, a), (j, b) in itertools.product(enumerate(f), enumerate(m)):
        if abs(fixed[i]["diameter"] - moving[j]["diameter"]) > same_size:
            continue
        off = a - b
        matched = [(k, l) for k, fa in enumerate(f) for l, mb in enumerate(m) if np.linalg.norm(fa - (mb + off)) <= tol]
        if len(matched) > best[2]:
            refined = np.mean([f[k] - m[l] for k, l in matched], axis=0)
            best = (round(float(refined[0]), 4), round(float(refined[1]), 4), len(matched))
    return best


def stack(fixed, moving, axis: str = "z", toward: int = -1, precision: float = 0.01, gap: float = 0.0) -> np.ndarray:
    """How far to move `moving` along the axis (towards -axis when toward=-1) so it rests
    against `fixed` without overlapping. Starts it clear on the far side, then closes in.
    Returns the translation vector to apply."""
    i = M.AXES[axis]
    n = np.zeros(3)
    n[i] = 1.0
    fixed_m = M.to_manifold(fixed)
    moving_m = M.to_manifold(moving)
    if toward < 0:
        start = fixed.bounds[1][i] - moving.bounds[0][i] + 1.0  # moving's bottom 1 mm above fixed's top
    else:
        start = fixed.bounds[0][i] - moving.bounds[1][i] - 1.0
    travel = abs(start) + (moving.bounds[1][i] - moving.bounds[0][i]) + (fixed.bounds[1][i] - fixed.bounds[0][i]) + 2

    def overlaps(t: float) -> bool:
        return float((fixed_m ^ moving_m.translate((n * t).tolist())).volume()) > 1e-6

    if overlaps(start):
        raise ValueError("the parts overlap even when moved clear; check their X/Y alignment")
    # step towards fixed until they overlap, then bisect back to the touching point
    step = max(precision * 16, 0.5)
    t_clear, t = start, start
    moved = 0.0
    while moved < travel:
        t = t_clear + toward * step
        if overlaps(t):
            break
        t_clear = t
        moved += step
    else:
        return n * (t_clear - toward * gap)  # never touches: it falls past (no contact along this line)
    lo, hi = t_clear, t
    while abs(hi - lo) > precision:
        mid = (lo + hi) / 2
        lo, hi = (lo, mid) if overlaps(mid) else (mid, hi)
    return n * (lo - toward * gap)


def interference(parts: dict, min_volume: float = 0.01) -> list[dict]:
    """Every pair of parts (by name) that overlaps by more than min_volume mm3."""
    names = list(parts)
    mans = {k: M.to_manifold(v) for k, v in parts.items()}
    out = []
    for a, b in itertools.combinations(names, 2):
        vol = float((mans[a] ^ mans[b]).volume())
        if vol > min_volume:
            out.append({"a": a, "b": b, "volume_mm3": round(vol, 3)})
    return out
