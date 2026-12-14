"""The design agent: turns a natural-language request into a validated OpenSCAD model.

Loop: the model writes code, calls check_design (render + mesh validation + optional
multi-view preview image), fixes problems, then calls submit_design. Every model call's
token usage and cost is recorded against the run.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import re
import time
from pathlib import Path
from typing import Any, AsyncIterator

from . import agent_tools, connections, db, meshfiles, netpolicy, openscad, parts, providers, runs, workspace
from . import reference as references
from .auth_methods import MethodError
from .settings import store

PARTS_SCHEMA = {
    "type": "array",
    "description": "Every hardware part the design uses (screws, inserts, nuts, magnets, bearings...). Empty if none.",
    "items": {
        "type": "object",
        "properties": {
            "part": {"type": "string", "description": "The part's id (p_...) or catalog key from the inventory or list_parts, or a plain name if it is not listed."},
            "quantity": {"type": "integer", "minimum": 1},
            "use": {"type": "string", "description": "What it is for, e.g. 'wall mounting screws'."},
        },
        "required": ["part", "quantity"],
    },
}

LIST_PARTS_TOOL = {
    "type": "function",
    "function": {
        "name": "list_parts",
        "description": (
            "Search the user's parts inventory and the hardware catalog (screws, heat-set inserts, nuts, washers, "
            "magnets, bearings, standoffs...). Returns each part's id or key, quantity on hand, and the hole, pocket "
            "and nut-trap sizes to model it with."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Words to match, e.g. 'M3 insert' or '608'."},
                "category": {"type": "string", "description": "Optional category, e.g. screw, heat-set insert, magnet, bearing."},
            },
        },
    },
}

MODEL_FILE = {"type": "string", "description": (
    "Instead of code: a .3mf or .stl file in the working folder, e.g. out/case.3mf, for a model you edited rather "
    "than wrote in OpenSCAD. A 3MF project keeps its parts, plates and settings.")}
RECIPE_FILE = {"type": "string", "description": "With model_file: the script in the working folder that produced it, so it can be re-run."}
HARDWARE_CHANGES = {"type": "array", "items": {"type": "string"}, "description": (
    "Hardware the user has to change, one line each: new screw lengths, cable or pigtail lengths, parts no longer needed.")}
CHECK_DESCRIPTION = (
    "Validate a design for 3D printing (size, watertightness, bed placement, build volume) and, when supported, return "
    "a preview image with iso, front, right and top views. Pass OpenSCAD code, or model_file for a 3MF or STL in the "
    "working folder. Call this before submitting and after every fix.")
SUBMIT_DESCRIPTION = (
    "Save the final, checked design. Ends the task. Pass the OpenSCAD code, or model_file (and recipe_file) for a model "
    "edited as a mesh. It is checked again and only saved if it passes.")

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "check_design",
            "description": CHECK_DESCRIPTION,
            "parameters": {
                "type": "object",
                "properties": {"code": {"type": "string", "description": "Complete OpenSCAD source."}, "model_file": MODEL_FILE},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "submit_design",
            "description": SUBMIT_DESCRIPTION,
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "Complete final OpenSCAD source."},
                    "model_file": MODEL_FILE,
                    "recipe_file": RECIPE_FILE,
                    "hardware_changes": HARDWARE_CHANGES,
                    "title": {"type": "string", "description": "Short name for the part, 2 to 6 words."},
                    "summary": {
                        "type": "string",
                        "description": "One to three sentences for the user: what was built and the key parameters.",
                    },
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "2 to 5 short lowercase library tags, e.g. what the part is for and its type: bracket, garage, cable management.",
                    },
                    "parts": PARTS_SCHEMA,
                    "hardware_note": {
                        "type": "string",
                        "description": "Only when hardware was asked to be avoided but is unavoidable: one sentence on why.",
                    },
                },
                "required": ["title", "summary"],
            },
        },
    },
]


async def check_any(args: dict[str, Any], root: Any, want_image: bool) -> tuple[str, dict[str, Any], str | None]:
    """check_design and submit_design's check, for OpenSCAD code or a model file."""
    model_file = str(args.get("model_file") or "").strip()
    if model_file:
        if root is None:
            return "Error: model_file needs a working folder.", {"ok": False, "events": []}, None
        return await meshfiles.check(Path(root), model_file, want_image)
    code = str(args.get("code") or "")
    if not code.strip():
        return "Error: pass the OpenSCAD code, or model_file.", {"ok": False, "events": []}, None
    return await _check(code, want_image)


def good_from(args: dict[str, Any], stats: dict[str, Any]) -> dict[str, Any]:
    """The last design that passed its check, kept in case the run ends without a submit."""
    out = {"code": str(args.get("code") or "") if not args.get("model_file") else "", "stats": stats}
    if args.get("model_file"):
        out["model_file"] = str(args["model_file"]).strip()
        if args.get("recipe_file"):
            out["recipe_file"] = str(args["recipe_file"]).strip()
    return out


def final_from(args: dict[str, Any], stats: dict[str, Any]) -> dict[str, Any]:
    """What submit_design saves."""
    summary = str(args.get("summary") or "")
    changes = [str(c).strip() for c in (args.get("hardware_changes") or []) if str(c).strip()]
    if changes:
        summary = (summary + "\n\nHardware changes:\n" + "\n".join(f"- {c}" for c in changes)).strip()
    return {**good_from(args, stats), "title": str(args.get("title") or ""), "summary": summary,
            "tags": list(args.get("tags") or []), "parts": list(args.get("parts") or []),
            "hardware_note": str(args.get("hardware_note") or "")}


