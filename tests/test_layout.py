import asyncio
import importlib

import pytest
import trimesh

from app import layout

PRINTER = {"bed_x": 200, "bed_y": 200, "bed_z": 200}


def test_a_tall_rod_is_laid_down():
    m = trimesh.creation.box((5, 5, 120))
    m.apply_transform(layout.orient(m))
    assert m.extents[2] == pytest.approx(5)


def test_a_table_is_flipped_so_it_needs_no_support():
    top = trimesh.creation.box((40, 40, 4), trimesh.transformations.translation_matrix((0, 0, 22)))
    legs = [trimesh.creation.box((4, 4, 20), trimesh.transformations.translation_matrix((x, y, 10)))
            for x in (-18, 18) for y in (-18, 18)]
    table = trimesh.boolean.union([top, *legs])
    table.apply_transform(layout.orient(table))
    assert table.extents[2] == pytest.approx(24)
    assert table.area_faces[(table.triangles_center[:, 2] - table.bounds[0, 2]) < 0.1].sum() == pytest.approx(1600)


def test_parts_that_do_not_fit_one_plate_go_to_more_without_overlapping():
    apart = [trimesh.creation.box((120, 120, 10), trimesh.transformations.translation_matrix((0, 0, 20 * i))) for i in range(3)]
    lay = layout.build(apart, "", PRINTER)
    assert lay.info()["plates"] == 3 and not lay.issues
    for part, plate in zip(lay.parts, lay.plate_of):
        ox, oy = lay.origins[plate - 1]
        assert ox <= part.bounds[0, 0] and part.bounds[1, 0] <= ox + 200
        assert oy <= part.bounds[0, 1] and part.bounds[1, 1] <= oy + 200
        assert part.bounds[0, 2] == pytest.approx(0)


def test_the_3mf_keeps_each_part_on_its_plate(tmp_path):
    from app.cadkit import project3mf

    lay = layout.build([trimesh.creation.box((120, 120, 10)) for _ in range(2)], "", PRINTER)
    layout.write_3mf(lay, tmp_path / "p.3mf")
    proj = project3mf.load(tmp_path / "p.3mf")
    assert len(proj.parts) == 2 and proj.plates == {1: [1], 2: [2]}


def test_the_zip_has_one_stl_per_plate_on_the_bed(tmp_path):
    import io
    import zipfile

    lay = layout.build([trimesh.creation.box((120, 120, 10)),
                        trimesh.creation.box((120, 120, 10), trimesh.transformations.translation_matrix((0, 0, 20)))], "", PRINTER)
    layout.write_zip(lay, tmp_path / "p.zip")
    with zipfile.ZipFile(tmp_path / "p.zip") as z:
        assert z.namelist() == ["plate-1.stl", "plate-2.stl"]
        for name in z.namelist():
            m = trimesh.load(io.BytesIO(z.read(name)), file_type="stl")
            assert (m.bounds[0] >= -0.01).all() and (m.bounds[1, :2] <= 200).all()


def test_overlapping_shapes_are_reported():
    a = trimesh.creation.box((10, 10, 10))
    b = trimesh.creation.box((10, 10, 10), trimesh.transformations.translation_matrix((5, 0, 0)))
    assert "Parts 1 and 2 overlap" in layout.build([a, b], "", PRINTER).issues[0]


def test_an_oversize_part_is_reported_and_a_pinned_one_keeps_its_pose():
    rod = trimesh.creation.box((5, 5, 250))
    lay = layout.build([rod], "// buildplate: keep-orientation 1", PRINTER)
    assert lay.parts[0].extents[2] == pytest.approx(250) and "Part 1" in lay.issues[0]


@pytest.fixture()
def osc(tmp_path, monkeypatch):
    monkeypatch.setenv("BUILDPLATE_DATA", str(tmp_path))
    from app import config, openscad, settings

    for m in (config, settings, openscad):
        importlib.reload(m)
    if not openscad.detect().get("lazy_union"):
        pytest.skip("needs an OpenSCAD with lazy-union")
    return openscad


def test_without_lazy_union_the_design_renders_as_before(osc, monkeypatch):
    real = osc.detect()
    monkeypatch.setattr(osc, "detect", lambda: {**real, "lazy_union": False})
    code = "// buildplate: parts\ncube(10);\ntranslate([20, 0, 0]) cube(5);\n"
    _, stats = asyncio.run(osc.validate(code))
    assert "layout" not in stats and stats["bodies"] == 2


def test_touching_parts_stay_separate(osc):
    code = "// buildplate: parts\ncube([30, 30, 10]);\ntranslate([0, 0, 10]) cube([30, 30, 3]);\n"
    _, stats = asyncio.run(osc.validate(code))
    assert stats["layout"]["parts"] == 2 and stats["layout"]["plates"] == 1 and not stats["issues"]
    p = asyncio.run(osc.export_3mf(code))
    assert len(trimesh.load(str(p), force="scene").geometry) == 2


def test_a_multi_plate_design_downloads_as_a_zip(osc):
    code = "// buildplate: parts\ncube([200, 200, 5]);\ntranslate([0, 0, 5]) cube([200, 200, 5]);\n"
    assert asyncio.run(osc.layout_download(code)).suffix == ".zip"
    assert asyncio.run(osc.layout_download("// buildplate: parts\ncube(10);\n")).suffix == ".stl"
