"""Live design runs: what Studio can send to a run while it works (issue #48).

Every runtime (Buildplate's LiteLLM loop, Claude Code, Copilot) registers its run here,
so the same three things work the same way for each:

- ask_user: the agent asks up to four multiple-choice questions. The tool waits until
  Studio posts the answers (POST /api/runs/{id}/answer) or QUESTION_TIMEOUT passes.
- Messages from the user while the run works (POST /api/runs/{id}/message). They are
  handed to the agent with its next tool result, or before its next model call in the
  LiteLLM loop. Any still undelivered when the run ends go back to Studio, which sends
  them as the next request.
- update_progress: the agent's own checklist of steps, shown in Studio.

Only interactive runs (started from Studio) can ask questions or take messages. Runs
started over MCP generate_design have no one to answer, so they get neither.
"""

from __future__ import annotations

import asyncio
import secrets
from dataclasses import dataclass, field
from typing import Any, Callable

QUESTION_TIMEOUT = 10 * 60  # seconds to wait for the user's answer
MAX_QUESTIONS = 4
MAX_OPTIONS = 6
MAX_MESSAGE = 100_000  # characters in one request or mid-run message
PROGRESS_STATES = ("pending", "in_progress", "done")

ASK_USER_DESCRIPTION = (
    "Ask the user one to four multiple-choice questions and wait for their answers. Use it only when the request is "
    "ambiguous and a wrong guess would be expensive to redo (for example: edit the attached model or rebuild it, "
    "which battery or board, where a component goes, inserts or nuts). Give 2 to 4 concrete options per question; "
    "the user can also type their own answer. Otherwise state your assumptions and keep going."
)
ASK_USER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "questions": {
            "type": "array",
            "minItems": 1,
            "maxItems": MAX_QUESTIONS,
            "items": {
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "The complete question, ending with a question mark."},
                    "header": {"type": "string", "description": "A 1 to 3 word label for the question, e.g. 'Battery'."},
                    "options": {
                        "type": "array",
                        "minItems": 2,
                        "maxItems": 4,
                        "items": {
                            "type": "object",
                            "properties": {
                                "label": {"type": "string", "description": "The choice, 1 to 5 words."},
                                "description": {"type": "string", "description": "What choosing it means."},
                            },
                            "required": ["label"],
                        },
                    },
                    "multi_select": {"type": "boolean", "description": "True if more than one option may be picked."},
                },
                "required": ["question", "options"],
            },
        },
    },
    "required": ["questions"],
}

UPDATE_PROGRESS_DESCRIPTION = (
    "Show the user your plan for a multi-step request as a short checklist, and update it as you go. Send the "
    "whole list each time. Skip it for simple one-step parts."
)
UPDATE_PROGRESS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "steps": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "The step, a few words."},
                    "status": {"type": "string", "enum": list(PROGRESS_STATES)},
                },
                "required": ["title", "status"],
            },
        },
    },
    "required": ["steps"],
}


class RunError(ValueError):
    """A request about a run that cannot be honoured; the message is for the user."""


@dataclass
class LiveRun:
    run_id: str
    interactive: bool
    emit: Callable[[dict[str, Any]], None]
    inbox: list[str] = field(default_factory=list)
    delivered: list[str] = field(default_factory=list)
    history: list[str] = field(default_factory=list)  # messages and answers in order, for the design's chat
    question_id: str | None = None
    questions: list[dict[str, Any]] = field(default_factory=list)
    future: asyncio.Future | None = None


_LIVE: dict[str, LiveRun] = {}


def _threadsafe(fn: Callable[[Any], None]) -> Callable[[Any], None]:
    """fn, callable from any thread or event loop: it runs on the loop that registered
    the run. Studio's stream and Buildplate's tools share one loop in the server, but a
    tool can be called from another loop (tests run the server in a thread)."""
    loop = asyncio.get_running_loop()

    def call(arg: Any) -> None:
        try:
            same = asyncio.get_running_loop() is loop
        except RuntimeError:
            same = False
        if same:
            fn(arg)
        else:
            loop.call_soon_threadsafe(fn, arg)

    return call


def _resolve(fut: asyncio.Future, value: Any) -> None:
    def set_it() -> None:
        if not fut.done():
            fut.set_result(value)

    fut.get_loop().call_soon_threadsafe(set_it)


def register(run_id: str, interactive: bool, emit: Callable[[dict[str, Any]], None]) -> LiveRun:
    """Start tracking a run. emit puts an event on the run's Studio stream; call from
    the run's event loop."""
    run = LiveRun(run_id=run_id, interactive=interactive, emit=_threadsafe(emit))
    _LIVE[run_id] = run
    return run


def unregister(run_id: str) -> LiveRun | None:
    run = _LIVE.pop(run_id, None)
    if run and run.future and not run.future.done():
        run.future.get_loop().call_soon_threadsafe(run.future.cancel)
    return run


def get(run_id: str) -> LiveRun | None:
    return _LIVE.get(run_id)


def interactive(run_id: str) -> bool:
    run = _LIVE.get(run_id)
    return bool(run and run.interactive)


