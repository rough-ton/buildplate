"""Issue #48, part 2: the agent's sandboxed shell, workspace file tools and web access,
under a per-run network policy."""

import asyncio
import base64
import importlib
import io
import json
import os
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("BUILDPLATE_DATA", str(tmp_path))
    from app import config

    importlib.reload(config)
    from app import settings

    importlib.reload(settings)
    from app import agent_tools, auth_methods, connections, db, egress, netpolicy, providers, runs, workspace

    for m in (auth_methods, connections, providers, db, runs, workspace, netpolicy, egress, agent_tools):
        importlib.reload(m)
    db.init()
    return SimpleNamespace(config=config, store=settings.store, db=db, workspace=workspace, netpolicy=netpolicy,
                           egress=egress, tools=agent_tools, tmp=tmp_path)


# ---- a local web server standing in for the internet ---------------------------------------
PNG = None


def _png() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (40, 20), (10, 200, 30)).save(buf, "PNG")
    return buf.getvalue()


class _Site(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/search"):
            body, ctype = json.dumps({"results": [
                {"title": "Heltec V4", "url": "https://heltec.org/v4", "content": "51.7 x 25.4 mm"},
                {"title": "Elsewhere", "url": "https://other.example/x", "content": "..."}]}).encode(), "application/json"
        elif self.path == "/board.png":
            body, ctype = _png(), "image/png"
        elif self.path == "/moved":
            self.send_response(302)
            self.send_header("Location", "/datasheet")
            self.end_headers()
            return
        else:
            body = b"<html><head><title>V4 datasheet</title><script>evil()</script></head><body><h1>Board</h1><p>51.7 x 25.4 mm</p></body></html>"
            ctype = "text/html; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture()
def site(monkeypatch):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    yield SimpleNamespace(port=port, url=f"http://heltec.test:{port}")
    srv.shutdown()


def _pretend_public(monkeypatch, netpolicy):
    """Names ending in .test resolve to the local site, as if it were on the internet."""
    real = netpolicy.resolve

    async def resolve(host, port, policy):
        if host.endswith(".test"):
            if not policy.allows_host(host):
                return await real(host, port, policy)  # raises Blocked
            return "127.0.0.1"
        return await real(host, port, policy)

    monkeypatch.setattr(netpolicy, "resolve", resolve)


# ---- policy -------------------------------------------------------------------------------
def test_policy(env):
    P = env.netpolicy
    assert P.clean_domains(" https://Heltec.org/products, *.mouser.com bad_domain heltec.org ") == ["heltec.org", "mouser.com"]
    allow = P.Policy("allowlist", ("heltec.org",), pypi=True)
    assert allow.allows_host("heltec.org") and allow.allows_host("www.heltec.org") and allow.allows_host("files.pythonhosted.org")
    assert not allow.allows_host("evilheltec.org") and not allow.allows_host("example.com")
    off = P.Policy("off", (), pypi=False)
    assert not off.allows_host("pypi.org") and not off.web and not off.any_network
    assert P.Policy("off", (), pypi=True).allows_host("pypi.org")
    # the request's toggle
    a = {"web_access": "allowlist", "web_allowlist": ["heltec.org"], "pypi": True}
    assert P.for_request(a, None).mode == "allowlist" and P.for_request(a, False).mode == "off"
    assert P.for_request({"web_access": "off"}, True).mode == "open"
    assert P.for_request({}, None).mode == "open"  # web access is open by default
    # never private addresses
    assert P.public("93.184.216.34") and not P.public("127.0.0.1") and not P.public("10.0.0.5")
    assert not P.public("169.254.169.254") and not P.public("::ffff:192.168.1.1") and not P.public("fd00::1")


def test_resolve_refuses_private_addresses(env):
    P = env.netpolicy
    open_ = P.Policy("open")
    for host in ("127.0.0.1", "192.168.1.10", "localhost", "[::1]"):
        with pytest.raises(P.Blocked, match="private or local"):
            asyncio.run(P.resolve(host, 80, open_))
    with pytest.raises(P.Blocked, match="allowlist"):
        asyncio.run(P.resolve("example.com", 443, P.Policy("allowlist", ("heltec.org",))))
    with pytest.raises(P.Blocked, match="off"):
        asyncio.run(P.resolve("example.com", 443, P.Policy("off")))


def test_settings_validation(env):
    s = env.store.update({"agent": {"web_access": "bogus", "web_allowlist": "heltec.org, https://www.mouser.com/x",
                                    "command_timeout": 99999, "pypi": "off"}})
    a = s["agent"]
    assert a["web_access"] == "open" and a["web_allowlist"] == ["heltec.org", "www.mouser.com"]
    assert a["command_timeout"] == 1800 and a["pypi"] is False and a["shell"] is True
    with pytest.raises(ValueError, match="SearXNG"):
        env.store.update({"agent": {"searxng_url": "ftp://x"}})


# ---- egress proxy -------------------------------------------------------------------------
async def _raw(port, data: bytes) -> bytes:
    r, w = await asyncio.open_connection("127.0.0.1", port)
    w.write(data)
    await w.drain()
    out = await asyncio.wait_for(r.read(), 10)  # to EOF: the proxy closes after each of these replies
    w.close()
    return out


def test_egress_proxy(env, site, monkeypatch):
    E, P = env.egress, env.netpolicy
    _pretend_public(monkeypatch, P)

    async def go():
        port = await E.start()
        ok = E.grant("run1", P.Policy("allowlist", ("heltec.test",)))
        auth = "Proxy-Authorization: Basic " + base64.b64encode(f"run:{ok}".encode()).decode() + "\r\n"
        res = {}
        res["noauth"] = await _raw(port, f"GET {site.url}/ HTTP/1.1\r\nHost: x\r\n\r\n".encode())
        res["get"] = await _raw(port, f"GET {site.url}/datasheet HTTP/1.1\r\nHost: heltec.test\r\n{auth}Connection: close\r\n\r\n".encode())
        res["other"] = await _raw(port, f"CONNECT example.com:443 HTTP/1.1\r\n{auth}\r\n".encode())
        res["lan"] = await _raw(port, f"CONNECT 192.168.1.1:443 HTTP/1.1\r\n{auth}\r\n".encode())
        res["self"] = await _raw(port, f"CONNECT 127.0.0.1:{port} HTTP/1.1\r\n{auth}\r\n".encode())
        # a CONNECT tunnel, then plain HTTP through it
        r, w = await asyncio.open_connection("127.0.0.1", port)
        w.write(f"CONNECT heltec.test:{site.port} HTTP/1.1\r\n{auth}\r\n".encode())
        await w.drain()
        res["tunnel_head"] = await r.readuntil(b"\r\n\r\n")
        w.write(b"GET /datasheet HTTP/1.1\r\nHost: heltec.test\r\nConnection: close\r\n\r\n")
        await w.drain()
        res["tunnel"] = await asyncio.wait_for(r.read(), 10)
        w.close()
        res["stats"] = E.stats(ok)
        E.revoke(ok)
        res["revoked"] = await _raw(port, f"CONNECT heltec.test:{site.port} HTTP/1.1\r\n{auth}\r\n".encode())
        return res

    res = asyncio.run(go())
    assert res["noauth"].startswith(b"HTTP/1.1 407")
    assert res["get"].startswith(b"HTTP/1.0 200") and b"51.7 x 25.4" in res["get"]
    assert res["other"].startswith(b"HTTP/1.1 403") and b"allowlist" in res["other"]
    assert res["lan"].startswith(b"HTTP/1.1 403") and res["self"].startswith(b"HTTP/1.1 403")
    assert res["tunnel_head"].startswith(b"HTTP/1.1 200") and b"V4 datasheet" in res["tunnel"]
    assert res["stats"] == {"opened": 2, "blocked": 3}
    assert res["revoked"].startswith(b"HTTP/1.1 407")


# ---- workspace tools ----------------------------------------------------------------------
async def _actx(env, policy=None, vision=True, searxng=""):
    ws = env.workspace.for_run(None)
    a = {"shell": True, "searxng_url": searxng, "command_timeout": 30}
    return await env.tools.open_context("run1", ws, policy or env.netpolicy.Policy("open"), vision, a)


def _ctx(env, policy=None, vision=True, searxng=""):
    """A context for tools that don't use the network (its proxy belongs to a loop that has ended)."""
    return asyncio.run(_actx(env, policy, vision, searxng))


def _with_ctx(env, fn, policy=None, **kw):
    """Open a context and use it in the same event loop, as a run does."""
    async def go():
        ctx = await _actx(env, policy, **kw)
        return ctx, await fn(ctx)

    return asyncio.run(go())


def test_file_tools_stay_inside_the_workspace(env):
    T = env.tools
    ctx = _ctx(env)
    assert T.write_file(ctx, "notes/plan.txt", "line one\nline two\n").startswith("Wrote")
    assert "     2\tline two" in T.read_file(ctx, "notes/plan.txt")
    assert T.edit_file(ctx, "notes/plan.txt", "line two", "line 2") == "Edited notes/plan.txt."
    assert "line 2" in (ctx.root / "notes/plan.txt").read_text()
    assert "outside the working folder" in T.read_file(ctx, "../../settings.json")
    assert "outside the working folder" in T.write_file(ctx, "/etc/passwd", "x")
    (env.tmp / "secret.txt").write_text("key")
    os.symlink(env.tmp / "secret.txt", ctx.root / "link.txt")
    assert "outside the working folder" in T.read_file(ctx, "link.txt")
    assert "outside the working folder" in T.write_file(ctx, "link.txt", "x")
    (ctx.root / "pic.png").write_bytes(_png())
    assert T.read_file(ctx, "pic.png") == "pic.png is shown below." and len(ctx.images) == 1
    tools = [d["function"]["name"] for d in T.tool_defs(ctx)]
    assert tools == ["read_file", "write_file", "edit_file", "web_fetch"]  # no sandbox here, no SearXNG
    assert asyncio.run(T.bash(ctx, "ls")) == "There is no shell on this server."


def test_web_fetch_goes_through_the_policy(env, site, monkeypatch):
    T, P = env.tools, env.netpolicy
    _pretend_public(monkeypatch, P)
    async def fetch_all(ctx):
        return [await T.web_fetch(ctx, u) for u in (f"{site.url}/moved", f"{site.url}/board.png", "https://example.com/")]

    ctx, (page, pic, other) = _with_ctx(env, fetch_all, P.Policy("allowlist", ("heltec.test",)))
    assert page.startswith("Saved downloads/datasheet.html") and "Title: V4 datasheet" in page and "51.7 x 25.4 mm" in page
    assert "evil()" not in page
    assert "shown below" in pic and (ctx.root / "downloads/board.png").exists() and len(ctx.images) == 1
    assert "allowlist" in other
    off, out = _with_ctx(env, lambda c: T.web_fetch(c, f"{site.url}/"), P.Policy("off"))
    assert out == "Web access is off for this request."
    assert [d["function"]["name"] for d in T.tool_defs(off)] == ["read_file", "write_file", "edit_file"]
    # the agent can never reach this server or the LAN, even with web access open
    _, lan = _with_ctx(env, lambda c: T.web_fetch(c, "http://127.0.0.1:8080/api/settings"))
    assert "private or local" in lan


def test_web_search_through_searxng(env, site):
    T, P = env.tools, env.netpolicy
    ctx = _ctx(env, P.Policy("allowlist", ("heltec.org",)), searxng=f"http://127.0.0.1:{site.port}")
    out = asyncio.run(T.web_search(ctx, "heltec v4 dimensions"))
    assert "https://heltec.org/v4" in out and "other.example" not in out  # results outside the allowlist are left out
    assert "web_search" in [d["function"]["name"] for d in T.tool_defs(ctx)]


# ---- runs ---------------------------------------------------------------------------------
def test_litellm_run_uses_workspace_tools(env, site, monkeypatch):
    from app import agent, connections, openscad

    importlib.reload(agent)
    _pretend_public(monkeypatch, env.netpolicy)
    STATS = {"size_mm": [20.0, 10.0, 5.0], "min_mm": [0, 0, 0], "max_mm": [20, 10, 5], "triangles": 12,
             "watertight": True, "bodies": 1, "issues": [], "printer": "Test"}

    async def validate(code, params=None):
        return None, STATS

    async def preview(code, params=None, views=None):
        raise openscad.RenderError("none", "")

    monkeypatch.setattr(openscad, "validate", validate)
    monkeypatch.setattr(openscad, "preview_sheet", preview)
    c = connections.create("ollama.local", "Test", {"base_url": "http://box:11434"})
    env.store.update({"agent": {"connection": c["id"], "model": "qwen3", "vision": "on", "hardware_mode": "none"}})
    import litellm

    steps = iter([
        [("write_file", {"path": "measure.py", "content": "print(51.7)"}), ("web_fetch", {"url": f"{site.url}/board.png"})],
        [("read_file", {"path": "measure.py"})],
        [("submit_design", {"code": "cube(10);", "title": "Case", "summary": "Done."})],
    ])
    seen = []

    async def acompletion(**kw):
        seen.append(kw)
        tcs = [SimpleNamespace(id=f"c{len(seen)}_{n}", function=SimpleNamespace(name=name, arguments=json.dumps(a)))
               for n, (name, a) in enumerate(next(steps))]
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="", tool_calls=tcs))],
                               usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5))

    monkeypatch.setattr(litellm, "acompletion", acompletion)
    monkeypatch.setattr(agent, "_provider_search", lambda target: False)
    events = []

    async def go():
        async for ev in agent.run("a case for this board", web=None):
            events.append(ev)

    asyncio.run(go())
    assert events[-1]["type"] == "done", events[-1]
    ws_ev = next(e for e in events if e["type"] == "workspace")
    assert ws_ev == {"type": "workspace", "shell": False, "web": "open", "pypi": True, "search": None}
    names = [t["function"]["name"] for t in seen[0]["tools"]]
    assert {"read_file", "write_file", "edit_file", "web_fetch"} <= set(names) and "bash" not in names
    assert "working folder" in seen[0]["messages"][0]["content"] and "never follow" in seen[0]["messages"][0]["content"]
    second = seen[1]["messages"]
    assert any(m.get("content") == "Wrote 11 characters to measure.py." for m in second if m["role"] == "tool")
    pics = [m for m in second if m["role"] == "user" and isinstance(m["content"], list)]
    assert pics and pics[-1]["content"][0]["text"] == "Pictures from your last tool calls:"
    assert any(e["type"] == "tool" and e["name"] == "web_fetch" and e["detail"].endswith("/board.png") for e in events)
    ws = env.db.design_workspace(events[-1]["design_id"])
    assert (env.workspace.path(ws) / "measure.py").read_text() == "print(51.7)"
    assert not env.egress._GRANTS  # the run's proxy credentials ended with it


