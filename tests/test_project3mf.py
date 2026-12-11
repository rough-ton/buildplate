"""Editing a Bambu 3MF project in place (issue #48): plates, extruders, orientation,
settings and attribution survive; face counts and placement follow the new meshes."""

import sys
import zipfile
from pathlib import Path

import numpy as np
import pytest
import trimesh

sys.path.insert(0, str(Path(__file__).parent / "fixtures"))
import bambu3mf  # noqa: E402

from app.cadkit import project3mf  # noqa: E402


@pytest.fixture()
def case(tmp_path):
    return bambu3mf.write(tmp_path / "case.3mf")


def test_load(case):
    proj = project3mf.load(case)
    assert {p.name for p in proj.parts.values()} == {"Bottom", "Lid"}
    assert proj.part("bottom").object_id == 1 and proj.part("Lid").object_id == 3
    assert proj.plates == {1: [2], 2: [4]}
    assert [(it.object_id, it.plate) for it in proj.items] == [(2, 1), (4, 2)]
    assert proj.metadata["Designer"] == "Test Designer" and project3mf.non_commercial(proj.metadata)
    assert np.allclose(proj.part("Bottom").mesh().extents, (60, 30, 12))
    # placed: the bottom sits on plate 1 at (128, 128) with its base on the bed
    (_, bottom), = proj.item_meshes(proj.items[0])
    assert np.allclose(bottom.bounds[0], (98, 113, 0)) and np.allclose(bottom.bounds[1], (158, 143, 12))
    s = proj.summary()
    assert "2 part meshes, 2 build items, 2 plate(s)" in s and "License: CC BY-NC-SA" in s


def test_replace_a_part_keeps_everything_else(case, tmp_path):
    proj = project3mf.load(case)
    bottom = proj.part("Bottom")
    taller = bottom.mesh()
    taller.vertices[:, 2] *= 22 / 12  # 10 mm taller
    taller.vertices[:, 0] *= 73 / 60  # 13 mm longer
    out = tmp_path / "out" / "case.3mf"
    report = proj.save(out, replace={bottom.object_id: taller}, metadata={"Title": "Case for Heltec V4"}, bed=(256, 256))
    assert report["replaced"] == [{"part": 1, "name": "Bottom", "faces": len(taller.faces)}] and report["reseated"] == [2]

    again = project3mf.load(out)
    # the new mesh, re-centred in its own frame
    new = again.part("Bottom").mesh()
    assert np.allclose(new.extents, (73, 30, 22)) and np.allclose((new.bounds[0] + new.bounds[1]) / 2, 0, atol=1e-6)
    # back where it was in X/Y, on the bed in Z, rotation untouched
    (_, placed), = again.item_meshes(again.items[0])
    assert np.allclose((placed.bounds[0][:2] + placed.bounds[1][:2]) / 2, (128, 128)) and abs(placed.bounds[0][2]) < 1e-6
    # the lid wasn't touched: same mesh, same upside-down placement
    assert np.allclose(again.items[1].transform, proj.items[1].transform)
    assert again.items[1].transform[1, 1] == -1
    # plates, extruders, settings, thumbnail and attribution kept; title and face count updated
    assert again.plates == {1: [2], 2: [4]}
    with zipfile.ZipFile(out) as z, zipfile.ZipFile(case) as orig:
        assert z.read("Metadata/project_settings.config") == orig.read("Metadata/project_settings.config")
        assert z.read("Metadata/plate_1.png") == orig.read("Metadata/plate_1.png")
        assert z.read("3D/Objects/object_3.model") == orig.read("3D/Objects/object_3.model")
        settings = z.read("Metadata/model_settings.config").decode()
    assert f'face_count="{len(taller.faces)}"' in settings and 'key="extruder" value="2"' in settings
    assert again.metadata["Title"] == "Case for Heltec V4"
    assert again.metadata["Designer"] == "Test Designer" and again.metadata["License"] == "CC BY-NC-SA"
    # slicers and trimesh can still read it
    scene = trimesh.load(str(out))
    assert len(scene.geometry) == 2


def test_overlapping_parts_are_nudged_apart(tmp_path):
    """Two parts on one plate: growing the first pushes the second along X."""
    path = bambu3mf.write(tmp_path / "case.3mf", one_plate=True)
    proj = project3mf.load(path)
    assert proj.items[0].plate == proj.items[1].plate == 1
    wide = proj.part("Bottom").mesh()
    wide.vertices[:, 0] *= 1.5  # 90 mm long: now reaches past the lid
    report = proj.save(tmp_path / "out.3mf", replace={1: wide}, bed=(256, 256))
    assert report["nudged"] == [4]
    again = project3mf.load(tmp_path / "out.3mf")
    a, b = again._item_bounds(again.items[0]), again._item_bounds(again.items[1])
    assert b[0][0] >= a[1][0] + project3mf.GAP - 1e-6


def test_plain_3mf_with_inline_meshes(tmp_path):
    scene = trimesh.Scene([trimesh.creation.box((10, 10, 10))])
    path = tmp_path / "plain.3mf"
    scene.export(str(path))
    proj = project3mf.load(path)
    assert len(proj.parts) == 1 and len(proj.items) == 1
    pid = next(iter(proj.parts))
    proj.save(tmp_path / "plain-out.3mf", replace={pid: trimesh.creation.box((20, 10, 10))})
    assert np.allclose(project3mf.load(tmp_path / "plain-out.3mf").assembled().extents, (20, 10, 10))


def test_transform_round_trip():
    m = project3mf.parse_transform("1 0 0 0 -1 0 0 0 -1 435 128 1")
    assert np.allclose(project3mf.apply(m, np.array([[1.0, 2.0, 3.0]])), [[436, 126, -2]])
    assert project3mf.format_transform(m) == "1 0 0 0 -1 0 0 0 -1 435 128 1"
