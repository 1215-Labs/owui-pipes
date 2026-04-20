"""
OpenWebUI Pipeline: n8n Tool Agent

Routes chat messages from OpenWebUI to an n8n webhook and returns the result.
This makes n8n's full workflow automation power available as a selectable
"model" in the OpenWebUI chat interface.

Setup:
  1. Deploy this file (already mounted via docker-compose volume).
  2. In OpenWebUI: Admin Panel → Pipelines → n8n Tool Agent → configure Valves:
       N8N_WEBHOOK_URL: http://n8n:5678/webhook/<your-uuid> (intra-cluster) OR
                        https://n8n.{$DOMAIN}/webhook/<your-uuid> (external)
       N8N_BEARER_TOKEN: value of $N8N_WEBHOOK_BEARER_TOKEN
  3. Select "n8n Tool Agent" in the model picker.

Tracing:
  - Each invocation creates one Langfuse trace + one span per HTTP call to n8n.
  - Reads LANGFUSE_HOST / LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY from process env.
  - If keys are missing or the SDK is unavailable, tracing is silently skipped (no
    chat-blocking errors).
"""

from pydantic import BaseModel
import aiohttp
import asyncio
import os
import time
import uuid
import base64
import json
from typing import Optional


class _LangfuseClient:
    """Minimal Langfuse v3 ingestion client. Avoids the heavy SDK so the pipe stays
    importable in the slim OpenWebUI runtime."""

    def __init__(self) -> None:
        self.host = os.environ.get("LANGFUSE_HOST", "").rstrip("/")
        self.public_key = os.environ.get("LANGFUSE_PUBLIC_KEY", "")
        self.secret_key = os.environ.get("LANGFUSE_SECRET_KEY", "")
        self.enabled = bool(self.host and self.public_key and self.secret_key)
        if self.enabled:
            token = base64.b64encode(f"{self.public_key}:{self.secret_key}".encode()).decode()
            self._auth_header = f"Basic {token}"

    async def ingest(self, batch: list[dict]) -> None:
        if not self.enabled or not batch:
            return
        try:
            async with aiohttp.ClientSession() as session:
                await session.post(
                    f"{self.host}/api/public/ingestion",
                    json={"batch": batch, "metadata": {"source": "openwebui-pipe-n8n_tool"}},
                    headers={"Content-Type": "application/json", "Authorization": self._auth_header},
                    timeout=aiohttp.ClientTimeout(total=5),
                )
        except Exception:
            pass


class Pipe:
    class Valves(BaseModel):
        N8N_WEBHOOK_URL: str = ""
        N8N_BEARER_TOKEN: str = ""
        TIMEOUT_SECONDS: int = 60
        RESPONSE_KEY: str = "answer"

    def __init__(self):
        self.valves = self.Valves()
        self.name = "n8n Tool Agent"
        self._langfuse = _LangfuseClient()

    def pipes(self) -> list[dict]:
        return [{"id": "n8n_tool", "name": self.name}]

    async def pipe(self, body: dict, __user__: Optional[dict] = None) -> str:
        if not self.valves.N8N_WEBHOOK_URL:
            return (
                "n8n Tool Agent is not configured. "
                "Set N8N_WEBHOOK_URL in Admin Panel → Pipelines → Valves."
            )

        messages = body.get("messages", [])
        question = messages[-1]["content"] if messages else ""

        headers = {"Content-Type": "application/json"}
        if self.valves.N8N_BEARER_TOKEN:
            headers["Authorization"] = f"Bearer {self.valves.N8N_BEARER_TOKEN}"

        chat_id = (
            body.get("chat_id")
            or body.get("session_id")
            or (body.get("metadata") or {}).get("chat_id")
            or (body.get("metadata") or {}).get("session_id")
            or str(uuid.uuid4())
        )
        user_id = (__user__ or {}).get("id", "anonymous")

        payload = {
            "question": question,
            "model": body.get("model", ""),
            "chatId": chat_id,
            "userId": user_id,
            "messages": messages,
        }

        trace_id = str(uuid.uuid4())
        span_id = str(uuid.uuid4())
        started = time.time()
        started_iso = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(started))

        result_text: str
        status_code: int = 0
        error: Optional[str] = None

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    self.valves.N8N_WEBHOOK_URL,
                    json=payload,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=self.valves.TIMEOUT_SECONDS),
                ) as resp:
                    status_code = resp.status
                    if resp.status == 200:
                        result = await resp.json()
                        if isinstance(result, dict):
                            result_text = result.get(self.valves.RESPONSE_KEY, str(result))
                        else:
                            result_text = str(result)
                    else:
                        text = await resp.text()
                        error = f"HTTP {resp.status}"
                        result_text = f"n8n returned HTTP {resp.status}: {text[:500]}"
        except asyncio.TimeoutError:
            error = "timeout"
            result_text = (
                f"n8n tool timed out after {self.valves.TIMEOUT_SECONDS}s. "
                "The workflow may still be running."
            )
        except aiohttp.ClientConnectorError as e:
            error = f"connect: {e}"
            result_text = f"Cannot reach n8n webhook: {e}. Check N8N_WEBHOOK_URL in Valves."
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
            result_text = f"n8n tool error: {type(e).__name__}: {e}"

        ended_iso = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())

        await self._langfuse.ingest([
            {
                "id": str(uuid.uuid4()),
                "type": "trace-create",
                "timestamp": started_iso,
                "body": {
                    "id": trace_id,
                    "name": "openwebui.n8n_tool",
                    "userId": user_id,
                    "sessionId": chat_id,
                    "input": {"question": question, "messages": messages},
                    "output": {"answer": result_text, "error": error},
                    "metadata": {
                        "model": body.get("model", ""),
                        "webhook_url": self.valves.N8N_WEBHOOK_URL,
                        "status_code": status_code,
                    },
                },
            },
            {
                "id": str(uuid.uuid4()),
                "type": "span-create",
                "timestamp": started_iso,
                "body": {
                    "id": span_id,
                    "traceId": trace_id,
                    "name": "n8n.tool-router-webhook",
                    "startTime": started_iso,
                    "endTime": ended_iso,
                    "input": {"payload": payload},
                    "output": {"answer": result_text},
                    "level": "ERROR" if error else "DEFAULT",
                    "statusMessage": error or "ok",
                    "metadata": {"status_code": status_code},
                },
            },
        ])

        return result_text
