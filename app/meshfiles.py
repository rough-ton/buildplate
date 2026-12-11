"""Designs saved as files rather than OpenSCAD source (issue #48).

When the agent edits an attached model instead of writing OpenSCAD, it submits a file
from its working folder: a 3MF project (multi-part, with plates and settings) or an
STL, optionally with the script that produced it (its recipe). This module checks such
a file for printing the way OpenSCAD designs are checked, and stores a copy with the
version, since the working folder keeps changing.

A version made this way has kind "mesh". Its files live in
/data/designs/<design id>/v<version>/: the model, view.stl (every part as placed, for
Studio's viewer), and the recipe script if there is one.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

from . import config, openscad
from .cadkit import project3mf

MODEL_TYPES = (".3mf", ".stl")
MAX_MODEL = 200 * 1024 * 1024


class FileProblem(ValueError):
    """A submitted file that can't be used; the message is for the agent."""


def resolve(root: Path, rel: str) -> Path:
    """A file inside the workspace, or FileProblem."""
    rel = (rel or "").strip()
    if not rel:
        raise FileProblem("model_file is empty.")
    base = root.resolve()
    p = (base / rel).resolve()
    if base not in p.parents:
        raise FileProblem(f"{rel} is outside the working folder.")
    if not p.is_file():
        raise FileProblem(f"{rel} doesn't exist.")
    return p


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def stats_for(path: Path) -> dict[str, Any]:
    """Printability stats for an STL or 3MF, in the same shape as an OpenSCAD design's.
    A 3MF project is checked part by part as placed on its plates, so a project spread
    over several plates isn't flagged for being bigger than one bed."""
    import trimesh

    suffix = path.suffix.lower()
    if suffix == ".stl":
        return openscad.mesh_stats(path)
    if suffix != ".3mf":
        raise FileProblem("Submit a .3mf or .stl file.")
    try:
        proj = project3mf.load(path)
    except Exception as exc:
        raise FileProblem(f"Couldn't read {path.name} as a 3MF project: {exc}") from exc
    if not proj.items:
        raise FileProblem(f"{path.name} has no parts placed on a plate.")
    from .settings import store

    printer = store.get()["printer"]
    issues: list[str] = []
    triangles = 0
    volume = 0.0
    watertight = True
    meshes = []
    for it in proj.items:
        for mid, m in proj.item_meshes(it):
            name = proj.parts[mid].name or f"part {mid}"
            meshes.append(m)
            triangles += len(m.faces)
            if m.is_watertight:
                volume += float(m.volume)
            else:
                watertight = False
                issues.append(f"{name}: not watertight; slicers may misbehave.")
            ext = m.extents
            if ext[0] > printer["bed_x"] or ext[1] > printer.get("bed_y", printer["bed_x"]) or ext[2] > printer["bed_z"]:
                issues.append(f"{name} ({ext[0]:.1f} x {ext[1]:.1f} x {ext[2]:.1f} mm) is bigger than the build volume.")
        lo = min(float(m.bounds[0][2]) for _, m in proj.item_meshes(it))
        if abs(lo) > 0.05:
            issues.append(f"Object {it.name or it.object_id} isn't on the bed (lowest point Z = {lo:.2f} mm).")
    allm = trimesh.util.concatenate(meshes)
    lo, hi = allm.bounds
    stats: dict[str, Any] = {
        "triangles": int(triangles), "watertight": watertight, "volume_mm3": round(volume, 2) if watertight else None,
        "size_mm": [round(float(x), 2) for x in allm.extents], "min_mm": [round(float(x), 2) for x in lo],
        "max_mm": [round(float(x), 2) for x in hi], "bodies": len(meshes), "parts": len(meshes),
        "plates": len(proj.plates) or 1, "issues": issues, "printer": printer["name"],
    }
    if stats["volume_mm3"]:
        stats["est_filament_g_pla"] = round(stats["volume_mm3"] / 1000 * 1.24, 1)
    return stats


def view_mesh(path: Path, out: Path) -> Path:
    """Every part as placed, as one STL, for previews and Studio's viewer."""
    import trimesh

    if path.suffix.lower() == ".3mf":
        mesh = project3mf.load(path).assembled()
    else:
        mesh = trimesh.load(str(path), force="mesh")
    out.parent.mkdir(parents=True, exist_ok=True)
    mesh.export(str(out))
    return out


