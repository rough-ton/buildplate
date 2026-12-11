"""Issue #48, part 3: the agent saves a model file it edited (a 3MF project with plates
and settings) instead of OpenSCAD, with the script that made it."""

import asyncio
import importlib
import json
import os
import runpy
import sys
import zipfile
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent / "fixtures"))
import bambu3mf  # noqa: E402

REMIX = '''
import sys
sys.path.insert(0, %r)
from cadkit import project3mf
LONGER = 13  # mm
proj = project3mf.load("attachments/case.3mf")
bottom = proj.part("Bottom")
m = bottom.mesh()
m.vertices[:, 0] *= (60 + LONGER) / 60
report = proj.save("out/case.3mf", replace={bottom.object_id: m}, metadata={"Title": "Case for Heltec V4"}, bed=(256, 256))
print("saved", report["replaced"])
''' % str(Path(__file__).parent.parent / "app")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("BUILDPLATE_DATA", str(tmp_path / "data"))
    from app import config

    importlib.reload(config)
    config.ensure_dirs()
    from app import settings

    importlib.reload(settings)
    from app import agent_tools, auth_methods, connections, db, meshfiles, openscad, providers, reference, runs, sandbox, workspace

    for m in (auth_methods, connections, providers, db, runs, workspace, reference, meshfiles, agent_tools):
        importlib.reload(m)
    db.init()
    from app import agent

    importlib.reload(agent)

    async def validate(code, params=None):
        return None, {"size_mm": [1, 1, 1], "min_mm": [0, 0, 0], "max_mm": [1, 1, 1], "triangles": 12, "watertight": True, "bodies": 1, "issues": []}

    async def preview(code, params=None, views=None):
        raise openscad.RenderError("no OpenSCAD in tests", "")

    monkeypatch.setattr(openscad, "validate", validate)
    monkeypatch.setattr(openscad, "preview_sheet", preview)
    # a shell that runs Python in-process, standing in for the sandbox (tested on Linux in test_sandbox.py)
    monkeypatch.setattr(sandbox, "status", lambda: {"available": True, "abi": 6, "reason": "", "signals_scoped": True})

    async def fake_bash(ctx, command, timeout=None):
        script = command.split()[-1]
        cwd = os.getcwd()
        os.chdir(ctx.root)
        out = StringIO()
        try:
            with redirect_stdout(out):
                runpy.run_path(script, run_name="__main__")
            return "Exit code 0.\n" + out.getvalue()
        finally:
            os.chdir(cwd)

    monkeypatch.setattr(agent_tools, "bash", fake_bash)
    c = connections.create("ollama.local", "Test", {"base_url": "http://box:11434"})
    settings.store.update({"agent": {"connection": c["id"], "model": "qwen3", "hardware_mode": "none", "web_access": "off"}})
    return SimpleNamespace(agent=agent, db=db, reference=reference, meshfiles=meshfiles, workspace=workspace, config=config, tmp=tmp_path)


def script(monkeypatch, steps):
    import litellm

    calls = iter(steps)
    seen = []

    async def acompletion(**kw):
        seen.append(kw)
        tcs = [SimpleNamespace(id=f"c{len(seen)}_{n}", function=SimpleNamespace(name=name, arguments=json.dumps(a)))
               for n, (name, a) in enumerate(next(calls))]
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="", tool_calls=tcs))],
                               usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5))

    monkeypatch.setattr(litellm, "acompletion", acompletion)
    return seen


