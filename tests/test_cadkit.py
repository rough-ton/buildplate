"""The agent's CAD toolbox (issue #48, part 4)."""

import numpy as np
import pytest
import trimesh

from app.cadkit import assembly as A
from app.cadkit import check as C
from app.cadkit import components as K
from app.cadkit import mesh as M
from app.cadkit import render as V
from app.cadkit import route as R


def holes_plate(z0, h, holes=((-25, -10), (-25, 10), (25, -10), (25, 10)), d=2.5):
    plate = M.box((-30, -15, z0), (30, 15, z0 + h))
    cutters = [trimesh.creation.cylinder(radius=d / 2, height=h + 10).apply_translation((x, y, z0 + h / 2)) for x, y in holes]
    return M.difference(plate, *cutters)


def test_stretch_keeps_features_and_stays_one_solid():
    part = holes_plate(0, 10)
    longer = M.stretch(part, "x", 0.0, 13.0)
    assert np.allclose(longer.extents, (73, 30, 10))
    rep = M.report(longer)
    assert rep["watertight"] and rep["bodies"] == 1 and rep["bad_edges"] == 0
    # the holes beyond the plane moved with their side; the others stayed
    xs = sorted({h["center"][0] for h in A.holes(longer, "z")})
    assert xs == pytest.approx([-25, 38])
    shorter = M.stretch(part, "x", 0.0, -10.0)
    assert np.allclose(shorter.extents, (50, 30, 10)) and M.report(shorter)["watertight"]
    assert np.allclose(M.stretch(part, "z", 5.0, 10.0).extents, (60, 30, 20))


def test_constant_ranges_find_safe_planes():
    cup = M.difference(M.box((-30, -15, 0), (30, 15, 12)), M.box((-28, -13, 2), (28, 13, 20)))
    ranges = M.constant_ranges(cup, "z")
    assert any(lo <= 3 and hi >= 11 for lo, hi in ranges)  # the walls above the floor


def test_recut_moves_a_window():
    wall = M.difference(M.box((-30, -2, 0), (30, 2, 20)), M.box((-5, -3, 5), (5, 3, 9)))
    moved = M.recut(wall, (-6, -2, 4), (6, 2, 10), (15, 0, 0))
    assert M.report(moved)["watertight"] and np.allclose(moved.extents, (60, 4, 20))
    # the old window is filled, the new one is open
    assert moved.contains([[0, 0, 7]])[0] and not moved.contains([[15, 0, 7]])[0]
    with pytest.raises(ValueError, match="no empty space"):
        M.recut(wall, (-20, -1, 12), (-10, 1, 18), (1, 0, 0))


def test_fill_footprint_and_primitives():
    cup = M.difference(M.box((-30, -15, 0), (30, 15, 12)), M.box((-28, -13, 2), (28, 13, 20)))
    full = M.fill_footprint(cup, "z", 0, 12, at=6)
    assert full.volume == pytest.approx(60 * 30 * 12, rel=1e-6)
    for ax, want in (("x", (5, 20, 10)), ("y", (20, 5, 10)), ("z", (20, 10, 5))):
        assert np.allclose(M.rounded_rect_prism(20, 10, 2, 5, ax).extents, want)
    assert np.allclose(M.stadium_prism(20, 6, 3).extents, (20, 6, 3))
    tunnel = M.teardrop_tunnel((-40, 0, 6), (40, 0, 6), 2)
    assert tunnel.is_watertight and np.allclose(tunnel.extents, (80, 4, 2 + 2 * np.sqrt(2)), atol=1e-3)
    mouth = M.chamfered_opening([(-5, -3), (5, -3), (5, 3), (-5, 3)], depth=6, chamfer=1, at=6)
    assert np.allclose(mouth.bounds, [[-6, -4, 0], [6, 4, 6]], atol=0.01)
    # a clockwise outline still gives the right solid (an empty one would be a silent no-op)
    assert M.cross_section([(0, 0), (0, 5), (5, 5), (5, 0)]).area() == pytest.approx(25)


def test_rebuild_an_assembly_from_parts_in_their_own_frames():
    base = holes_plate(0, 10)
    top = holes_plate(0, 4)
    top.apply_translation((7, -3, 40))
    du, dv, n = A.match_holes(A.holes(base, "z"), A.holes(top, "z"))
    assert (du, dv, n) == (-7.0, 3.0, 4)
    top.apply_translation((du, dv, 0))
    top.apply_translation(A.stack(base, top, "z"))
    assert top.bounds[0][2] == pytest.approx(10, abs=0.02)
    assert C.interference({"base": base, "top": top}) == []
    sunk = top.copy()
    sunk.apply_translation((0, 0, -1))
    assert C.interference({"base": base, "top": sunk})[0]["volume_mm3"] > 100