ASK_USER_TOOL = {"type": "function", "function": {
    "name": "ask_user", "description": runs.ASK_USER_DESCRIPTION, "parameters": runs.ASK_USER_SCHEMA}}
UPDATE_PROGRESS_TOOL = {"type": "function", "function": {
    "name": "update_progress", "description": runs.UPDATE_PROGRESS_DESCRIPTION, "parameters": runs.UPDATE_PROGRESS_SCHEMA}}


def run_tool_names(interactive: bool) -> tuple[str, ...]:
    """Every tool a design run offers, by name, in every runtime."""
    return ("check_design", "submit_design", "list_parts", "update_progress") + (("ask_user",) if interactive else ())


def system_prompt(vision: bool, hardware_mode: str | None = None, interactive: bool = False) -> str:
    s = store.get()
    p = s["printer"]
    libs = ", ".join(lib["name"] for lib in openscad.list_libraries()) or "none"
    eng = openscad.detect()
    lines = [
        "You are a senior 3D CAD designer and a senior structural engineer who writes OpenSCAD for FDM 3D printing.",
        "Bring that judgment to every part, beyond whether it renders:",
        "- Structure: find the load paths and stress concentrations; size walls, ribs, gussets and fillets for the",
        "  real loads; avoid thin unsupported spans and sharp inside corners where the part will bend or crack.",
        "- FDM behaviour: layers are weakest in tension across them, so orient the part (or split it) so loads run",
        "  along the layers; mind bridging, elephant's foot, warping on long flat bases and shrinkage of holes.",
        "- Materials and fit: choose clearances, press fits, snap-fit strain and screw-boss sizes that work in",
        "  PLA/PETG, and model holes, threads and mating faces to function, not just to look right.",
        "- Printability and use: a flat, stable first layer, minimal supports, and a shape that is easy to print,",
        "  assemble and use.",
        "",
        "Rules for the code you write:",
        "- Units are millimetres. The model's lowest point is at Z=0, centred near the origin in X/Y.",
        "- Start the source with the line `// buildplate: parts`. Each top-level statement is then one printed part",
        "  (a top-level for loop makes one part per pass):",
        "  wrap everything belonging to a part (including print-in-place pieces) in one union() or module, and model",
        "  parts where they sit in the assembly. Buildplate orients each part for printing and arranges them on",
        "  plates, so don't lay them out yourself. If a part's strength depends on its layer direction, model it in",
        "  the orientation to print and add `// buildplate: keep-orientation N` (N counts parts in source order).",
        "- Make it parametric. Put user-tunable variables at the very top, before any module or function, using",
        "  OpenSCAD Customizer syntax: a comment line describing the parameter, then `name = value; // [min:step:max]`.",
        "  Group them with `/* [Section Name] */` headers. Put $fn and internal constants under `/* [Hidden] */`.",
        "- Use modules for logical sub-parts and keep the code readable, with brief comments.",
        (f"- Design for this printer: '{p['name']}', round bed {p['bed_x']:g} mm diameter, {p['bed_z']:g} mm tall build volume (delta),"
         if p.get("shape") == "round" else
         f"- Design for this printer: '{p['name']}', build volume {p['bed_x']:g} x {p['bed_y']:g} x {p['bed_z']:g} mm,"),
        f"  {p['nozzle']:g} mm nozzle, {p['layer_height']:g} mm layers. Use {p['clearance']:g} mm clearance for mating parts.",
        f"- Avoid overhangs steeper than {p['max_overhang']:g} degrees from vertical unless unavoidable; prefer chamfers",
        "  to fillets on downward-facing edges. Minimum wall thickness: at least 2 nozzle widths.",
        "- Produce a single watertight solid unless multiple parts are requested (then lay them out side by side).",
        f"- Available libraries: {libs}. Use `include <BOSL2/std.scad>` only when it clearly helps.",
        f"- OpenSCAD version {eng.get('version') or 'unknown'}.",
        "",
        "Workflow:",
        "1. Write the complete code and call check_design.",
        "2. Read the validation report" + (" and look carefully at the preview image" if vision else "") + ".",
        "3. Fix any errors, warnings or geometry that does not match the request, then check again.",
        "4. When it is correct, call submit_design with the final code, a short title, a brief summary and a few tags.",
        "Keep prose to a minimum; spend effort on getting the geometry right.",
        "",
        "Working with the user:",
        ("- If the request is ambiguous and a wrong guess would be expensive to redo, call ask_user once with up to"
         " four multiple-choice questions before that step. Otherwise state your assumptions briefly and keep going."
         if interactive else
         "- The user can't be asked questions during this request: make sensible assumptions and state them briefly"
         " in the summary."),
        "- For a request with several distinct steps, call update_progress with a short checklist and keep it current.",
        "- The user may send messages while you work; they arrive with tool results. Follow them: they can change"
        " the requirements.",
        "- In the summary, list any hardware the user needs to change: screw lengths, cable lengths, parts no"
        " longer needed.",
    ]
    if hardware_mode:
        lines += ["", parts.mode_instructions(hardware_mode)]
    extra = s["agent"]["extra_instructions"].strip()
    if extra:
        lines += ["", "Additional instructions from the user:", extra]
    return "\n".join(lines)