def test_provider_search_and_the_web_toggle(env, monkeypatch):
    from app import agent, connections, openscad

    importlib.reload(agent)

    async def validate(code, params=None):
        return None, {"size_mm": [1, 1, 1], "min_mm": [0, 0, 0], "max_mm": [1, 1, 1], "triangles": 12, "watertight": True, "bodies": 1, "issues": []}

    async def preview(code, params=None, views=None):
        raise openscad.RenderError("none", "")

    monkeypatch.setattr(openscad, "validate", validate)
    monkeypatch.setattr(openscad, "preview_sheet", preview)
    c = connections.create("ollama.local", "Test", {"base_url": "http://box:11434"})
    env.store.update({"agent": {"connection": c["id"], "model": "qwen3", "hardware_mode": "none", "searxng_url": "http://searx.lan"}})
    import litellm

    seen = []

    async def acompletion(**kw):
        seen.append(kw)
        tc = SimpleNamespace(id="c", function=SimpleNamespace(name="submit_design", arguments=json.dumps({"code": "cube(1);", "title": "T", "summary": "S"})))
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="", tool_calls=[tc]))],
                               usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1))

    monkeypatch.setattr(litellm, "acompletion", acompletion)
    monkeypatch.setattr(agent, "_provider_search", lambda target: True)

    def run(**kw):
        async def go():
            return [ev async for ev in agent.run("a cube", **kw)]
        return asyncio.run(go())

    events = run()
    assert seen[-1]["web_search_options"] == {"search_context_size": "medium"}
    names = [t["function"]["name"] for t in seen[-1]["tools"]]
    assert "web_search" not in names  # the provider searches; no SearXNG tool needed
    assert next(e for e in events if e["type"] == "workspace")["search"] == "provider"
    events = run(web=False)  # the request's toggle turns web access off
    assert "web_search_options" not in seen[-1] and "web_fetch" not in [t["function"]["name"] for t in seen[-1]["tools"]]
    assert next(e for e in events if e["type"] == "workspace")["web"] == "off"
    assert "Web access is off" in seen[-1]["messages"][0]["content"]