# ---- questions -------------------------------------------------------------------------
def _clean_questions(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list) or not raw:
        raise RunError("questions must be a list of one to four questions.")
    out = []
    for q in raw[:MAX_QUESTIONS]:
        if not isinstance(q, dict) or not str(q.get("question") or "").strip():
            raise RunError("Each question needs question text.")
        opts = [o for o in (q.get("options") or []) if isinstance(o, dict) and str(o.get("label") or "").strip()]
        if len(opts) < 2:
            raise RunError("Each question needs at least two options.")
        out.append({
            "question": str(q["question"]).strip()[:500],
            "header": str(q.get("header") or "").strip()[:40],
            "multi_select": bool(q.get("multi_select")),
            "options": [{"label": str(o["label"]).strip()[:80], "description": str(o.get("description") or "").strip()[:300]}
                        for o in opts[:MAX_OPTIONS]],
        })
    return out


async def ask(run_id: str, raw_questions: Any, timeout: float | None = None) -> str:
    """The ask_user tool: show the questions in Studio, wait for the answers and return
    them as text for the model. Never raises for the model's sake; problems come back as
    text it can act on."""
    run = _LIVE.get(run_id)
    if run is None or not run.interactive:
        return "The user can't be asked during this request. Make a sensible assumption, state it, and continue."
    if run.future is not None and not run.future.done():
        return "A question is already waiting for the user's answer."
    try:
        questions = _clean_questions(raw_questions)
    except RunError as exc:
        return f"Error: {exc}"
    run.question_id = "q_" + secrets.token_urlsafe(8)
    run.questions = questions
    run.future = asyncio.get_running_loop().create_future()
    run.emit({"type": "question", "kind": "agent", "run_id": run_id, "question_id": run.question_id, "questions": questions})
    try:
        answers = await asyncio.wait_for(run.future, timeout or QUESTION_TIMEOUT)
    except asyncio.TimeoutError:
        run.emit({"type": "question_closed", "question_id": run.question_id, "reason": "timeout"})
        return ("The user did not answer within the time allowed. Continue with your best assumption and say which "
                "one you made.")
    finally:
        run.future = None
    lines = []
    for q, a in zip(questions, answers):
        lines.append(f"Q: {q['question']}\nA: {a}")
        run.history.append(f"Answered: {q['question']} {a}")
    return "The user answered:\n" + "\n".join(lines) + _inbox_note(run)


def answer(run_id: str, question_id: str, answers: list[Any]) -> None:
    """Studio's answers to the pending question: one entry per question, each a string
    or a list of strings (multi-select and typed answers)."""
    run = _LIVE.get(run_id)
    if run is None:
        raise RunError("This request has already finished.")
    if run.future is None or run.future.done() or run.question_id != question_id:
        raise RunError("That question is no longer waiting for an answer.")
    if not isinstance(answers, list) or len(answers) != len(run.questions):
        raise RunError("Answer every question.")
    out = []
    for a in answers:
        parts = [str(x).strip() for x in (a if isinstance(a, list) else [a]) if str(x).strip()]
        if not parts:
            raise RunError("Answer every question.")
        out.append(", ".join(p[:500] for p in parts))
    _resolve(run.future, out)
    run.emit({"type": "question_closed", "question_id": question_id, "reason": "answered", "answers": out})


# ---- messages while a run works --------------------------------------------------------
def send(run_id: str, text: str) -> None:
    run = _LIVE.get(run_id)
    if run is None:
        raise RunError("This request has already finished. Send your message as a new request.")
    if not run.interactive:
        raise RunError("This request can't take messages.")
    text = (text or "").strip()
    if not text:
        raise RunError("The message is empty.")
    run.inbox.append(text[:MAX_MESSAGE])


def take_messages(run_id: str) -> list[str]:
    """Messages not yet given to the agent, marked as delivered."""
    run = _LIVE.get(run_id)
    if run is None or not run.inbox:
        return []
    msgs, run.inbox = run.inbox, []
    run.delivered += msgs
    run.history += msgs
    run.emit({"type": "message_delivered", "count": len(msgs)})
    return msgs


def _inbox_note(run: LiveRun) -> str:
    msgs = take_messages(run.run_id)
    return message_note(msgs)


def message_note(msgs: list[str]) -> str:
    if not msgs:
        return ""
    body = "\n".join(f"- {m}" for m in msgs)
    return ("\n\nThe user sent a message while you were working. Take it into account from now on; it may change "
            "the requirements:\n" + body)


def with_messages(run_id: str, text: str) -> str:
    """A tool result for the model, with any waiting messages from the user appended."""
    run = _LIVE.get(run_id)
    return text + (_inbox_note(run) if run else "")


def hold_submit(run_id: str) -> str | None:
    """submit_design's answer when the user has said something the agent hasn't seen:
    don't save yet, so a change of mind mid-run is acted on rather than lost."""
    run = _LIVE.get(run_id)
    if run is None or not run.inbox:
        return None
    return "Not saved yet." + _inbox_note(run) + "\nUpdate the design if needed, check it, then submit again."


# ---- progress --------------------------------------------------------------------------
def progress(run_id: str, raw_steps: Any) -> str:
    """The update_progress tool: validate the checklist and show it in Studio."""
    run = _LIVE.get(run_id)
    if not isinstance(raw_steps, list):
        return "Error: steps must be a list of {title, status}."
    steps = []
    for st in raw_steps[:20]:
        if not isinstance(st, dict) or not str(st.get("title") or "").strip():
            continue
        status = st.get("status") if st.get("status") in PROGRESS_STATES else "pending"
        steps.append({"title": str(st["title"]).strip()[:120], "status": status})
    if run is not None:
        run.emit({"type": "progress", "steps": steps})
    return with_messages(run_id, "Progress updated.")
