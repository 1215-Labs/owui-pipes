# owui-pipes

Custom OpenWebUI pipelines (filter, pipe, action functions) loaded by Open WebUI from
`/app/backend/data/pipelines` (mounted from this directory).

## Inventory

| File | Type | Description |
| --- | --- | --- |
| `n8n_tool.py` | `pipe` | "n8n Tool Agent" — routes chat messages to an n8n webhook (Tool Router workflow, id `7FLyl6D8rCtVe0KZ`) and returns the response. Emits Langfuse traces. |
| `safety_filter.py` | `filter` | Global safety filter — blocks prompt-injection attempts on inlet, redacts secrets on outlet. Emits Langfuse scores. |

### Session correlation (L3)

Both files share the same session-id resolution chain so Langfuse traces stitch
across `safety_filter.inlet → n8n_tool.pipe → n8n Tool Router → safety_filter.outlet`
for a single OWUI conversation:

```
body["chat_id"]
  -> body["session_id"]
  -> body["metadata"]["chat_id"]
  -> body["metadata"]["session_id"]
  -> uuid4()            # n8n_tool only; safety_filter falls back to "no-session"
```

OWUI doesn't always put the chat id on the top-level body — sometimes it's only
under `metadata` — so checking both is what keeps the trace tree intact. In
`safety_filter.py` this lives in `_resolve_session_id()`; `n8n_tool.py` inlines
the same chain when building the forwarded n8n payload.

## Development

This project is managed with [uv](https://github.com/astral-sh/uv).

```bash
uv venv
uv sync --all-groups
uv run pytest
uv run ruff check .
uv run mypy .
```

## Deployment

The blessed path is the **X4 Deploy Pipeline workflow** (n8n, id `XifnQAWiMPACLYki`):
POST the pipe's source to a single webhook and the workflow does static validation
→ staging install → prod install → autonomy logging for you. Full recipe with
curl examples, payload schema, and revert steps lives in
[`/root/stack/docs/deploy-pipeline.md`](../../docs/deploy-pipeline.md).

Minimal shape:

```bash
curl -sS -X POST \
  -H "Authorization: Bearer $N8N_WEBHOOK_BEARER_TOKEN" \
  -H "Content-Type: application/json" \
  -d "$(jq -Rs --arg id my_pipe --arg name 'My Pipe' '{
        id: $id, name: $name, content: ., expected_class: "Pipe",
        requester: "vps-bootstrap", autoApprove: true
      }' < my_pipe.py)" \
  http://127.0.0.1:5678/webhook/90e24be4-f2c1-4d63-9a7a-3d4e1f7c8b9d-deploy-pipeline
```

### Alternative paths (lower-level, use when X4 is down or overkill)

1. **Direct MCP push** — call `owui_control.upsert_pipeline` via mcpo. Skips static
   validation, skips staging smoke, skips autonomy logging. Useful for ad-hoc
   experimentation.
2. **Direct file mount** — edit a `.py` here and restart `open-webui`. OWUI reloads
   functions from the sqlite `function` table on boot; the file mount is read-only
   and only matters on a cold boot with an empty DB. Prefer MCP push over restart.

## Tests

Tests cover pure utility functions (regex detectors, redactors). They do not require a
running OWUI/Langfuse stack.

```bash
uv run pytest tests/
```

## CI

GitHub Actions workflow at `.github/workflows/ci.yml` runs `ruff`, `mypy`, and `pytest`
on every push.
