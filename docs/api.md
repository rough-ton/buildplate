# REST API

Everything the web interface does is available over HTTP. An interactive reference is served at `/api/docs`.

When a web UI password is set, authenticate with a session cookie from `POST /api/auth/login`, or send the MCP token as `Authorization: Bearer <token>`.

## Design agent

### `POST /api/generate`

Runs the design agent and streams progress as newline-delimited JSON.

```bash
curl -N http://localhost:8080/api/generate \
  -H "content-type: application/json" \
  -H "Authorization: Bearer $TOKEN" \
  -d '{"prompt": "A 40 mm cable clip for a 6 mm cable"}'
```

Body fields: `prompt` (required), `design_id` (to modify an existing design), `code` (start from this code instead of the saved version), `connection` (a connection id from `GET /api/connections`) and `model` (override the default), and `hardware_mode` (`ask`, `inventory`, `order` or `none`; see [Parts inventory](parts.md)). `reference` is the id of a reference file uploaded with `POST /api/references`. `web` (`true` or `false`) turns web access on or off for this request; leave it out to follow Settings. The older `provider` field (a provider family such as `anthropic`) still works and picks the first enabled connection of that family.

Event types, in order of appearance:

| Type | Fields |
| --- | --- |
| `run` | `run_id`, `provider` (family), `model`, `vision`, `connection`, `connection_label`, `billing` (`api`, `subscription`, `cloud` or `local`), `interactive` (whether the run can ask questions and take messages) |
| `reference` | `reference` (`id`, `name`, `kind`, `kind_label`, `summary`, `image_url`), `image_sent` (whether the model got its picture) |
| `notice` | `message`, e.g. that a model without vision gets a reference's text summary instead of its render |
| `workspace` | `shell` (whether the agent has a sandboxed shell), `web` (`open`, `allowlist` or `off`), `pypi`, `search` (`provider`, `searxng`, `claude` or `null`) |
| `status` | `message` |
| `question` | `kind` (`hardware`), `message`, `options` (`value`, `label`, `detail`, `disabled`). Sent instead of running when a request needs hardware and `hardware_mode` is `ask`; send the request again with the chosen `value` |
| `question` | `kind` (`agent`), `run_id`, `question_id`, `questions` (each `question`, `header`, `multi_select`, `options` with `label` and `description`). The agent is waiting: answer with `POST /api/runs/{run_id}/answer` |
| `question_closed` | `question_id`, `reason` (`answered` or `timeout`), `answers` |
| `progress` | `steps` (each `title` and `status`: `pending`, `in_progress` or `done`), the agent's plan for the request |
| `message_delivered` | `count`: how many messages sent with `POST /api/runs/{run_id}/message` the agent has now seen |
| `undelivered` | `messages`: messages the agent never saw before the run ended. Studio sends them as the next request |
| `usage` | `step`, `usage` (this call), `totals` (so far) |
| `assistant` | `text` |
| `tool` | `name`, and for workspace tools (`bash`, `read_file`, `write_file`, `edit_file`, `web_fetch`, `web_search`) a short `detail`: the command, path, address or query |
| `code` | `code` |
| `check` | `ok`, `stats` or `error` |
| `preview` | `image` (base64 PNG) |
| `done` | `design_id`, `version`, `title`, `code`, `summary`, `stats`, `params`, `totals`, `resumed` (whether it continued the design's saved agent session), `kind` (`scad`, or `mesh` when the agent saved a model file; `code` is then empty), `files`, `license_note` |
| `error` | `message`, `totals`; `kind` is `reference` when the request was refused before running because of its reference file (a picture for a model without vision, or a missing file) |

The stream sends an empty line every 20 seconds while nothing else happens (for example while a question waits), so proxies don't close it. Skip empty lines.

Requests made with `POST /api/generate` can ask questions and take messages. Those made through MCP `generate_design` can't.

### `POST /api/runs/{run_id}/answer`

Answers the question a running request is waiting on. Body: `question_id` and `answers`, one entry per question, each a string or a list of strings (for `multi_select` questions, or your own typed answer). Returns 409 when the run has ended or the question is no longer waiting.

### `POST /api/runs/{run_id}/message`

Sends the agent a message while the request runs. Body: `text` (up to 4,000 characters). The agent sees it with its next step. Returns 409 when the run has ended or can't take messages.

### `POST /api/references`

Uploads a reference file for a request. Send the file as the raw request body and its name in `name`, which sets its type: a picture (`.png`, `.jpg`, `.jpeg`, `.webp`), `.stl`, `.3mf`, `.scad`, or G-code (`.gcode`, `.gco`, `.g`).

```bash
curl http://localhost:8080/api/references?name=bracket.stl   -H "Authorization: Bearer $TOKEN" --data-binary @bracket.stl
```

Returns `id`, `name`, `kind` (`image`, `mesh`, `scad` or `gcode`), `kind_label`, `summary` and `image_url` (the picture or render the agent sees, or `null`). Pass `id` as `reference` to `POST /api/generate`. Errors: 415 for an unsupported type, 413 when too large, 422 when the file cannot be read.

`GET /api/references/{id}/image` returns that picture as PNG.

## Rendering (no AI)

| Method and path | Description |
| --- | --- |
| `POST /api/render` | Body `{code, params?, format?: "stl"\|"3mf"\|"png", view?}`. Returns `{url, stats, warnings}` |
| `GET /api/cache/{file}` | Download a rendered file |
| `POST /api/parameters` | Body `{code}`. Returns the Customizer parameters |

## Library

| Method and path | Description |
| --- | --- |
| `GET /api/designs` | Search designs. `q` is free text plus optional qualifiers (see [search syntax](using-studio.md#library-and-search)). Filters: `tags` (comma-separated, all required), `provider`, `model`, `source`, `printer`, `min_size`, `max_size` (largest dimension in mm), `after`, `before` (`YYYY-MM-DD`), `sort` (`relevance`, `updated`, `created`, `title`, `largest`, `smallest`), `limit`. Each design includes `tags`; who made its current version (`origin`: `agent`, `manual` or `mcp`, plus `provider`, `model` and, for MCP saves, `client`); `run` with that version's tokens and cost (null when no Buildplate run produced it); and every `models` entry used across its versions |
| `GET /api/designs/facets` | Tags, provider/model pairs, sources and printers present in the library, with design counts |
| `POST /api/designs` | Create from code: `{code, title, tags?}` |
| `GET /api/designs/{id}` | Design with versions (each with `origin`, `provider`, `model`, `client`, `run` usage and `kind`), messages, tags, latest code and parameters. For a version saved as a model file (`kind: "mesh"`), also `files` (each with `role`: `model`, `view` or `recipe`, and a `url`), `view_url` (an STL of every part as placed), `recipe`, `recipe_text`, `attribution` and `license_note` |
| `PATCH /api/designs/{id}` | Rename: `{title}` |
| `DELETE /api/designs/{id}` | Delete with all versions |
| `GET /api/designs/{id}/tags` | The design's tags |
| `PUT /api/designs/{id}/tags` | Replace tags: `{tags: [...]}`. Tags are lowercased, at most 30 per design |
| `POST /api/designs/{id}/tags` | Add tags: `{tags: [...]}` |
| `DELETE /api/designs/{id}/tags/{tag}` | Remove one tag |
| `GET /api/designs/{id}/versions/{v}` | One version, with `params`, the saved `param_values`, and for a model-file version the same fields as above |
| `GET /api/designs/{id}/versions/{v}/files/{name}` | A file stored with a model-file version (`model.3mf` or `model.stl`, `view.stl`, `recipe.py`) |
| `PUT /api/designs/{id}/versions/{v}/params` | Save the parameter values tuned in Studio: `{values: {name: value}}`. Names the code doesn't declare are dropped; `{}` clears them |
| `POST /api/designs/{id}/versions` | Save code as a new version: `{code, summary?}` |
| `GET /api/designs/{id}/download?format=stl\|3mf\|scad\|png&version=&params=` | Download; `params` is URL-encoded JSON of overrides. Without it, the version's saved `param_values` are used (except for `scad`). For a model-file version: `3mf` is the stored project, `stl` every part as one mesh, `recipe` (or `scad`) the recipe script |

## Parts inventory

| Method and path | Description |
| --- | --- |
| `GET /api/parts?q=&category=` | Your inventory, with hole sizes, a `low` flag and buy `links` |
| `GET /api/parts/catalog` | `{categories, parts, sources}`: the parts in the enabled catalogs, each with its `source` (`bambu` or `mcmaster`), and which catalogs are on |
| `POST /api/parts/lookup` | Direct entry: `{query}` is a McMaster-Carr part number or link, a Bambu Lab Store product link, a catalog key or a name. Returns `{parts, message}`. McMaster-Carr parts are fetched from its API and cached |
| `POST /api/parts` | Add a part: `{catalog_key, quantity}` from a catalog (McMaster-Carr keys are `mcm:<part number>`, after a lookup), `{source: "bambu", source_ref: <Bambu Lab Store product link>, name, category, quantity}`, or custom fields `{name, category, size, type, material, quantity, low_stock, bambu_url, amazon_url, other_url, notes}`. Adding a catalog part you have adds to its quantity. Parts carry `source` (`bambu`, `mcmaster` or `custom`) and `source_ref` (part number or link) |
| `PUT /api/parts/sources/mcmaster` | Save the McMaster-Carr API login after checking it with McMaster-Carr: `{username, password, certificate (base64 .pfx), certificate_password, enabled}`. Secrets left out keep their saved value. Needs a password session or a request from the server itself, like AI connections |
| `DELETE /api/parts/sources/mcmaster` | Forget the McMaster-Carr login and turn it off |
| `PATCH /api/parts/{id}` | Change any of those fields |
| `POST /api/parts/{id}/adjust` | Add to or take from the quantity: `{delta}` |
| `DELETE /api/parts/{id}` | Remove a part |
| `GET /api/parts/export.csv` | The inventory as CSV |
| `POST /api/parts/import` | Merge a CSV: `{csv}`. Returns `{added, updated, errors}` |
| `GET /api/designs/{id}/bom?version=` | The parts a version uses, with `on_hand`, `to_buy`, `status` (`have`, `short`, `buy`) and buy links |
| `POST /api/designs/{id}/versions/{v}/built` | Mark as built: take the version's parts out of the inventory |
| `DELETE /api/designs/{id}/versions/{v}/built` | Undo: put them back |

## Usage

| Method and path | Description |
| --- | --- |
| `GET /api/usage/summary?days=30` | Totals, daily series and per-model breakdown |
| `GET /api/usage/runs?limit=50&offset=0` | Requests, newest first |
| `GET /api/usage/runs/{id}` | One request with per-step usage |
| `GET /api/usage/export.csv` | All requests as CSV |

## Settings and system

| Method and path | Description |
| --- | --- |
| `GET /api/settings` | Settings with secrets masked |
| `PATCH /api/settings` | Partial update. Applied immediately |
| `GET /api/printers/catalog` | The printer catalog: manufacturers and printers with build volume, bed shape and nozzle sizes |
| `POST /api/printers/add` | Add catalog printers as profiles: `{items: [{key, nozzle}], activate?}` |
| `POST /api/printers/active` | Switch the active printer: `{id}` |
| `GET /api/auth-methods` | Every connection method with its field schema (which fields are secret), billing type and runtime |
| `GET /api/connections` | Connections with credentials masked (`{set, hint}`), the default connection, and `editable` (whether this request may change them) |
| `POST /api/connections` | Add a connection: `{method, label?, values: {field: value}, enabled?}`. Needs a password session or a request from the server itself |
| `PATCH /api/connections/{id}` | Change `label`, `enabled` or `values`. A secret given as `""` is cleared; one left out is kept. Same access rule |
| `DELETE /api/connections/{id}` | Remove a connection and its credentials. Same access rule |
| `POST /api/connections/{id}/test` | Test, save and return the model list. For a Claude plan connection, asks Claude Code whether it is signed in. Same access rule |
| `POST /api/connections/{id}/oauth/start` | Start Sign in with OpenRouter for a connection. Returns `{url}` to send the browser to; it comes back to `GET /api/oauth/openrouter/callback`. Same access rule as other connection changes |
| `POST /api/connections/{id}/chatgpt/start` | Start Sign in with ChatGPT for a ChatGPT plan connection. Returns `{url}` to open in a browser. Needs a password session |
| `POST /api/connections/{id}/chatgpt/finish` | `{url}`: the `http://127.0.0.1:1455/auth/callback?...` address the browser landed on after approving. Checks it, saves the sign-in, tests the connection and returns it with `first_time`. Needs a password session |
| `POST /api/connections/{id}/sign-out` | Sign a Claude plan connection out of Claude Code, or forget a ChatGPT plan sign-in. Needs a password session |
| `WS /api/connections/{id}/terminal?action=login\|logout` | Claude Code's own sign-in in a terminal. Needs a password session and a same-origin browser. Frames: `{type: "input"\|"resize"}` in; `{type: "output"\|"error"\|"exit"}` out |
| `GET /api/claude-code` | Whether Claude Code is installed, its pinned version and install progress |
| `POST /api/claude-code/install` | Start installing Claude Code. Needs a password session |
| `POST /api/settings/password` | `{current, new}`; an empty `new` removes the password |
| `POST /api/settings/mcp-token` | Generate a new MCP token (returned once) |
| `DELETE /api/settings/mcp-token` | Remove the MCP token |
| `GET /api/system` | Versions, libraries, storage |
| `GET /api/system/update` | Whether a newer release is on GitHub: `{current, checked, latest, update_available, url}`. `latest` is `null` when the check is off, the build has no release version, or GitHub couldn't be reached; it never returns an error. Cached for 6 hours |
| `POST /api/system/clear-cache` | Delete cached renders |
| `GET /api/health` | Health check (no auth) |

Printer profiles live in settings as `printers` (a list of `{id, name, shape, bed_x, bed_y, bed_z, nozzle, layer_height, clearance, max_overhang, preset?}`) and `active_printer` (an id). A `PATCH` that includes `printers` replaces the whole list. `GET /api/settings` also returns the active profile as `printer`.

Provider IDs: `anthropic`, `openai`, `gemini`, `openrouter`, `ollama`, `openai_compatible`.

Example: switch the default model without touching the UI.

```bash
curl -X PATCH http://localhost:8080/api/settings \
  -H "content-type: application/json" -H "Authorization: Bearer $TOKEN" \
  -d '{"agent": {"provider": "ollama", "model": "qwen2.5-coder:14b"}}'
```