def report(path: Path, stats: dict[str, Any]) -> str:
    lines = [f"Model file: {path.name}"]
    lines.append(f"Size: {stats['size_mm'][0]} x {stats['size_mm'][1]} x {stats['size_mm'][2]} mm overall, "
                 f"triangles: {stats['triangles']}, watertight: {stats['watertight']}"
                 + (f", {stats['parts']} parts on {stats['plates']} plate(s)" if stats.get("parts") else ""))
    if stats.get("volume_mm3"):
        lines.append(f"Volume: {stats['volume_mm3']} mm3 (about {stats.get('est_filament_g_pla')} g PLA)")
    lines.append("Issues: " + ("; ".join(stats["issues"]) if stats["issues"] else "none"))
    return "\n".join(lines)


async def check(root: Path, rel: str, want_image: bool) -> tuple[str, dict[str, Any], str | None]:
    """Like agent._check, for a model file in the workspace: (report for the model,
    {ok, stats, events}, preview image)."""
    import base64

    events: list[dict[str, Any]] = []
    try:
        p = resolve(root, rel)
        if p.stat().st_size > MAX_MODEL:
            raise FileProblem(f"{rel} is larger than {MAX_MODEL // 1024 // 1024} MB.")
        stats = await asyncio.to_thread(stats_for, p)
    except FileProblem as exc:
        events.append({"type": "check", "ok": False, "error": str(exc)})
        return f"Check FAILED: {exc}", {"ok": False, "events": events}, None
    except Exception as exc:
        events.append({"type": "check", "ok": False, "error": str(exc)})
        return f"Check FAILED: couldn't read {rel}: {exc}", {"ok": False, "events": events}, None
    events.append({"type": "check", "ok": True, "stats": stats})
    img = None
    try:
        stl = await asyncio.to_thread(view_mesh, p, config.CACHE_DIR / f"view-{_sha256(p)[:16]}.stl")
        png, _ = await openscad.preview_sheet(f'import("{stl.as_posix()}", convexity=10);')
        img = base64.b64encode(png).decode()
        events.append({"type": "preview", "image": img})
    except Exception:
        pass
    return report(p, stats), {"ok": True, "stats": stats, "events": events}, (img if want_image else None)


def version_dir(design_id: str, version: int) -> Path:
    return config.DESIGNS_DIR / design_id / f"v{version}"


def store(design_id: str, version: int, root: Path, model_file: str, recipe_file: str | None) -> dict[str, Any]:
    """Copy a submitted model (and its recipe) to the version's folder. Returns what to
    record on the version: files, recipe and the source's attribution."""
    src = resolve(root, model_file)
    dest = version_dir(design_id, version)
    dest.mkdir(parents=True, exist_ok=True)
    model = dest / ("model" + src.suffix.lower())
    shutil.copyfile(src, model)
    view_mesh(model, dest / "view.stl")
    files = [{"role": "model", "name": model.name, "original": src.name, "bytes": model.stat().st_size, "sha256": _sha256(model)},
             {"role": "view", "name": "view.stl", "bytes": (dest / "view.stl").stat().st_size}]
    recipe = None
    if recipe_file:
        r = resolve(root, recipe_file)
        shutil.copyfile(r, dest / ("recipe" + (r.suffix or ".txt")))
        files.append({"role": "recipe", "name": "recipe" + (r.suffix or ".txt"), "original": str(Path(recipe_file)), "bytes": r.stat().st_size})
        # what the recipe was run against: every attachment, by hash, so a re-run can
        # tell whether its sources are the same
        sources = [{"name": str(a.relative_to(root)), "sha256": _sha256(a)} for a in sorted((root / "attachments").glob("*")) if a.is_file()] \
            if (root / "attachments").is_dir() else []
        recipe = {"script": str(Path(recipe_file)), "sources": sources}
    attribution = project3mf.attribution(model) if model.suffix == ".3mf" else {}
    # the source's attribution, if the agent dropped it: take it from the attachment it remixed
    if not attribution.get("Designer") and (root / "attachments").is_dir():
        for a in sorted((root / "attachments").glob("*.3mf")):
            attribution = {**project3mf.attribution(a), **{k: v for k, v in attribution.items() if v}}
            if attribution.get("Designer"):
                break
    return {"files": files, "recipe": recipe, "attribution": attribution}


def license_note(attribution: dict[str, str]) -> str:
    """What the user should know about reusing a remix."""
    if not attribution.get("Designer") and not attribution.get("License"):
        return ""
    who = attribution.get("Designer") or "its designer"
    lic = attribution.get("License") or "its license"
    note = f"This is a remix of a model by {who}, licensed {lic}. Keep the attribution when you share it."
    if project3mf.non_commercial(attribution):
        note += " The license doesn't allow commercial use, so don't sell prints or the file."
    return note


def load_json(text: str | None) -> Any:
    try:
        return json.loads(text) if text else None
    except ValueError:
        return None
