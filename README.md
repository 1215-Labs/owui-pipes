# owui-pipes

Custom OpenWebUI pipelines (filter, pipe, action functions) loaded by Open WebUI from
`/app/backend/data/pipelines` (mounted from this directory).

## Inventory

| File | Type | Description |
| --- | --- | --- |
| `n8n_tool.py` | `pipe` | "n8n Tool Agent" — routes chat messages to an n8n webhook (Tool Router workflow) and returns the response. Emits Langfuse traces. |
| `safety_filter.py` | `filter` | Global safety filter — blocks prompt-injection attempts on inlet, redacts secrets on outlet. Emits Langfuse scores. |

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

Pipelines are loaded into OpenWebUI either:

1. **Direct file mount** (current setup): edit a `.py` here, then either
   - restart `open-webui` to reload, or
   - call `owui_control.upsert_pipeline` via MCP to push the change without restart.
2. **MCP push**: use the `owui-control-mcp` server (sibling project at
   `/root/stack/owui-control-mcp/`) to upsert the file's contents into the OWUI
   `function` table at runtime.

## Tests

Tests cover pure utility functions (regex detectors, redactors). They do not require a
running OWUI/Langfuse stack.

```bash
uv run pytest tests/
```

## CI

GitHub Actions workflow at `.github/workflows/ci.yml` runs `ruff`, `mypy`, and `pytest`
on every push.
