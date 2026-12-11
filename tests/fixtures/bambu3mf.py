"""Build a small Bambu Studio-style 3MF project for tests: two parts (a case bottom and a
lid), each mesh in its own object file, placed by build items (the lid printed upside
down, so its item has a rotation), on two plates, with extruder assignments, face
counts, print settings, a thumbnail and CC BY-NC-SA attribution. Made here rather than
taken from a download, so it can live in the repo."""

import zipfile

import trimesh

CONTENT_TYPES = """<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
 <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
 <Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>
 <Default Extension="png" ContentType="image/png"/>
</Types>"""
RELS = """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
 <Relationship Target="/3D/3dmodel.model" Id="rel-1" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>
</Relationships>"""
MODEL_RELS = """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
 <Relationship Target="/3D/Objects/object_1.model" Id="rel-1" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>
 <Relationship Target="/3D/Objects/object_3.model" Id="rel-2" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>
</Relationships>"""
LID_PLATE = """  <plate>
    <metadata key="plater_id" value="2"/>
    <metadata key="plater_name" value="Lid"/>
    <model_instance><metadata key="object_id" value="4"/><metadata key="instance_id" value="0"/></model_instance>
  </plate>"""
LID_ON_PLATE_1 = """  <plate>
    <metadata key="plater_id" value="1"/>
    <model_instance><metadata key="object_id" value="4"/><metadata key="instance_id" value="0"/></model_instance>
  </plate>"""
PROJECT_SETTINGS = '{"layer_height": "0.2", "filament_colour": ["#FF0000", "#00AA00"], "printer_model": "Bambu Lab X1 Carbon"}'


def _mesh_xml(mesh, oid):
    v = "".join(f'<vertex x="{x:g}" y="{y:g}" z="{z:g}"/>' for x, y, z in mesh.vertices)
    t = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in mesh.faces)
    return (f'<?xml version="1.0" encoding="UTF-8"?>\n<model unit="millimeter" xml:lang="en-US" '
            f'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
            f'<resources><object id="{oid}" type="model"><mesh><vertices>{v}</vertices><triangles>{t}</triangles>'
            f'</mesh></object></resources><build/></model>')


def bottom_mesh():
    """A 60 x 30 x 12 mm open-top case: a box with a pocket, centred in its own frame."""
    outer = trimesh.creation.box((60, 30, 12))
    pocket = trimesh.creation.box((56, 26, 12))
    pocket.apply_translation((0, 0, 2))
    try:
        return outer.difference(pocket, engine="manifold")
    except Exception:
        return outer


def lid_mesh():
    return trimesh.creation.box((60, 30, 2))


def write(path, one_plate=False):
    """one_plate puts the lid on plate 1 too, 5 mm to the right of the bottom."""
    bottom, lid = bottom_mesh(), lid_mesh()
    root = f"""<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xml:lang="en-US" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
 xmlns:BambuStudio="http://schemas.bambulab.com/package/2021" xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" requiredextensions="p">
 <metadata name="Application">BambuStudio-01.10.00.00</metadata>
 <metadata name="Title">Test tracker case</metadata>
 <metadata name="Designer">Test Designer</metadata>
 <metadata name="License">CC BY-NC-SA</metadata>
 <metadata name="Description">A case for testing.</metadata>
 <resources>
  <object id="2" p:UUID="00000001-61cb-4c03-9d28-80fed5dfa1dc" type="model">
   <components><component p:path="/3D/Objects/object_1.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components>
  </object>
  <object id="4" p:UUID="00000002-61cb-4c03-9d28-80fed5dfa1dc" type="model">
   <components><component p:path="/3D/Objects/object_3.model" objectid="3" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components>
  </object>
 </resources>
 <build>
  <item objectid="2" transform="1 0 0 0 1 0 0 0 1 128 128 6" printable="1"/>
  <item objectid="4" transform="1 0 0 0 -1 0 0 0 -1 {193 if one_plate else 435} 128 1" printable="1"/>
 </build>
</model>"""
    settings = f"""<?xml version="1.0" encoding="UTF-8"?>
<config>
  <object id="2">
    <metadata key="name" value="Bottom"/>
    <metadata key="extruder" value="1"/>
    <part id="1" subtype="normal_part">
      <metadata key="name" value="Bottom"/>
      <metadata key="matrix" value="1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"/>
      <mesh_stat face_count="{len(bottom.faces)}" edges_fixed="0" degenerate_facets="0" facets_removed="0" facets_reversed="0" backwards_edges="0"/>
    </part>
  </object>
  <object id="4">
    <metadata key="name" value="Lid"/>
    <metadata key="extruder" value="2"/>
    <part id="3" subtype="normal_part">
      <metadata key="name" value="Lid"/>
      <mesh_stat face_count="{len(lid.faces)}"/>
    </part>
  </object>
  <plate>
    <metadata key="plater_id" value="1"/>
    <metadata key="plater_name" value="Case"/>
    <model_instance><metadata key="object_id" value="2"/><metadata key="instance_id" value="0"/></model_instance>
  </plate>
{LID_ON_PLATE_1 if one_plate else LID_PLATE}
</config>"""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", CONTENT_TYPES)
        z.writestr("_rels/.rels", RELS)
        z.writestr("3D/_rels/3dmodel.model.rels", MODEL_RELS)
        z.writestr("3D/3dmodel.model", root)
        z.writestr("3D/Objects/object_1.model", _mesh_xml(bottom, 1))
        z.writestr("3D/Objects/object_3.model", _mesh_xml(lid, 3))
        z.writestr("Metadata/model_settings.config", settings)
        z.writestr("Metadata/project_settings.config", PROJECT_SETTINGS)
        z.writestr("Metadata/plate_1.png", b"\x89PNG fake thumbnail")
    return path
