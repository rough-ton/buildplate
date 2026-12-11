"""Open a 3MF project (Bambu Studio, OrcaSlicer, PrusaSlicer or plain 3MF), change its
part meshes, and write it back with everything else intact.

A Bambu project keeps each part's mesh in its own file (3D/Objects/object_N.model),
places it with a build item transform, and keeps plates, extruder and colour
assignments, print settings and face counts in Metadata/. Building a new 3MF from the
meshes loses all of that, so this module edits the project in place:

    proj = project3mf.load("attachments/case.3mf")
    for part in proj.parts.values():
        print(part.object_id, part.name, part.mesh().extents)
    bottom = proj.part("Bottom").mesh()           # in the part's own frame
    ...edit bottom with trimesh / manifold3d...
    report = proj.save("out/case.3mf", replace={proj.part("Bottom").object_id: bottom},
                       metadata={"Title": "Case for Heltec V4"}, bed=(256, 256))

Saving replaces each changed mesh where it is, re-centres it, keeps each item's
rotation (its print orientation), sets Z so the part sits on the bed, updates face
counts, nudges parts apart that now overlap on a plate, and keeps the designer and
license metadata (a remix of a CC BY or BY-NC-SA model must keep its attribution).

Transforms in 3MF are row-vector 3x4 matrices: a point p becomes [x y z 1] @ M, with
M's last row holding the translation. Matrices here are 4x4 in that convention.
"""

from __future__ import annotations

import io
import math
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from lxml import etree

CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
PROD = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"
ROOT_MODEL = "3D/3dmodel.model"
SETTINGS = "Metadata/model_settings.config"
ATTRIBUTION_KEYS = ("Title", "Designer", "DesignerUserId", "License", "Origin", "Description", "Copyright", "Application")
PLATE_STRIDE = 1.2  # Bambu lays plates out in a grid, 1.2 bed sizes apart
GAP = 2.0  # mm between parts when nudging them apart
_PARSER = etree.XMLParser(remove_blank_text=False, huge_tree=True, resolve_entities=False, no_network=True)


def _q(tag: str, ns: str = CORE) -> str:
    return f"{{{ns}}}{tag}"


def parse_transform(text: str | None) -> np.ndarray:
    """A 3MF transform attribute as a 4x4 row-vector matrix (identity when absent)."""
    m = np.eye(4)
    if text:
        v = [float(x) for x in text.split()]
        if len(v) != 12:
            raise ValueError(f"bad 3MF transform: {text!r}")
        m[:3, :3] = np.array(v[:9]).reshape(3, 3)
        m[3, :3] = v[9:]
    return m


def format_transform(m: np.ndarray) -> str:
    vals = list(m[:3, :3].reshape(9)) + list(m[3, :3])
    return " ".join(_num(x) for x in vals)


def _num(x: float) -> str:
    s = f"{float(x):.6f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def apply(m: np.ndarray, pts: np.ndarray) -> np.ndarray:
    """Transform (n, 3) points by a row-vector matrix."""
    return pts @ m[:3, :3] + m[3, :3]


@dataclass
class Part:
    """A mesh object: one part's geometry in its own frame."""
    object_id: int
    name: str
    entry: str  # the zip entry holding its <mesh>
    vertices: np.ndarray
    faces: np.ndarray

    def mesh(self):
        import trimesh

        return trimesh.Trimesh(self.vertices.copy(), self.faces.copy(), process=False)


@dataclass
class Item:
    """A build item: an object placed on the plate."""
    object_id: int
    transform: np.ndarray
    plate: int | None = None
    name: str = ""
    element: Any = field(default=None, repr=False)


