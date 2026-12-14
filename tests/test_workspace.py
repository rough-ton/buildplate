"""Issue #48, part 1: each design keeps a workspace and its agent session between
requests; the agent can ask the user questions, show progress, and take messages while
it works. These tests drive Buildplate's own LiteLLM loop with a scripted model."""

import asyncio
import copy
import importlib
import json
import os
import time
from types import SimpleNamespace

import pytest

STATS = {"size_mm": [20.0, 10.0, 5.0], "min_mm": [0, 0, 0], "max_mm": [20, 10, 5], "triangles": 12,
         "watertight": True, "bodies": 1, "issues": [], "printer": "Test"}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("BUILDPLATE_DATA", str(tmp_path))
    from app import config

    importlib.reload(config)
    from app import settings

    importlib.reload(settings)
    from app import auth_methods, connections, db, openscad, parts, providers, runs, workspace

    for m in (auth_methods, connections, providers, db, parts, runs, workspace):
        importlib.reload(m)
    db.init()
    from app import agent

    importlib.reload(agent)

    async def validate(code, params=None):
        return None, STATS

    async def preview(code, params=None, views=None):
        raise openscad.RenderError("no preview", "")

    monkeypatch.setattr(openscad, "validate", validate)
    monkeypatch.setattr(openscad, "preview_sheet", preview)
    settings.store.update({"agent": {"vision": "off", "hardware_mode": "none", "max_iterations": 8}})
    c = connections.create("ollama.local", "Test", {"base_url": "http://box:11434"})
    settings.store.update({"agent": {"connection": c["id"], "model": "qwen3"}})
    return SimpleNamespace(agent=agent, db=db, runs=runs, workspace=workspace, cid=c["id"], tmp=tmp_path)


def script(monkeypatch, steps):
    """A model that makes the given tool calls, one list per step. Each call's messages
    and tool names are snapshotted."""
    import litellm

    calls = iter(enumerate(steps))
    seen = []

    async def acompletion(**kw):
        await asyncio.sleep(0.01)  # a real model call waits on the network, so Studio's events get through meanwhile
        seen.append({"messages": copy.deepcopy(kw["messages"]), "tools": [t["function"]["name"] for t in kw.get("tools") or []]})
        step, todo = next(calls)
        tcs = [SimpleNamespace(id=f"call_{step}_{n}", function=SimpleNamespace(name=name, arguments=json.dumps(args)))
               for n, (name, args) in enumerate(todo)]
        msg = SimpleNamespace(content="", tool_calls=tcs)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=SimpleNamespace(prompt_tokens=100, completion_tokens=20))

    monkeypatch.setattr(litellm, "acompletion", acompletion)
    return seen


def submit(code="cube([20,10,5]);", summary="A block."):
    return [("submit_design", {"code": code, "title": "Block", "summary": summary})]


def run(env, prompt, on_event=None, **kw):
    events = []

    async def go():
        async for ev in env.agent.run(prompt, **kw):
            events.append(ev)
            if on_event:
                on_event(ev)

    asyncio.run(go())
    return events


def test_follow_up_continues_the_saved_conversation(env, monkeypatch):
    seen = script(monkeypatch, [
        [("check_design", {"code": "cube(10);"})],
        submit(),
        submit("cube([20,10,9]);", "Taller."),
        submit("cube([30,10,9]);", "Wider."),
    ])
    first = run(env, "a block")[-1]
    assert first["type"] == "done"
    design_id = first["design_id"]
    ws = env.db.design_workspace(design_id)
    assert (env.workspace.path(ws) / "design.scad").read_text() == "cube([20,10,5]);"

    follow = run(env, "make it taller", design_id=design_id)[-1]
    assert follow["type"] == "done" and follow["resumed"]
    msgs = seen[2]["messages"]
    # the whole earlier run is there: the first check and the submit, each answered
    calls = [tc["function"]["name"] for m in msgs for tc in m.get("tool_calls") or []]
    assert calls == ["check_design", "submit_design"]
    answered = {m["tool_call_id"]: m["content"] for m in msgs if m["role"] == "tool"}
    assert answered["call_1_0"] == "Saved."
    # superseded code is compacted; the code it submitted is intact, so it isn't sent again
    assert env.agent.OMITTED_CODE in json.dumps(msgs) and "cube([20,10,5]);" in json.dumps(msgs)
    assert msgs[-1] == {"role": "user", "content": msgs[-1]["content"]}
    assert msgs[-1]["content"].startswith("Requested change: make it taller") and "Current code" not in msgs[-1]["content"]

    # code changed in Studio since then goes along with the next request
    run(env, "make it wider", design_id=design_id, current_code="cube([25,10,9]);")
    assert "cube([25,10,9]);" in seen[3]["messages"][-1]["content"]