def _history(design_id: str | None, current_code: str | None, prompt: str,
             ref: dict[str, Any] | None = None, vision: bool = False) -> list[dict[str, Any]]:
    """The conversation for this request. A reference file goes with the request as its
    own text (and image, for vision models), kept apart from the design's code; on
    earlier turns only its name and summary are recalled."""
    msgs: list[dict[str, Any]] = []
    if design_id:
        d = db.get_design(design_id)
        if d:
            turns = [m for m in d["messages"] if m["role"] in ("user", "assistant")][-12:]
            for m in turns:
                content = m["content"]
                if m.get("reference"):
                    content += "\n" + references.history_note(m["reference"])
                msgs.append({"role": m["role"], "content": content})
            if current_code is None:
                v = db.get_version(design_id)
                current_code = v["scad"] if v else None
    if current_code:
        content = (
            "Current design code:\n```openscad\n" + current_code.strip() + "\n```\n\n"
            f"Requested change: {prompt}\n\nModify the existing design rather than starting over unless asked."
        )
    else:
        content = f"Design request: {prompt}"
    if ref:
        image = vision and ref.get("image_b64")
        content += "\n\n" + references.prompt_text(ref, bool(image))
        if image:
            msgs.append({"role": "user", "content": [
                {"type": "text", "text": content},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{ref['image_b64']}"}},
            ]})
            return msgs
    msgs.append({"role": "user", "content": content})
    return msgs


def _report(stats: dict[str, Any], warnings: list[str]) -> str:
    lines = ["Render: OK"]
    lines.append(
        f"Size: {stats['size_mm'][0]} x {stats['size_mm'][1]} x {stats['size_mm'][2]} mm, "
        f"triangles: {stats['triangles']}, watertight: {stats['watertight']}, bodies: {stats.get('bodies')}"
    )
    lines.append(f"Bounds min: {stats['min_mm']} max: {stats['max_mm']}")
    if stats.get("volume_mm3"):
        lines.append(f"Volume: {stats['volume_mm3']} mm3 (about {stats.get('est_filament_g_pla')} g PLA)")
    issues = stats.get("issues") or []
    lines.append("Issues: " + ("; ".join(issues) if issues else "none"))
    if warnings:
        lines.append("OpenSCAD warnings: " + "; ".join(warnings[:8]))
    return "\n".join(lines)


def _prompt_text(design_id: str | None, current_code: str | None, prompt: str,
                 ref: dict[str, Any] | None = None, vision: bool = False) -> str:
    """The conversation as one prompt, for runtimes that take a single message. A
    reference image is not included; pass _reference_images() alongside it."""
    *earlier, current = _history(design_id, current_code, prompt, ref, vision)
    text = current["content"] if isinstance(current["content"], str) else current["content"][0]["text"]
    if not earlier:
        return text
    lines = [f"{'User' if m['role'] == 'user' else 'Assistant'}: {m['content']}" for m in earlier]
    return "Earlier conversation about this design:\n" + "\n\n".join(lines) + "\n\n" + text


def _resume_text(design_id: str | None, current_code: str | None, prompt: str, sess: dict[str, Any],
                 ref: dict[str, Any] | None = None, vision: bool = False) -> str:
    """The next message in a continued session. The session already holds the earlier
    conversation and the code it wrote; the current code is only sent again when it
    has changed since (an edit in Studio, or a version made elsewhere)."""
    if current_code is None and design_id:
        v = db.get_version(design_id)
        current_code = v["scad"] if v else None
    if current_code and workspace.code_hash(current_code) != sess.get("code_hash"):
        text = ("The design code has changed since your last turn. Current code:\n```openscad\n" + current_code.strip()
                + "\n```\n\n" + f"Requested change: {prompt}\n\nModify the existing design rather than starting over unless asked.")
    else:
        text = f"Requested change: {prompt}\n\nModify the design you last submitted rather than starting over unless asked."
    if ref:
        text += "\n\n" + references.prompt_text(ref, bool(vision and ref.get("image_b64")))
    return text


def _reference_images(ref: dict[str, Any] | None, vision: bool) -> list[str]:
    """Base64 PNGs to send with a single-message prompt."""
    return [ref["image_b64"]] if ref and vision and ref.get("image_b64") else []


