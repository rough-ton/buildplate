"""Each design's working folder and saved agent sessions (issue #48).

A design gets one folder under /data/workspaces for its whole life, instead of an empty
temporary folder per request. Attached files are copied in, and the current design is
kept there as design.scad, so a follow-up request has something to build on.

The folder's name is a workspace id, not the design id, because a first request starts
before its design exists, and Claude Code keys its saved sessions by working folder (so
the folder can never be renamed). The design is linked to its workspace when the first
version is saved; workspaces of first requests that never saved anything are removed
after a day.

Sessions: a follow-up on the same connection continues the agent's own session (Claude
Code --resume, Copilot resume_session, or the LiteLLM transcript kept in the workspace),
so it keeps every earlier decision and measurement rather than just the chat summary.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import time
from pathlib import Path
from typing import Any

from . import config, db

ORPHAN_AGE = 24 * 3600  # seconds before an unlinked workspace is removed
MAX_TRANSCRIPT_CHARS = 400_000  # larger LiteLLM transcripts are dropped (the chat history is used instead)
_ID = re.compile(r"^ws_[A-Za-z0-9_-]{16}$")
SCRATCH = ".tmp"  # the agent's temporary folder inside its workspace, emptied before each run


def root() -> Path:
    d = config.DATA_DIR / "workspaces"
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    return d


def path(ws: str) -> Path:
    if not _ID.match(ws or ""):
        raise ValueError("bad workspace id")
    return root() / ws


def state_path(ws: str) -> Path:
    """Buildplate's own files for a workspace (saved conversations), kept outside it so
    the agent, which can write anywhere in its workspace, can't change them."""
    if not _ID.match(ws or ""):
        raise ValueError("bad workspace id")
    d = config.DATA_DIR / "workspace-state" / ws
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d.parent, 0o700)
    return d


def for_run(design_id: str | None) -> str:
    """The workspace for a request: the design's own, or a new one for a new design."""
    ws = db.design_workspace(design_id) if design_id else None
    if ws is None or not _ID.match(ws):
        ws = "ws_" + secrets.token_urlsafe(12)[:16]
        if design_id and db.get_design(design_id):
            db.link_workspace(design_id, ws)
    p = path(ws)
    p.mkdir(parents=True, exist_ok=True)
    os.chmod(p, 0o700)
    return ws


def scratch(ws: str) -> Path:
    """An empty temporary folder for this run, inside the workspace."""
    d = path(ws) / SCRATCH
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir()
    return d


def size_mb(ws: str) -> float:
    total = 0
    for dirpath, _dirs, files in os.walk(path(ws)):
        for f in files:
            try:
                total += os.lstat(os.path.join(dirpath, f)).st_size
            except OSError:
                pass
    return total / 1024 / 1024


def link(design_id: str, ws: str) -> None:
    """Tie a new design to the workspace its first request ran in."""
    if not db.design_workspace(design_id):
        db.link_workspace(design_id, ws)


# The agent's shell can put symlinks anywhere in its workspace, and Buildplate itself
# writes there outside the sandbox. These helpers never follow one.
def _open_dir(root: Path, folder: str = "") -> int:
    """A descriptor for root, or for a folder directly inside it (made if missing).
    Raises OSError if that folder is a link or not a folder."""
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    if not folder:
        return fd
    try:
        try:
            os.mkdir(folder, dir_fd=fd)
        except FileExistsError:
            pass
        return os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
    finally:
        os.close(fd)


def _create(dir_fd: int, name: str, data: bytes) -> None:
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o666, dir_fd=dir_fd)
    with open(fd, "wb") as fh:
        fh.write(data)


def new_file(root: Path, folder: str, name: str, data: bytes) -> Path:
    """Write a new file in root/folder, numbering the name if it is taken."""
    dfd = _open_dir(root, folder)
    try:
        candidate, i = name, 1
        while True:
            try:
                _create(dfd, candidate, data)
                return root / folder / candidate
            except FileExistsError:
                candidate = f"{Path(name).stem}-{i}{Path(name).suffix}"
                i += 1
    finally:
        os.close(dfd)