def test_another_connection_starts_from_the_chat_history(env, monkeypatch):
    seen = script(monkeypatch, [submit(), submit()])
    first = run(env, "a block")[-1]
    from app import connections

    other = connections.create("ollama.local", "Other", {"base_url": "http://box2:11434"})["id"]
    done = run(env, "make it taller", design_id=first["design_id"], connection=other, model="qwen3")[-1]
    assert done["type"] == "done" and not done["resumed"]
    assert seen[1]["messages"][-1]["content"].startswith("Current design code:")


def test_ask_user_waits_for_the_answer(env, monkeypatch):
    question = {"questions": [
        {"question": "Edit the attached case or rebuild it?", "header": "Approach",
         "options": [{"label": "Edit the meshes"}, {"label": "Rebuild in OpenSCAD"}]},
        {"question": "Which fasteners?", "multi_select": True,
         "options": [{"label": "M3 inserts"}, {"label": "M3 nuts"}, {"label": "Snap fits"}]},
    ]}
    seen = script(monkeypatch, [[("ask_user", question)], submit()])

    def answer(ev):
        if ev["type"] == "question":
            env.runs.answer(ev["run_id"], ev["question_id"], ["Edit the meshes", ["M3 inserts", "Snap fits"]])

    events = run(env, "adapt this case", on_event=answer)
    assert "ask_user" in seen[0]["tools"] and "update_progress" in seen[0]["tools"]
    q = next(e for e in events if e["type"] == "question")
    assert [x["multi_select"] for x in q["questions"]] == [False, True]
    result = next(m for m in seen[1]["messages"] if m["role"] == "tool")["content"]
    assert "A: Edit the meshes" in result and "A: M3 inserts, Snap fits" in result
    assert events[-1]["type"] == "done"


def test_ask_user_times_out(env, monkeypatch):
    seen = script(monkeypatch, [[("ask_user", {"questions": [{"question": "Which?", "options": [{"label": "A"}, {"label": "B"}]}]})], submit()])
    monkeypatch.setattr(env.runs, "QUESTION_TIMEOUT", 0.05)
    events = run(env, "a block")
    assert any(e["type"] == "question_closed" and e["reason"] == "timeout" for e in events)
    assert "did not answer" in next(m for m in seen[1]["messages"] if m["role"] == "tool")["content"]
    assert events[-1]["type"] == "done"


def test_bad_questions_are_explained_to_the_model(env, monkeypatch):
    seen = script(monkeypatch, [[("ask_user", {"questions": [{"question": "Which?", "options": [{"label": "only one"}]}]})], submit()])
    events = run(env, "a block")
    assert not any(e["type"] == "question" for e in events)
    assert "at least two options" in next(m for m in seen[1]["messages"] if m["role"] == "tool")["content"]


def test_mcp_runs_get_no_ask_user(env, monkeypatch):
    seen = script(monkeypatch, [submit()])
    events = run(env, "a block", source="mcp")
    assert "ask_user" not in seen[0]["tools"] and "can't be asked" in seen[0]["messages"][0]["content"]
    assert events[0]["interactive"] is False
    with pytest.raises(env.runs.RunError):
        env.runs.send(events[0]["run_id"], "hello")  # finished