def test_agent_saves_an_edited_3mf_project(env, monkeypatch):
    src = bambu3mf.write(env.tmp / "case.3mf")
    ref = asyncio.run(env.reference.save("case.3mf", src.read_bytes()))
    seen = script(monkeypatch, [
        [("write_file", {"path": "remix.py", "content": REMIX})],
        [("bash", {"command": "python3 remix.py"})],
        [("check_design", {"model_file": "out/case.3mf"})],
        [("submit_design", {"model_file": "out/case.3mf", "recipe_file": "remix.py", "title": "Heltec V4 case",
                            "summary": "Lengthened the bottom by 13 mm.", "hardware_changes": ["Use M2x16 screws instead of M2x6"]})],
    ])

    async def go():
        return [ev async for ev in env.agent.run("adapt this case for a Heltec V4", reference=ref["id"])]

    events = asyncio.run(go())
    done = events[-1]
    assert done["type"] == "done", done
    # remix mode: an attached 3MF and a request to adapt it, with a shell to edit it in
    assert any(e["type"] == "notice" and "edit it rather than start over" in e["message"] for e in events)
    request = seen[0]["messages"][1]["content"]  # the request (the list grows as the run goes on)
    assert "Edit that model rather than redesigning it" in request and "attachments/case.3mf" in request
    assert "not the code to edit" not in request
    assert "import cadkit" in seen[0]["messages"][0]["content"] and "README.md" in seen[0]["messages"][0]["content"]
    assert done["kind"] == "mesh" and done["code"] == "" and done["title"] == "Heltec V4 case"
    assert "Hardware changes:\n- Use M2x16 screws instead of M2x6" in done["summary"]
    assert "Test Designer" in done["license_note"] and "commercial" in done["license_note"]
    assert {f["role"] for f in done["files"]} == {"model", "view", "recipe"}
    assert "saved [{'part': 1" in next(m for m in seen[2]["messages"] if m["role"] == "tool" and "Exit code" in m["content"])["content"]
    check = next(e for e in events if e["type"] == "check")
    assert check["ok"] and check["stats"]["parts"] == 2 and check["stats"]["plates"] == 2 and check["stats"]["issues"] == []

    # the version keeps its own copy, with the recipe and what it was run against
    design_id, version = done["design_id"], done["version"]
    v = env.db.get_version(design_id, version)
    assert v["kind"] == "mesh" and v["scad"] == ""
    recipe = json.loads(v["recipe"])
    assert recipe["script"] == "remix.py" and recipe["sources"][0]["name"] == "attachments/case.3mf"
    stored = env.meshfiles.version_dir(design_id, version)
    assert (stored / "model.3mf").exists() and (stored / "view.stl").exists() and "LONGER = 13" in (stored / "recipe.py").read_text()
    # changing the workspace afterwards doesn't change the saved version
    ws = env.workspace.path(env.db.design_workspace(design_id))
    (ws / "out" / "case.3mf").write_bytes(b"changed")
    assert zipfile.is_zipfile(stored / "model.3mf")

    # the API and downloads
    from fastapi.testclient import TestClient

    from app import main

    importlib.reload(main)
    client = TestClient(main.app)
    d = client.get(f"/api/designs/{design_id}").json()
    assert d["kind"] == "mesh" and d["view_url"].endswith("/view.stl") and "LONGER = 13" in d["recipe_text"]
    assert d["attribution"]["License"] == "CC BY-NC-SA" and d["versions"][-1]["kind"] == "mesh"
    assert client.get(d["view_url"]).status_code == 200
    three = client.get(f"/api/designs/{design_id}/download?format=3mf")
    assert three.status_code == 200
    with zipfile.ZipFile(__import__("io").BytesIO(three.content)) as z:
        model = z.read("3D/3dmodel.model").decode()
        assert "Case for Heltec V4" in model and "Test Designer" in model  # new title, attribution kept
        assert z.read("Metadata/project_settings.config") == zipfile.ZipFile(src).read("Metadata/project_settings.config")
    assert client.get(f"/api/designs/{design_id}/download?format=stl").status_code == 200
    assert "LONGER = 13" in client.get(f"/api/designs/{design_id}/download?format=recipe").text
    assert client.get(f"/api/designs/{design_id}/versions/{version}/files/..%2F..%2Fsettings.json").status_code == 404
    env.db.delete_design(design_id)
    assert not stored.exists()  # its files go with it


def test_model_files_are_checked(env, monkeypatch):
    seen = script(monkeypatch, [
        [("check_design", {"model_file": "../../settings.json"}), ("check_design", {"model_file": "missing.3mf"}),
         ("submit_design", {"title": "x", "summary": "y"})],
        [("submit_design", {"code": "cube(1);", "title": "Cube", "summary": "A cube."})],
    ])

    async def go():
        return [ev async for ev in env.agent.run("a cube")]

    events = asyncio.run(go())
    results = [m["content"] for m in seen[1]["messages"] if m["role"] == "tool"]
    assert "outside the working folder" in results[0] and "doesn't exist" in results[1]
    assert "pass the OpenSCAD code, or model_file" in results[2]
    assert events[-1]["type"] == "done" and events[-1]["kind"] == "scad"


def test_remix_mode_needs_intent_and_a_shell():
    from app import reference

    mesh = {"kind": "mesh", "name": "case.3mf", "summary": "A case."}
    assert reference.remix_mode("adapt this case for a Heltec V4", mesh, True) == "edit"
    assert reference.remix_mode("make it fit a 3000mAh battery", mesh, True) == "edit"
    assert reference.remix_mode("adapt this case", mesh, False) == "rebuild"
    assert reference.remix_mode("a hook like this one", mesh, True) is None  # inspiration only: match it
    assert reference.remix_mode("adapt this", {"kind": "image", "name": "p.png", "summary": ""}, True) is None
    text = reference.prompt_text({**mesh, "remix": "rebuild"}, False)
    assert "no shell" in text and "rebuilt it" in text