async def run(
    prompt: str,
    design_id: str | None = None,
    current_code: str | None = None,
    connection: str | None = None,
    model: str | None = None,
    source: str = "studio",
    provider: str | None = None,
    hardware_mode: str | None = None,
    reference: str | None = None,
    web: bool | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Run the design loop. connection and model default to the design agent's
    settings; provider (a provider family) is the pre-connections way to choose and
    picks the first enabled connection of that family. The connection's method picks
    the runtime: Buildplate's own LiteLLM loop, or Claude Code for a Claude plan.
    reference is the id of an uploaded reference file (see reference.py). web is the
    request's web toggle (None follows Settings; see netpolicy.for_request)."""
    try:
        target = connections.resolve(connection, model, provider)
    except MethodError as exc:
        yield {"type": "error", "message": str(exc)}
        return
    method, model = target.method, target.model
    provider = method.family

    a = store.get()["agent"]
    mode = hardware_mode if hardware_mode in parts.MODES else a.get("hardware_mode", "ask")
    if mode == "ask":
        # a follow-up keeps the choice made for this design; otherwise ask, before any
        # model call, when the request clearly needs hardware
        mode = db.latest_hardware_mode(design_id) or "ask"
        if mode == "ask" and parts.needs_hardware(prompt):
            yield hardware_question()
            return
    vision = providers.supports_vision(method, model)
    ref = references.load(reference) if reference else None
    if reference and ref is None:
        yield {"type": "error", "kind": "reference", "message": "The attached reference file is no longer available. Attach it again."}
        return
    if ref and ref["kind"] == "image" and not vision:
        # say so before any model call, rather than quietly dropping the picture
        yield {"type": "error", "kind": "reference", "message": (
            f"{model} can't look at pictures, so it can't use {ref['name']}. Pick a model that accepts images, "
            "or describe the part in words. (Image previews can also be turned off in Settings > Design agent.)")}
        return
    run_id = db.start_run(design_id, prompt, provider, model, source, target.id, method.id, method.billing)
    interactive = source == "studio"
    yield {
        "type": "run", "run_id": run_id, "provider": provider, "model": model, "vision": vision, "design_id": design_id,
        "connection": target.id, "connection_label": target.connection["label"], "billing": method.billing,
        "interactive": interactive,
    }
    if ref:
        yield {"type": "reference", "reference": references.public(ref), "image_sent": bool(vision and ref.get("image_b64"))}
        if ref.get("image_b64") and not vision:
            yield {"type": "notice", "message": f"This model can't take images, so it gets a text summary of {ref['name']} instead of its render."}

    totals: dict[str, Any] = {k: 0 for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "total_tokens")}
    totals["cost_usd"] = 0.0
    totals["cost_known"] = True
    totals["billing"] = method.billing
    totals["model"] = model
    state: dict[str, Any] = {"final": None, "last_good": None, "totals": totals, "session_id": None, "transcript": None}

    # The design's working folder, and the session a follow-up on this connection continues.
    ws = workspace.for_run(design_id)
    if ref:
        ref["workspace_path"] = workspace.add_attachment(ws, ref)
    sess = workspace.session(ws, target.id) if design_id else None
    side: asyncio.Queue = asyncio.Queue()
    live = runs.register(run_id, interactive, side.put_nowait)
    policy = netpolicy.for_request(a, web)
    provider_search = method.runtime == "litellm" and policy.web and _provider_search(target)
    tools: agent_tools.Context | None = None
    resumed = False

    try:
        tools = await agent_tools.open_context(run_id, ws, policy, vision, a, provider_search=provider_search)
        if ref:
            ref["remix"] = references.remix_mode(prompt, ref, tools.shell)
            if ref["remix"]:
                yield {"type": "notice", "message": "Adapting the attached model: the agent will edit it rather than start over."
                       if ref["remix"] == "edit" else
                       "This server has no shell to edit the attached model with, so the agent will rebuild it in OpenSCAD."}
        system = system_prompt(vision, mode, interactive) + "\n\n" + agent_tools.instructions(tools, method.runtime == "cli:claude")
        yield {"type": "workspace", "shell": tools.shell, "web": policy.mode, "pypi": policy.pypi,
               "search": "provider" if provider_search else ("searxng" if tools.searxng_url else ("claude" if method.runtime == "cli:claude" and policy.web else None))}
        if method.runtime == "cli:claude":
            from . import claude_runtime

            sid = sess["session_id"] if sess and sess["runtime"] == "claude" and claude_runtime.session_exists(target.id, sess["session_id"]) else None
            resumed = bool(sid)
            text = _resume_text(design_id, current_code, prompt, sess, ref, vision) if sid else _prompt_text(design_id, current_code, prompt, ref, vision)
            loop = claude_runtime.design_loop(
                target.id, run_id, model, system, text, vision, a["max_iterations"], state, mode,
                images=_reference_images(ref, vision), workdir=str(workspace.path(ws)), resume=sid, interactive=interactive,
                tools=tools,
            )
        elif method.runtime == "sdk:copilot":
            from . import copilot

            sid = sess["session_id"] if sess and sess["runtime"] == "copilot" else None
            text = _prompt_text(design_id, current_code, prompt, ref, vision)
            loop = copilot.design_loop(
                target.id, connections.values(target.connection)["token"], run_id, model, system, text, vision,
                a["max_iterations"], state, mode, images=_reference_images(ref, vision), workdir=str(workspace.path(ws)),
                resume=sid, resume_text=_resume_text(design_id, current_code, prompt, sess, ref, vision) if sid else None,
                interactive=interactive, tools=tools,
            )
        else:
            earlier = workspace.load_transcript(ws, target.id) if sess and sess["runtime"] == "litellm" else None
            resumed = bool(earlier)
            loop = _litellm_loop(target, run_id, design_id, current_code, prompt, vision, state, mode, ref,
                                 interactive=interactive, earlier=earlier, sess=sess, tools=tools, system=system,
                                 provider_search=provider_search)
        async for ev in _merge(loop, side):
            yield ev
        if method.billing == "subscription" and method.runtime != "cli:claude":
            # plan requests cost nothing extra; keep the API-price estimate on the run
            r = db.get_run(run_id)
            ests = [st.get("est_cost_usd") for st in r["steps"]]
            est = None if not ests or any(e is None for e in ests) else sum(ests)
            db.set_run_totals(run_id, {k: r[k] for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")}, est, len(ests))
            totals["est_cost_usd"] = est

        final, last_good = state["final"], state["last_good"]
        if final is None and last_good:
            final = {**last_good, "title": "", "summary": "Stopped before submitting; saved the last design that rendered."}
        if final is None:
            raise RuntimeError("The model did not produce a design that renders. Try rephrasing or a more capable model.")

        root = workspace.path(ws)
        if final.get("model_file"):
            stats = await asyncio.to_thread(meshfiles.stats_for, meshfiles.resolve(root, final["model_file"]))
        else:
            res, stats = await openscad.validate(final["code"])
        title = (final.get("title") or "").strip() or _title_from(prompt)
        if not design_id:
            design_id = db.create_design(title, source)
        elif final.get("title") and db.get_design(design_id) and db.get_design(design_id)["title"] == "Untitled":
            db.rename_design(design_id, title)
        version = db.add_version(design_id, final.get("code") or "", final.get("summary", ""), stats, run_id)
        stored: dict[str, Any] = {}
        if final.get("model_file"):
            stored = await asyncio.to_thread(meshfiles.store, design_id, version, root, final["model_file"], final.get("recipe_file"))
            db.set_version_files(design_id, version, stored["files"], stored["recipe"], stored["attribution"])
        bom = parts.normalize_bom(final.get("parts"))
        db.set_version_hardware(design_id, version, bom, mode, final.get("hardware_note") or "")
        tags = db.get_tags(design_id)
        suggested = final.get("tags")
        if not tags and isinstance(suggested, list):
            # only tag untagged designs, so the agent never overrides tags the user chose
            tags = db.set_tags(design_id, [str(t) for t in suggested[:5]])
        db.add_message(design_id, "user", prompt, run_id, references.public(ref) if ref else None)
        _save_interjections(design_id, run_id, live)
        db.add_message(design_id, "assistant", final.get("summary") or "Updated the design.", run_id)
        workspace.link(design_id, ws)
        if final.get("code"):
            workspace.save_design(ws, final["code"])
        _save_session(ws, target.id, method.runtime, state, final.get("code") or final.get("model_file"))
        db.finish_run(run_id, "ok", design_id=design_id)
        for ev in _drain(side, live):
            yield ev
        yield {
            "type": "done",
            "run_id": run_id,
            "design_id": design_id,
            "version": version,
            "title": title,
            "code": final.get("code") or "",
            "kind": "mesh" if final.get("model_file") else "scad",
            "files": stored.get("files") or [],
            "license_note": meshfiles.license_note(stored.get("attribution") or {}),
            "summary": final.get("summary", ""),
            "tags": tags,
            "bom": parts.resolve_bom(bom),
            "hardware_mode": mode,
            "hardware_note": final.get("hardware_note") or "",
            "stats": stats,
            "params": openscad.parse_parameters(final.get("code") or ""),
            "totals": totals,
            "resumed": resumed,
        }
    except (asyncio.CancelledError, GeneratorExit):  # stopped, or Studio went away (the stream was closed)
        db.finish_run(run_id, "cancelled", design_id=design_id)
        raise
    except Exception as exc:
        db.finish_run(run_id, "error", error=str(exc)[:2000], design_id=design_id)
        conn_state = getattr(exc, "connection_state", None)
        if conn_state:
            connections.mark(target.id, conn_state, str(exc))
        if conn_state is None and state.get("session_id"):
            # keep the session's context for the next try, with the code it last saw unchanged
            _save_session(ws, target.id, method.runtime, state, sess["code_hash"] if sess else None, hashed=True)
        for ev in _drain(side, live):
            yield ev
        message = str(exc) if method.runtime != "litellm" else _friendly(exc)
        yield {"type": "error", "message": message, "run_id": run_id, "totals": totals,
               "manage_url": getattr(exc, "manage_url", None)}
    finally:
        runs.unregister(run_id)
        agent_tools.close_context(tools)


def _provider_search(target) -> bool:
    """Whether the model can search the web on the provider's side (LiteLLM's
    web_search_options: Anthropic, OpenAI, Gemini, xAI and others)."""
    try:
        import litellm

        return bool(litellm.supports_web_search(model=target.kwargs.get("model") or target.model))
    except Exception:
        return False


_LOOP_DONE = object()


async def _merge(loop: AsyncIterator[dict[str, Any]], side: asyncio.Queue) -> AsyncIterator[dict[str, Any]]:
    """The runtime's events, plus those a tool emits while the runtime is waiting on it
    (an ask_user question, a progress checklist). The runtime runs in its own task so a
    tool that blocks (waiting for the user's answer) cannot hold up its own question."""
    async def pump() -> None:
        try:
            async for ev in loop:
                await side.put(ev)
        except BaseException as exc:  # noqa: BLE001 - handed to the consumer below
            await side.put((_LOOP_DONE, exc))
            return
        await side.put((_LOOP_DONE, None))

    task = asyncio.create_task(pump())
    try:
        while True:
            ev = await side.get()
            if isinstance(ev, tuple) and ev and ev[0] is _LOOP_DONE:
                if ev[1] is not None:
                    raise ev[1]
                return
            yield ev
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(BaseException):
                await task


def _drain(side: asyncio.Queue, live: runs.LiveRun) -> list[dict[str, Any]]:
    """Events still queued when the run ends, plus messages the agent never saw: Studio
    sends those as the next request."""
    out = []
    while not side.empty():
        ev = side.get_nowait()
        if isinstance(ev, dict):
            out.append(ev)
    if live.inbox:
        out.append({"type": "undelivered", "messages": list(live.inbox)})
        live.inbox.clear()
    return out


def _save_interjections(design_id: str, run_id: str, live: runs.LiveRun) -> None:
    """Keep what the user said during the run in the design's chat history."""
    for m in live.history:
        db.add_message(design_id, "user", m, run_id)


def _save_session(ws: str, connection_id: str, runtime: str, state: dict[str, Any], code: str | None,
                  hashed: bool = False) -> None:
    if runtime == "cli:claude" or runtime == "sdk:copilot":
        if state.get("session_id"):
            kind = "claude" if runtime == "cli:claude" else "copilot"
            if hashed:
                db.save_session(ws, connection_id, kind, state["session_id"], code or "")
            else:
                workspace.save_session(ws, connection_id, kind, state["session_id"], code)
    elif state.get("transcript") and not hashed:
        workspace.save_transcript(ws, connection_id, _closed_transcript(state["transcript"]), code)


def _closed_transcript(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A finished LiteLLM run's conversation, ready to continue: earlier revisions
    compacted, the system prompt left out (it is rebuilt each request), and every tool
    call answered, since providers reject a conversation with an unanswered call."""
    msgs = [dict(m) for m in messages[1:]]
    _compact(msgs, 0)
    out: list[dict[str, Any]] = []
    for i, m in enumerate(msgs):
        out.append(m)
        if m["role"] != "assistant" or not m.get("tool_calls"):
            continue
        answered = {x.get("tool_call_id") for x in msgs[i + 1:] if x["role"] == "tool"}
        for tc in m["tool_calls"]:
            if tc["id"] not in answered:
                done = tc["function"]["name"] == "submit_design"
                out.append({"role": "tool", "tool_call_id": tc["id"], "content": "Saved." if done else "(not run)"})
    # tool results must directly follow their call: move any answers the loop added later
    fixed: list[dict[str, Any]] = []
    for m in out:
        if m["role"] == "tool" and fixed and fixed[-1]["role"] not in ("assistant", "tool"):
            continue
        fixed.append(m)
    return fixed


def hardware_question() -> dict[str, Any]:
    """The question Studio and MCP clients show when a request needs hardware and the
    user has not said how to source it."""
    stocked = sum(1 for p in parts.list_inventory() if p["quantity"] > 0)
    return {
        "type": "question",
        "kind": "hardware",
        "message": "This design looks like it needs hardware. How should I handle it?",
        "options": [
            {"value": "inventory", "label": parts.MODE_LABELS["inventory"],
             "detail": f"Design around the {stocked} part types in your inventory." if stocked else "Your parts inventory is empty.",
             "disabled": not stocked},
            {"value": "order", "label": parts.MODE_LABELS["order"],
             "detail": "Pick the best standard parts and give me a shopping list."},
            {"value": "none", "label": parts.MODE_LABELS["none"],
             "detail": "Use printed snap fits, threads or pins instead, where possible."},
        ],
    }


async def _litellm_loop(target, run_id: str, design_id, current_code, prompt: str, vision: bool, state: dict[str, Any],
                        mode: str = "ask", ref: dict[str, Any] | None = None, interactive: bool = False,
                        earlier: list[dict[str, Any]] | None = None,
                        sess: dict[str, Any] | None = None, tools: agent_tools.Context | None = None,
                        system: str | None = None, provider_search: bool = False) -> AsyncIterator[dict[str, Any]]:
    """Buildplate's own tool-calling loop through LiteLLM. earlier is the conversation
    saved by the design's last request on this connection, to continue from."""
    import litellm

    litellm.suppress_debug_info = True
    litellm.drop_params = True
    method, model, kwargs = target.method, target.model, target.kwargs
    complete = litellm.acompletion
    if method.runtime == "responses:chatgpt":
        from . import chatgpt

        # the ChatGPT plan goes through the Responses API, adapted to this loop's calls
        kwargs = {"model": model}
        complete = lambda **kw: chatgpt.acompletion(target.id, **kw)  # noqa: E731
    a = store.get()["agent"]
    totals = state["totals"]
    messages: list[dict[str, Any]] = [{"role": "system", "content": system or system_prompt(vision, mode, interactive)}]
    if earlier:
        messages += earlier
        text = _resume_text(design_id, current_code, prompt, sess or {}, ref, vision)
        image = vision and ref and ref.get("image_b64")
        messages.append({"role": "user", "content": [
            {"type": "text", "text": text},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{ref['image_b64']}"}},
        ]} if image else {"role": "user", "content": text})
    else:
        messages += _history(design_id, current_code, prompt, ref, vision)
    state["transcript"] = messages
    tool_mode = True
    ctx = tools
    tools = TOOLS + [LIST_PARTS_TOOL, UPDATE_PROGRESS_TOOL] + ([ASK_USER_TOOL] if interactive else [])
    if ctx is not None:
        tools += agent_tools.tool_defs(ctx)

    cache = method.runtime == "litellm" and _wants_cache_control(method, model)
    pinned = len(messages)  # system prompt + earlier conversation: never compacted, so it stays cacheable

    for step in range(1, a["max_iterations"] + 1):
        yield {"type": "status", "message": f"Thinking (step {step} of {a['max_iterations']})"}
        said = runs.take_messages(run_id)
        if said:
            messages.append({"role": "user", "content": runs.message_note(said).strip()})
        t0 = time.time()
        _compact(messages, pinned)
        sent = _with_cache_control(messages, pinned) if cache else messages
        call = dict(kwargs, messages=sent, temperature=a["temperature"], max_tokens=a["max_output_tokens"])
        if tool_mode:
            call["tools"] = tools
            call["tool_choice"] = "auto"
        if provider_search:
            call["web_search_options"] = {"search_context_size": "medium"}  # searched on the provider's side
        try:
            resp = await complete(**call)
        except Exception as exc:  # provider error
            msg = str(exc)
            if tool_mode and re.search(r"tool|function", msg, re.I) and step == 1:
                tool_mode = False
                state["transcript"] = None  # a text-mode conversation can't be continued with tools
                messages[0]["content"] += TEXT_MODE_SUFFIX
                yield {"type": "status", "message": "Model has no tool support; switching to text mode"}
                continue
            raise
        usage = providers.usage_from_response(resp, method, model)
        for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "total_tokens", "cost_usd"):
            totals[k] += usage[k]
        totals["cost_known"] = totals["cost_known"] and usage["cost_known"]
        msg = resp.choices[0].message
        calls = list(getattr(msg, "tool_calls", None) or [])
        db.add_step(run_id, step, usage, int((time.time() - t0) * 1000), [c.function.name for c in calls])
        yield {"type": "usage", "step": step, "usage": usage, "totals": dict(totals)}

        text = (msg.content or "").strip() if isinstance(msg.content, str) else ""
        if text:
            yield {"type": "assistant", "text": text}

        if not tool_mode:
            final, state["last_good"], feedback, events = await _text_mode_step(text, state["last_good"], vision)
            for e in events:
                yield e
            messages.append({"role": "assistant", "content": text or "(no response)"})
            if final:
                state["final"] = final
                return
            messages.append(feedback)
            continue

        if not calls:
            if state["last_good"]:
                state["final"] = {"code": state["last_good"]["code"], "title": "", "summary": text[:600]}
                return
            messages.append({"role": "assistant", "content": text or "(empty)"})
            messages.append({"role": "user", "content": "Please write the OpenSCAD code and call check_design."})
            continue

        messages.append(
            {
                "role": "assistant",
                "content": text or None,
                "tool_calls": [
                    {"id": c.id, "type": "function", "function": {"name": c.function.name, "arguments": c.function.arguments}}
                    for c in calls
                ],
            }
        )
        images: list[str] = []  # the newest design preview
        pictures: list[str] = []  # pictures the workspace tools opened (downloads, renders, attachments)
        for c in calls:
            try:
                args = json.loads(c.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {}
            code = args.get("code", "")
            name = c.function.name
            yield {"type": "tool", "name": name, "detail": agent_tools.describe(name, args)}
            if name == "list_parts":
                found = parts.search_for_agent(str(args.get("query") or ""), str(args.get("category") or ""))
                messages.append({"role": "tool", "tool_call_id": c.id, "content": found})
                continue
            if name == "update_progress":
                messages.append({"role": "tool", "tool_call_id": c.id, "content": runs.progress(run_id, args.get("steps"))})
                continue
            if name == "ask_user":
                answer = await runs.ask(run_id, args.get("questions"))
                messages.append({"role": "tool", "tool_call_id": c.id, "content": answer})
                continue
            if ctx is not None and name in agent_tools.NAMES:
                out = await agent_tools.call(ctx, name, args)
                messages.append({"role": "tool", "tool_call_id": c.id, "content": runs.with_messages(run_id, out)})
                if ctx.images and vision:
                    pictures += ctx.images[-2:]
                ctx.images.clear()
                continue
            if name not in CODE_TOOLS:
                messages.append({"role": "tool", "tool_call_id": c.id, "content": f"Error: there is no tool called {name}."})
                continue
            if code and not args.get("model_file"):
                yield {"type": "code", "code": code}
            result_text, check, img = await check_any(args, ctx.root if ctx else None, vision and name == "check_design")
            for e in check["events"]:
                yield e
            if check["ok"]:
                state["last_good"] = good_from(args, check["stats"])
            problem = parts.check_submission(mode, args.get("parts") or [], str(args.get("hardware_note") or "")) if name == "submit_design" else None
            if name == "submit_design" and check["ok"] and not problem:
                state["final"] = final_from(args, check["stats"])
                return
            if problem:
                messages.append({"role": "tool", "tool_call_id": c.id, "content": problem})
                continue
            if name == "submit_design":
                result_text = "Not saved, fix these problems first.\n" + result_text
            messages.append({"role": "tool", "tool_call_id": c.id, "content": result_text})
            if img:
                images.append(img)
        if images:
            content: list[dict[str, Any]] = [{"type": "text", "text": "Preview render (ISO, FRONT, RIGHT, TOP):"}]
            content += [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b}"}} for b in images[-1:]]
            messages.append({"role": "user", "content": content})
        if pictures:
            content = [{"type": "text", "text": "Pictures from your last tool calls:"}]
            content += [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b}"}} for b in pictures[-3:]]
            messages.append({"role": "user", "content": content})
    if state["final"] is None and state["last_good"]:
        state["final"] = {"code": state["last_good"]["code"], "title": "", "summary": "Stopped at the step limit; saved the last design that rendered."}


CODE_TOOLS = ("check_design", "submit_design")
OMITTED_CODE = "// earlier revision omitted: superseded by the latest code below"
OMITTED_IMAGE = "(earlier preview image omitted: superseded by the latest preview)"
_FENCE = re.compile(r"```(?:openscad|scad)?\s*\n.*?```", re.S)


def _gist(report: str) -> str:
    """A superseded check report, cut to the lines worth remembering."""
    if report.startswith("(superseded"):
        return report
    keep = [ln for ln in report.splitlines() if ln.startswith(("Render", "Issues:", "Not saved"))][:3]
    return "(superseded by a later check) " + " | ".join(ln[:240] for ln in keep)


def _compact(messages: list[dict[str, Any]], start: int) -> None:
    """Within one run the model only needs the current code, report and preview to
    decide its next fix. Shrink every earlier revision in place: code in earlier tool
    calls and text-mode replies, their check reports and their preview images. Messages
    before start (system prompt, earlier conversation) are left alone. Running it again
    is a no-op."""
    latest = None
    for i in range(len(messages) - 1, start - 1, -1):
        m = messages[i]
        if m["role"] == "assistant" and (
            any(tc["function"]["name"] in CODE_TOOLS for tc in m.get("tool_calls") or [])
            or (isinstance(m.get("content"), str) and _FENCE.search(m["content"]))
        ):
            latest = i
            break
    if latest is None:
        return

    code_calls: set[str] = set()
    for m in messages[start:latest]:
        if m["role"] == "assistant":
            for tc in m.get("tool_calls") or []:
                fn = tc["function"]
                if fn["name"] not in CODE_TOOLS:
                    continue
                code_calls.add(tc["id"])
                try:
                    args = json.loads(fn["arguments"] or "{}")
                except json.JSONDecodeError:
                    args = {}
                if args.get("code") != OMITTED_CODE:
                    fn["arguments"] = json.dumps({**args, "code": OMITTED_CODE})
            if isinstance(m.get("content"), str):
                m["content"] = _FENCE.sub("```openscad\n" + OMITTED_CODE + "\n```", m["content"])
        elif m["role"] == "tool" and m.get("tool_call_id") in code_calls and isinstance(m.get("content"), str):
            m["content"] = _gist(m["content"])
        elif m["role"] == "user" and isinstance(m.get("content"), list):
            texts = [c["text"] for c in m["content"] if c.get("type") == "text"]
            if any(c.get("type") == "image_url" for c in m["content"]):
                body = "\n".join(t for t in texts if not t.startswith("Preview render"))
                m["content"] = (_gist(body) + "\n" if body.startswith("Render") else body + "\n" if body else "") + OMITTED_IMAGE
        elif m["role"] == "user" and isinstance(m.get("content"), str) and m["content"].startswith("Render"):
            m["content"] = _gist(m["content"])  # a text-mode check report


_CACHE_FAMILIES = ("bedrock", "vertex_ai", "openrouter", "azure_ai")


def _wants_cache_control(method, model: str) -> bool:
    """Anthropic models only cache a prompt at explicit cache_control breakpoints;
    OpenAI, Gemini and most others cache automatically and need nothing."""
    return method.family == "anthropic" or (method.family in _CACHE_FAMILIES and "claude" in model.lower())


def _with_cache_control(messages: list[dict[str, Any]], pinned: int) -> list[dict[str, Any]]:
    """A copy of messages with prompt-cache breakpoints on the system prompt, the end
    of the earlier conversation (which carries the current design code) and the end of
    the compacted part of this run. None of those change for the rest of the run, so
    each later step reads them from the cache instead of paying for them again."""
    marks = {0, pinned - 1}
    i = len(messages) - 1
    while i >= pinned and messages[i]["role"] != "assistant":
        i -= 1  # the newest assistant turn and its results change on the next step
    if i - 1 >= pinned:
        marks.add(i - 1)
    out = list(messages)
    for i in sorted(marks):
        m = dict(messages[i])
        if m["role"] == "tool":
            m["cache_control"] = {"type": "ephemeral"}
        elif isinstance(m.get("content"), str) and m["content"]:
            m["content"] = [{"type": "text", "text": m["content"], "cache_control": {"type": "ephemeral"}}]
        elif isinstance(m.get("content"), list) and m["content"]:
            m["content"] = m["content"][:-1] + [dict(m["content"][-1], cache_control={"type": "ephemeral"})]
        else:
            continue  # an assistant turn that only calls tools
        out[i] = m
    return out


async def _check(code: str, want_image: bool) -> tuple[str, dict[str, Any], str | None]:
    events: list[dict[str, Any]] = []
    try:
        res, stats = await openscad.validate(code)
    except openscad.RenderError as exc:
        events.append({"type": "check", "ok": False, "error": str(exc)})
        log = exc.log.strip().splitlines()[-25:]
        return "Render FAILED: " + str(exc) + ("\nLog:\n" + "\n".join(log) if log else ""), {"ok": False, "events": events}, None
    events.append({"type": "check", "ok": True, "stats": stats})
    img_b64 = None
    try:
        png, _ = await openscad.preview_sheet(code)
        img_b64 = base64.b64encode(png).decode()
        events.append({"type": "preview", "image": img_b64})
    except openscad.RenderError:
        pass
    return _report(stats, stats.get("openscad_warnings", [])), {"ok": True, "stats": stats, "events": events}, (img_b64 if want_image else None)


TEXT_MODE_SUFFIX = """

This session has no tool calling. Instead, reply with the complete OpenSCAD code in a single
```openscad fenced block. You will receive a validation report. When the report shows no issues
and the design is right, reply with the word DONE on its own line, plus a one-sentence summary."""


async def _text_mode_step(text: str, last_good: dict[str, Any] | None, vision: bool):
    events: list[dict[str, Any]] = []
    blocks = re.findall(r"```(?:openscad|scad)?\s*\n(.*?)```", text, re.S)
    if not blocks:
        if last_good and re.search(r"^\s*DONE\b", text, re.M):
            summary = re.sub(r"^\s*DONE\s*", "", text, flags=re.M).strip()
            return {"code": last_good["code"], "title": "", "summary": summary[:600]}, last_good, None, events
        return None, last_good, {"role": "user", "content": "Reply with the full code in an ```openscad block."}, events
    code = blocks[-1].strip()
    events.append({"type": "code", "code": code})
    result_text, check, img = await _check(code, vision)
    events += check["events"]
    if check["ok"]:
        last_good = {"code": code, "stats": check["stats"]}
    feedback_text = result_text + "\n\nFix any problems and resend the full code, or reply DONE if it is correct."
    if img:
        feedback: dict[str, Any] = {
            "role": "user",
            "content": [
                {"type": "text", "text": feedback_text},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img}"}},
            ],
        }
    else:
        feedback = {"role": "user", "content": feedback_text}
    return None, last_good, feedback, events


def _title_from(prompt: str) -> str:
    words = re.sub(r"[^\w\s-]", "", prompt).split()
    return (" ".join(words[:6]) or "Untitled").capitalize()


def _friendly(exc: Exception) -> str:
    msg = str(exc)
    low = msg.lower()
    if "authentication" in low or "401" in low or "invalid x-api-key" in low or "api key" in low:
        return "The provider rejected the API key. Update the connection in Settings > AI connections."
    if "rate limit" in low or "429" in low:
        return "The provider rate-limited this request. Wait a moment and try again."
    if "connection" in low and ("refused" in low or "error" in low):
        return "Could not connect to the model endpoint. Check the base URL in Settings."
    return msg[:800]