def test_messages_reach_the_model_before_its_next_step(env, monkeypatch):
    seen = script(monkeypatch, [
        [("update_progress", {"steps": [{"title": "Draft", "status": "in_progress"}, {"title": "Check", "status": "pending"}]})],
        [("check_design", {"code": "cube(10);"})],
        submit(),
    ])

    def interject(ev):
        if ev["type"] == "progress":
            env.runs.send(ev_run["id"], "make the walls 3 mm")

    ev_run = {}

    def on(ev):
        if ev["type"] == "run":
            ev_run["id"] = ev["run_id"]
        interject(ev)

    events = run(env, "a box", on_event=on)
    progress = next(e for e in events if e["type"] == "progress")
    assert progress["steps"] == [{"title": "Draft", "status": "in_progress"}, {"title": "Check", "status": "pending"}]
    # it reaches the model on a later step: before the next model call, or with a tool result
    later = [json.dumps(s["messages"]) for s in seen[1:]]
    assert any("make the walls 3 mm" in m and "sent a message while you were working" in m for m in later)
    assert any(e["type"] == "message_delivered" for e in events)
    msgs = [m["content"] for m in env.db.get_design(events[-1]["design_id"])["messages"]]
    assert msgs == ["a box", "make the walls 3 mm", "A block."]


def test_a_message_the_agent_never_saw_goes_back_to_studio(env, monkeypatch):
    script(monkeypatch, [submit()])
    ids = {}

    def on(ev):
        if ev["type"] == "run":
            ids["run"] = ev["run_id"]
        if ev["type"] == "code":  # the submit is already under way
            env.runs.get(ids["run"]).inbox.append("now add a lanyard slot")

    events = run(env, "a box", on_event=on)
    # the LiteLLM loop saved on that submit; the message comes back for the next request
    assert events[-2] == {"type": "undelivered", "messages": ["now add a lanyard slot"]}
    assert events[-1]["type"] == "done"


def test_orphan_workspaces_are_cleaned_up(env, monkeypatch):
    script(monkeypatch, [submit()])
    done = run(env, "a block")[-1]
    kept = env.db.design_workspace(done["design_id"])
    orphan = env.workspace.for_run(None)
    fresh = env.workspace.for_run(None)
    old = time.time() - env.workspace.ORPHAN_AGE - 10
    os.utime(env.workspace.path(orphan), (old, old))
    os.utime(env.workspace.path(kept), (old, old))
    assert env.workspace.cleanup() == 1
    assert not env.workspace.path(orphan).exists()
    assert env.workspace.path(kept).exists() and env.workspace.path(fresh).exists()
    with pytest.raises(ValueError):
        env.workspace.path("../../etc")


def test_run_endpoints(env, monkeypatch):
    from fastapi.testclient import TestClient

    from app import main

    # no `with`: the app's startup would start the MCP session managers, which can only start once per process
    client = TestClient(main.app)
    r = client.post("/api/runs/nope/message", json={"text": "hi"})
    assert r.status_code == 409 and "already finished" in r.json()["detail"]
    r = client.post("/api/runs/nope/answer", json={"question_id": "q_x", "answers": ["A"]})
    assert r.status_code == 409
    assert client.post("/api/runs/nope/message", json={"text": ""}).status_code == 422
    # one limit for the box, whether it starts a run or lands in one
    assert client.post("/api/runs/nope/message", json={"text": "x" * 100_000}).status_code == 409
    assert client.post("/api/runs/nope/message", json={"text": "x" * 100_001}).status_code == 422
    r = client.post("/api/generate", json={"prompt": "x" * 100_001})
    assert r.status_code == 422 and r.json()["detail"][0]["loc"][-1] == "prompt"


def test_closing_the_stream_cancels_the_run(env, monkeypatch):
    script(monkeypatch, [[("ask_user", {"questions": [{"question": "Which?", "options": [{"label": "A"}, {"label": "B"}]}]})]])

    async def go():
        gen = env.agent.run("a block")
        async for ev in gen:
            if ev["type"] == "question":
                await gen.aclose()  # Studio closed the page while the question waited
                return ev["run_id"]

    run_id = asyncio.run(go())
    assert env.db.get_run(run_id)["status"] == "cancelled" and env.runs.get(run_id) is None