@dataclass
class Project:
    path: str
    metadata: dict[str, str]
    parts: dict[int, Part]  # mesh objects by id (unique across the package)
    components: dict[int, list[tuple[int, np.ndarray]]]  # object id -> [(mesh object id, transform)]
    items: list[Item]
    plates: dict[int, list[int]]  # plate number -> object ids
    _files: dict[str, bytes] = field(default_factory=dict, repr=False)
    _trees: dict[str, Any] = field(default_factory=dict, repr=False)
    _ids: dict[tuple[str, int], int] = field(default_factory=dict, repr=False)  # (entry, local id) -> part key
    _root: str = ROOT_MODEL
    _dirty: set = field(default_factory=set, repr=False)  # entries to rewrite; everything else is copied byte for byte

    # ---- reading --------------------------------------------------------------------
    def part(self, name_or_id: str | int) -> Part:
        """A part by its mesh object id or by name (case-insensitive, exact or unique substring)."""
        if isinstance(name_or_id, int) or str(name_or_id).isdigit():
            return self.parts[int(name_or_id)]
        q = str(name_or_id).lower()
        exact = [p for p in self.parts.values() if p.name.lower() == q]
        if exact:
            return exact[0]
        near = [p for p in self.parts.values() if q in p.name.lower()]
        if len(near) == 1:
            return near[0]
        raise KeyError(f"no single part named {name_or_id!r}; parts: {[p.name for p in self.parts.values()]}")

    def item_meshes(self, item: Item) -> list[tuple[int, Any]]:
        """(mesh object id, mesh in plate coordinates) for each part of a build item."""
        out = []
        for mid, ctf in self._flatten(item.object_id):
            p = self.parts[mid]
            m = p.mesh()
            m.vertices = apply(ctf @ item.transform, p.vertices)
            out.append((mid, m))
        return out

    def assembled(self):
        """Every build item as placed on the plates, as one mesh."""
        import trimesh

        meshes = [m for it in self.items for _, m in self.item_meshes(it)]
        return trimesh.util.concatenate(meshes) if meshes else trimesh.Trimesh()

    def summary(self) -> str:
        """A text overview for the agent."""
        lines = [f"{Path(self.path).name}: {len(self.parts)} part meshes, {len(self.items)} build items, "
                 f"{len(self.plates) or 1} plate(s)"]
        for key in ATTRIBUTION_KEYS:
            if self.metadata.get(key):
                lines.append(f"  {key}: {self.metadata[key][:200]}")
        for it in self.items:
            for mid, m in self.item_meshes(it):
                ext = " x ".join(f"{e:.1f}" for e in m.extents)
                lines.append(f"  part {mid} {self.parts[mid].name!r}: {len(m.faces)} faces, {ext} mm, plate {it.plate or 1}")
        return "\n".join(lines)

    def _flatten(self, object_id: int, tf: np.ndarray | None = None, depth: int = 0) -> list[tuple[int, np.ndarray]]:
        tf = np.eye(4) if tf is None else tf
        if depth > 8:
            raise ValueError("3MF components nest too deeply")
        if object_id in self.parts and object_id not in self.components:
            return [(object_id, tf)]
        out = []
        for child, ctf in self.components.get(object_id, []):
            out += self._flatten(child, ctf @ tf, depth + 1)
        return out

    # ---- writing --------------------------------------------------------------------
    def save(self, out: str | Path, replace: dict[int, Any] | None = None, metadata: dict[str, str] | None = None,
             bed: tuple[float, float] | None = None, reseat: bool = True) -> dict[str, Any]:
        """Write the project with the given part meshes replaced (trimesh meshes or
        (vertices, faces) pairs, in the same frame as Part.mesh()). Returns a report."""
        replace = dict(replace or {})
        report: dict[str, Any] = {"replaced": [], "reseated": [], "nudged": [], "warnings": []}
        old_world = {id(it): self._item_bounds(it) for it in self.items}
        for mid, new in replace.items():
            p = self.parts[int(mid)]
            v, f = (np.asarray(new.vertices, float), np.asarray(new.faces, int)) if hasattr(new, "faces") else (np.asarray(new[0], float), np.asarray(new[1], int))
            if not len(f):
                raise ValueError(f"the new mesh for part {mid} ({p.name}) is empty")
            if reseat:
                v = v - (v.min(0) + v.max(0)) / 2  # re-centre in its own frame
            p.vertices, p.faces = v, f
            self._write_mesh(p)
            report["replaced"].append({"part": p.object_id, "name": p.name, "faces": int(len(f))})
        changed = {int(m) for m in replace}
        if reseat and changed:
            for it in self.items:
                if not any(mid in changed for mid, _ in self._flatten(it.object_id)):
                    continue
                self._reseat(it, old_world[id(it)])
                report["reseated"].append(it.object_id)
            report["nudged"] = self._separate(bed, report["warnings"])
        self._update_face_counts()
        if metadata:
            self._set_metadata(metadata)
        self._write(out)
        report["path"] = str(out)
        return report

    def _item_bounds(self, it: Item) -> np.ndarray:
        pts = [m.vertices for _, m in self.item_meshes(it)]
        allp = np.vstack(pts) if pts else np.zeros((1, 3))
        return np.array([allp.min(0), allp.max(0)])

    def _reseat(self, it: Item, old: np.ndarray) -> None:
        """Keep the item's rotation; put it back where it was in X and Y, on the bed in Z."""
        now = self._item_bounds(it)
        centre_old = (old[0] + old[1]) / 2
        centre_now = (now[0] + now[1]) / 2
        delta = np.array([centre_old[0] - centre_now[0], centre_old[1] - centre_now[1], -now[0][2]])
        it.transform = it.transform.copy()
        it.transform[3, :3] += delta
        if it.element is not None:
            it.element.set("transform", format_transform(it.transform))
            self._dirty.add(self._root)

    def _separate(self, bed: tuple[float, float] | None, warnings: list[str]) -> list[int]:
        """Nudge items apart (along X) that overlap on the same plate."""
        moved = []
        by_plate: dict[int, list[Item]] = {}
        for it in self.items:
            by_plate.setdefault(it.plate or 1, []).append(it)
        for plate, items in by_plate.items():
            items = sorted(items, key=lambda i: self._item_bounds(i)[0][0])
            placed: list[np.ndarray] = []
            for it in items:
                b = self._item_bounds(it)
                for _ in range(len(items) + 1):
                    hit = next((p for p in placed if b[0][0] < p[1][0] + GAP and p[0][0] < b[1][0] + GAP
                                and b[0][1] < p[1][1] + GAP and p[0][1] < b[1][1] + GAP), None)
                    if hit is None:
                        break
                    shift = hit[1][0] + GAP - b[0][0]
                    it.transform = it.transform.copy()
                    it.transform[3, 0] += shift
                    b = b + np.array([shift, 0, 0])
                    if it.element is not None:
                        it.element.set("transform", format_transform(it.transform))
                        self._dirty.add(self._root)
                    if it.object_id not in moved:
                        moved.append(it.object_id)
                placed.append(b)
            if bed:
                origin = self._plate_origin(plate, bed)
                for it in items:
                    b = self._item_bounds(it)
                    if b[1][0] - origin[0] > bed[0] + 0.01 or b[0][0] < origin[0] - 0.01 or \
                            b[1][1] - origin[1] > bed[1] + 0.01 or b[0][1] < origin[1] - 0.01:
                        warnings.append(f"Object {it.object_id} ({it.name or 'unnamed'}) now goes past the edge of plate {plate}.")
        return moved

    def _plate_origin(self, plate: int, bed: tuple[float, float]) -> tuple[float, float]:
        n = max(len(self.plates), 1)
        cols = max(1, math.ceil(math.sqrt(n)))
        i = plate - 1
        return ((i % cols) * bed[0] * PLATE_STRIDE, -(i // cols) * bed[1] * PLATE_STRIDE)

    def _write_mesh(self, p: Part) -> None:
        tree = self._trees[p.entry]
        self._dirty.add(p.entry)
        local = next(k for k, v in self._ids.items() if v == p.object_id and k[0] == p.entry)[1]
        obj = next(o for o in tree.iter(_q("object")) if int(o.get("id")) == local)
        mesh = obj.find(_q("mesh"))
        verts = mesh.find(_q("vertices"))
        tris = mesh.find(_q("triangles"))
        # keep per-triangle attributes (colour, paint) only when the face count is unchanged
        keep_attrs = len(tris) == len(p.faces)
        old_attrs = [dict(t.attrib) for t in tris] if keep_attrs else None
        verts.clear()
        tris.clear()
        vq, tq = _q("vertex"), _q("triangle")
        for x, y, z in p.vertices:
            etree.SubElement(verts, vq, x=_num(x), y=_num(y), z=_num(z))
        for i, (a, b, c) in enumerate(p.faces):
            el = etree.SubElement(tris, tq, v1=str(int(a)), v2=str(int(b)), v3=str(int(c)))
            if keep_attrs:
                for k, val in old_attrs[i].items():
                    if k not in ("v1", "v2", "v3"):
                        el.set(k, val)

    def _update_face_counts(self) -> None:
        tree = self._trees.get(SETTINGS)
        if tree is None:
            return
        for obj in tree.iter("object"):
            for part in obj.iter("part"):
                try:
                    pid = int(part.get("id"))
                except (TypeError, ValueError):
                    continue
                if pid not in self.parts:
                    continue
                n = str(len(self.parts[pid].faces))
                for el in part.iter():
                    if el.get("face_count") is not None and el.get("face_count") != n:
                        el.set("face_count", n)
                        self._dirty.add(SETTINGS)
                    if el.tag == "metadata" and el.get("key") == "face_count" and el.get("value") != n:
                        el.set("value", n)
                        self._dirty.add(SETTINGS)

    def _set_metadata(self, values: dict[str, str]) -> None:
        self._dirty.add(self._root)
        root = self._trees[self._root].getroot()
        for key, val in values.items():
            el = next((m for m in root.findall(_q("metadata")) if m.get("name") == key), None)
            if el is None:
                el = etree.Element(_q("metadata"), name=key)
                resources = root.find(_q("resources"))
                (resources.addprevious(el) if resources is not None else root.insert(0, el))
            el.text = str(val)
            self.metadata[key] = str(val)

    def _write(self, out: str | Path) -> None:
        out = Path(out)
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_suffix(out.suffix + ".tmp")
        with zipfile.ZipFile(self.path) as src, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as dst:
            for info in src.infolist():
                if info.filename in self._dirty:
                    data = etree.tostring(self._trees[info.filename], xml_declaration=True, encoding="UTF-8")
                    dst.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED)
                else:
                    dst.writestr(info, src.read(info.filename))
        tmp.replace(out)


def load(path: str | Path) -> Project:
    """Open a 3MF project."""
    path = str(path)
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        root_name = ROOT_MODEL if ROOT_MODEL in names else next((n for n in names if n.lower().endswith(".model") and n.startswith("3D/")), None)
        if root_name is None:
            raise ValueError("not a 3MF file: no 3D/3dmodel.model")
        trees = {root_name: etree.parse(io.BytesIO(z.read(root_name)), _PARSER)}
        if SETTINGS in names:
            trees[SETTINGS] = etree.parse(io.BytesIO(z.read(SETTINGS)), _PARSER)
        root = trees[root_name].getroot()
        metadata = {m.get("name"): (m.text or "") for m in root.findall(_q("metadata")) if m.get("name")}
        proj = Project(path=path, metadata=metadata, parts={}, components={}, items=[], plates={}, _trees=trees, _root=root_name)

        def key_for(entry: str, local: int) -> int:
            k = (entry, local)
            if k not in proj._ids:
                # ids are only unique within a file; give external ones fresh keys if they clash
                want = local
                while want in proj._ids.values():
                    want += 10000
                proj._ids[k] = want
            return proj._ids[k]

        def read_objects(entry: str) -> None:
            tree = trees.get(entry)
            if tree is None:
                if entry not in names:
                    raise ValueError(f"3MF refers to {entry}, which isn't in the file")
                tree = trees[entry] = etree.parse(io.BytesIO(z.read(entry)), _PARSER)
            for obj in tree.getroot().iter(_q("object")):
                oid = key_for(entry, int(obj.get("id")))
                mesh = obj.find(_q("mesh"))
                if mesh is not None:
                    v = np.array([[float(e.get("x")), float(e.get("y")), float(e.get("z"))] for e in mesh.find(_q("vertices"))], float).reshape(-1, 3)
                    f = np.array([[int(e.get("v1")), int(e.get("v2")), int(e.get("v3"))] for e in mesh.find(_q("triangles"))], int).reshape(-1, 3)
                    proj.parts[oid] = Part(oid, obj.get("name") or "", entry, v, f)
                comps = obj.find(_q("components"))
                if comps is not None:
                    lst = []
                    for c in comps.findall(_q("component")):
                        target = (c.get(_q("path", PROD)) or "").lstrip("/") or entry
                        if target != entry and target not in trees:
                            read_objects(target)
                        lst.append((key_for(target, int(c.get("objectid"))), parse_transform(c.get("transform"))))
                    proj.components[oid] = lst

        read_objects(root_name)
        names_by_obj = _settings_names(trees.get(SETTINGS))
        for pid, nm in names_by_obj.get("parts", {}).items():
            if pid in proj.parts and not proj.parts[pid].name:
                proj.parts[pid].name = nm
        for el in root.find(_q("build")) if root.find(_q("build")) is not None else []:
            if el.tag != _q("item"):
                continue
            oid = key_for(root_name, int(el.get("objectid")))
            proj.items.append(Item(oid, parse_transform(el.get("transform")), name=names_by_obj.get("objects", {}).get(oid, ""), element=el))
        proj.plates = _plates(trees.get(SETTINGS))
        for plate, objs in proj.plates.items():
            for it in proj.items:
                if it.object_id in objs:
                    it.plate = plate
        # parts without a name: use the object's name
        for it in proj.items:
            for mid, _ in proj._flatten(it.object_id):
                if not proj.parts[mid].name:
                    proj.parts[mid].name = it.name or f"part {mid}"
    return proj


def _settings_names(tree) -> dict[str, dict[int, str]]:
    out: dict[str, dict[int, str]] = {"objects": {}, "parts": {}}
    if tree is None:
        return out
    for obj in tree.getroot().iter("object"):
        try:
            oid = int(obj.get("id"))
        except (TypeError, ValueError):
            continue
        nm = next((m.get("value") for m in obj.findall("metadata") if m.get("key") == "name"), None)
        if nm:
            out["objects"][oid] = nm
        for part in obj.findall("part"):
            pn = next((m.get("value") for m in part.findall("metadata") if m.get("key") == "name"), None)
            try:
                if pn:
                    out["parts"][int(part.get("id"))] = pn
            except (TypeError, ValueError):
                pass
    return out


def _plates(tree) -> dict[int, list[int]]:
    plates: dict[int, list[int]] = {}
    if tree is None:
        return plates
    for plate in tree.getroot().iter("plate"):
        num = next((m.get("value") for m in plate.findall("metadata") if m.get("key") == "plater_id"), None)
        if num is None or not re.fullmatch(r"\d+", num):
            continue
        objs = []
        for inst in plate.iter("model_instance"):
            oid = next((m.get("value") for m in inst.findall("metadata") if m.get("key") == "object_id"), None)
            if oid and oid.isdigit():
                objs.append(int(oid))
        plates.setdefault(int(num), []).extend(o for o in objs if o not in plates.get(int(num), []))
    return plates


def attribution(path: str | Path) -> dict[str, str]:
    """The designer and license metadata of a 3MF (empty for other files)."""
    try:
        return {k: v for k, v in load(path).metadata.items() if k in ATTRIBUTION_KEYS and v}
    except Exception:
        return {}


def non_commercial(meta: dict[str, str]) -> bool:
    """Whether a license forbids commercial use (CC BY-NC and the like)."""
    lic = (meta.get("License") or "").upper().replace("_", "-")
    return bool(re.search(r"\bNC\b|NON-?COMMERCIAL|-NC-|BY-NC", lic))