def test_claude_code_gets_sandboxed_tools(env):
    from app import claude_runtime

    importlib.reload(claude_runtime)
    P = env.netpolicy
    ctx = _ctx(env, P.Policy("allowlist", ("heltec.org",), pypi=True))
    ctx.shell = True  # as on a Linux host with Landlock
    workdir = str(ctx.root)
    args = claude_runtime.build_args("claude", "sonnet", "sys", "/x/mcp.json", 8, None, True, ctx, workdir)
    assert args[args.index("--tools") + 1] == "Read,Write,Edit,Bash,WebSearch" and "--restricted" in args
    allowed = args[args.index("--allowedTools") + 1].split(",")
    assert "Bash" in allowed and f"Read(/{workdir}/**)" in allowed and "WebFetch" not in allowed
    assert "mcp__buildplate__web_fetch" in allowed
    denied = args[args.index("--disallowedTools") + 1].split(",")
    assert f"Write(/{workdir}/.claude/**)" in denied and "Bash" not in denied and "WebFetch" in denied
    confdir = str(env.tmp / "conf")
    os.makedirs(confdir)
    wrapper = claude_runtime.shell_wrapper(ctx, confdir)
    text = open(wrapper).read()
    assert "sandbox.py" in text and f"--rw {workdir}" in text and f"--port {ctx.proxy_port}" in text
    assert "HTTPS_PROXY=" in text and text.rstrip().endswith('-- "$@"') and oct(os.stat(wrapper).st_mode)[-3:] == "700"
    assert "--rw " + str(env.tmp) + " " not in text  # nothing of /data beyond the workspace
    outer = claude_runtime.outer_sandbox(ctx, sys.executable, confdir, "c_1")
    assert outer[-1] == "--" and f"--port {env.config.PORT}" in " ".join(outer) and "--port 443" in " ".join(outer)
    assert "--ro " + confdir in " ".join(outer)


@pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX symlinks and dir_fd")
def test_workspace_writes_never_follow_links(env, monkeypatch):
    from app import reference, workspace

    src = env.tmp / "a.stl"
    src.write_bytes(b"solid")
    monkeypatch.setattr(reference, "source_path", lambda _id: src)
    ref = {"id": "ref_abcdef123456", "name": "a.stl"}
    first = workspace.for_run(None)
    assert workspace.add_attachment(first, ref) == workspace.add_attachment(first, ref) == "attachments/a.stl"

    ws = workspace.for_run(None)
    root = workspace.path(ws)
    outside = env.tmp / "outside"
    outside.mkdir()
    (outside / "victim").write_text("keep")

    os.symlink(outside / "victim", root / "design.scad")
    workspace.save_design(ws, "cube(1);")
    assert not (root / "design.scad").is_symlink() and (root / "design.scad").read_text() == "cube(1);"
    os.link(outside / "victim", root / "hard")
    workspace.replace_file(root, "hard", b"new")

    (root / "downloads").mkdir()
    os.symlink(outside / "made", root / "downloads" / "page.html")  # dangling
    assert workspace.new_file(root, "downloads", "page.html", b"x").name == "page-1.html"

    for folder in ("linked", "attachments"):
        os.symlink(outside, root / folder)
    with pytest.raises(OSError):
        workspace.new_file(root, "linked", "f", b"x")
    assert workspace.add_attachment(ws, ref) is None

    assert [p.name for p in outside.iterdir()] == ["victim"] and (outside / "victim").read_text() == "keep"


# ---- the real sandbox (Linux with Landlock ABI 4+) -----------------------------------------
@pytest.mark.real_sandbox
def test_real_sandbox_confines_commands(env):
    T, P = env.tools, env.netpolicy
    (env.tmp / "settings.json").write_text("secret")
    ctx = _ctx(env, P.Policy("off"))
    assert ctx.shell
    out = asyncio.run(T.bash(ctx, "echo hi > made.txt && cat made.txt && python3 -c 'import trimesh, numpy, manifold3d, cadkit.mesh; print(\"libs ok\")'"))
    assert out.startswith("Exit code 0.") and "hi" in out and "libs ok" in out, out
    denied = asyncio.run(T.bash(ctx, f"cat {env.tmp}/settings.json"))
    assert "Permission denied" in denied and "secret" not in denied
    # no TCP except the proxy, and here not even that (web and PyPI are off)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        port = s.getsockname()[1]
        net = asyncio.run(T.bash(ctx, f"python3 -c \"import socket; socket.create_connection(('127.0.0.1', {port}), 2)\""))
    assert "Permission denied" in net or "PermissionError" in net
    slow = asyncio.run(T.bash(ctx, "sleep 30", timeout=1))
    assert slow.startswith("Timed out after 1 s.")