def replace_file(root: Path, name: str, data: bytes) -> None:
    """Write root/name by renaming a new file over it, so a symlink or hard link
    planted there is replaced rather than written through."""
    dfd = _open_dir(root)
    tmp = f".{name}.{secrets.token_hex(8)}"
    try:
        _create(dfd, tmp, data)
        try:
            os.replace(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
        except OSError:
            os.unlink(tmp, dir_fd=dfd)
            raise
    finally:
        os.close(dfd)


def add_attachment(ws: str, ref: dict[str, Any]) -> str | None:
    """Copy a reference file's original into the workspace's attachments folder.
    Returns its path relative to the workspace."""
    from . import reference

    src = reference.source_path(ref.get("id"))
    if src is None:
        return None
    name = Path(ref.get("name") or src.name).name or src.name
    try:
        dfd = _open_dir(path(ws), "attachments")
    except OSError:
        return None  # attachments/ has been replaced by a link or a file
    try:
        for name in (name, f"{Path(name).stem}-{ref['id'][-6:]}{Path(name).suffix}"):
            try:
                found = os.stat(name, dir_fd=dfd, follow_symlinks=False)
            except FileNotFoundError:
                break
            if stat.S_ISREG(found.st_mode) and found.st_size == src.stat().st_size:
                return f"attachments/{name}"  # copied by an earlier request
    finally:
        os.close(dfd)
    return str(new_file(path(ws), "attachments", name, src.read_bytes()).relative_to(path(ws)))


def save_design(ws: str, code: str) -> None:
    replace_file(path(ws), "design.scad", code.encode())


def remove(ws: str | None) -> None:
    if ws and _ID.match(ws):
        shutil.rmtree(root() / ws, ignore_errors=True)
        shutil.rmtree(config.DATA_DIR / "workspace-state" / ws, ignore_errors=True)
        db.forget_sessions(workspace=ws)


def remove_for_design(design_id: str) -> None:
    """Called before a design is deleted."""
    remove(db.design_workspace(design_id))


def cleanup(now: float | None = None) -> int:
    """Remove workspaces no design links to that are older than ORPHAN_AGE."""
    now = now or time.time()
    linked = db.linked_workspaces()
    n = 0
    for p in root().iterdir():
        if p.is_dir() and _ID.match(p.name) and p.name not in linked:
            try:
                age = now - p.stat().st_mtime
            except OSError:
                continue
            if age > ORPHAN_AGE:
                remove(p.name)
                n += 1
    return n


def code_hash(code: str | None) -> str:
    return hashlib.sha256((code or "").strip().encode()).hexdigest()[:16]


# ---- sessions --------------------------------------------------------------------------
def session(ws: str, connection_id: str) -> dict[str, Any] | None:
    return db.get_session(ws, connection_id)


def save_session(ws: str, connection_id: str, runtime: str, session_id: str, code: str | None) -> None:
    db.save_session(ws, connection_id, runtime, session_id, code_hash(code))


def transcript_path(ws: str, connection_id: str) -> Path:
    return state_path(ws) / f"transcript-{connection_id}.json"


def load_transcript(ws: str, connection_id: str) -> list[dict[str, Any]] | None:
    try:
        data = json.loads(transcript_path(ws, connection_id).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, list) else None


def save_transcript(ws: str, connection_id: str, messages: list[dict[str, Any]], code: str | None) -> None:
    """Keep a LiteLLM run's conversation (without the system prompt) for the next
    request. Images are replaced by a note: they are large and already superseded."""
    kept = []
    for m in messages:
        m = dict(m)
        if isinstance(m.get("content"), list):
            parts = []
            for part in m["content"]:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    parts.append({"type": "text", "text": "(image omitted from the saved conversation)"})
                else:
                    parts.append(part)
            m["content"] = parts
        kept.append(m)
    text = json.dumps(kept)
    p = transcript_path(ws, connection_id)
    if len(text) > MAX_TRANSCRIPT_CHARS:
        p.unlink(missing_ok=True)
        db.forget_sessions(workspace=ws, connection_id=connection_id)
        return
    p.write_text(text)
    save_session(ws, connection_id, "litellm", p.name, code)