def test_fastener_and_wall_checks():
    base, top = holes_plate(0, 10), holes_plate(10, 4)
    cols = C.fasteners({"base": base, "top": top})
    assert len(cols) == 4 and all(c["stack_mm"] == pytest.approx(14) and c["longest_screw_mm"] == 12 for c in cols)
    assert all(c["parts"]["base"]["edge_mm"] == pytest.approx(5 - 1.25, abs=0.05) for c in cols)
    tight = C.fasteners({"p": holes_plate(0, 6, holes=((-29, 0),), d=1.5)})
    assert tight[0]["warnings"]  # 0.25 mm from the edge
    walls = C.wall_thickness(M.difference(M.box((-20, -20, 0), (20, 20, 20)), M.box((-18, -18, 2), (18, 18, 30))))
    assert walls["min_mm"] == pytest.approx(2.0, abs=0.05)


def test_cable_route():
    shell = M.difference(M.box((-30, -20, 0), (30, 20, 20)), M.box((-28, -18, 2), (28, 18, 18)))
    res = R.route_cable({"shell": shell}, (-25, -15, 5), (25, 15, 15), diameter=2.0, pitch=1.0)
    assert res["ok"] and 60 < res["length_mm"] < 90 and res["tightest_mm"] >= 2.0
    # a wall across the middle with a 3 mm slot: a 2 mm cable fits, a 5 mm one doesn't
    divider = M.difference(M.box((-1, -18, 2), (1, 18, 18)), M.box((-2, -1.5, 8), (2, 1.5, 11)))
    both = {"shell": shell, "divider": divider}
    assert R.route_cable(both, (-20, 0, 9), (20, 0, 9), diameter=2.0, pitch=0.5)["ok"]
    blocked = R.route_cable(both, (-20, 0, 9), (20, 0, 9), diameter=5.0, pitch=0.5)
    assert not blocked["ok"] and "narrower" in blocked["message"]
    # an opening to the outside, plugged, still counts as enclosed
    holed = M.difference(shell, M.box((28, -3, 8), (31, 3, 12)))
    assert R.route_cable({"shell": holed}, (-25, 0, 10), (25, 0, 10), diameter=2.0, pitch=1.0,
                         plugs=[((27.5, -4, 7), (31, 4, 13))])["ok"]


def test_render_is_not_mirrored():
    # a plate with a hole at -X, -Y: in the top view it is bottom-left, in the front view left
    plate = M.difference(M.box((-30, -15, 0), (30, 15, 4)), M.box((-26, -11, -1), (-20, -5, 5)))
    top = np.asarray(V.view({"p": plate}, "top", size=200)).astype(int).sum(axis=2)
    h, w = top.shape
    bg = 255 * 3
    hole_px = np.argwhere(top[h // 2 - 30:h // 2 + 30, w // 2 - 90:w // 2 + 90] == bg)
    assert len(hole_px) and hole_px[:, 1].mean() < 90 and hole_px[:, 0].mean() > 30  # left half, lower half
    sheet = V.sheet({"p": plate}, size=150)
    assert sheet.size == (300, 300)
    sec = V.section_image({"p": plate}, "z", 2.0, standins={"s": M.box((0, 0, 0), (10, 10, 4))})
    assert sec.size == (600, 600)


def test_components():
    assert "heltec_wifi_lora_32_v4" in K.list()
    board = K.heltec_v4()
    assert np.allclose(board["board"].extents, (51.7, 25.4, 1.2))
    assert board["oled"].bounds[1][2] == pytest.approx(1.2 + 5.2)  # glass top 5.2 mm above the PCB
    assert "oled" in board["_estimates"] and "board" not in board["_estimates"]
    assert board["battery_jst_sh125_plug"].bounds[0][0] < board["battery_jst_sh125"].bounds[0][0]  # plug out of the -X side
    moved = K.place(board, translate=(0, 0, 3), rotate_z=180)
    assert moved["board"].bounds[0][2] == pytest.approx(3) and moved["_estimates"] == board["_estimates"]
    cell = K.pouch_lipo(36, 67, 12)
    assert cell["cell"].extents[2] == pytest.approx(13.2)  # 10 % swell room
    sma = K.sma_bulkhead(panel=2.5)
    assert sma["hole"].extents[0] == pytest.approx(6.5, abs=0.05)
