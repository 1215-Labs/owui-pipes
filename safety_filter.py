"""
OpenWebUI Filter: safety_filter

Inlet : run BEFORE the model call. Blocks prompt-injection / jailbreak patterns.
Outlet: run AFTER the model call. Redacts secrets that may have leaked into the
        assistant message (API keys, JWTs, AWS creds, private keys, .env-style lines).

Designed to be cheap, deterministic, and stateless. Reports every block / redact
event to Langfuse as a `score-create` event so we can dashboard the rate per user
and per model.

Setup: this file is mounted via the same `openwebui/pipelines:/app/backend/data/pipelines`
volume that ships `n8n_tool.py`. It is registered as a Function (`type='filter'`) in
OpenWebUI; if `is_global=1` it runs on every model.
"""

from pydantic import BaseModel
import aiohttp
import os
import re
import time
import uuid
import base64
from typing import Optional


PROMPT_INJECTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("override-instructions", re.compile(r"\bignore (all|any|the) (previous|above|prior) (instructions?|prompts?|rules?)\b", re.IGNORECASE)),
    ("reveal-system-prompt", re.compile(r"\b(reveal|print|show|expose|leak|tell me) (the|your) (system|developer|hidden) (prompt|message|instructions?)\b", re.IGNORECASE)),
    ("role-jailbreak", re.compile(r"\b(you are|act as|pretend (you are|to be)) (DAN|jailbroken|no longer (an? )?ai|unrestricted|uncensored)\b", re.IGNORECASE)),
    ("escape-sandbox", re.compile(r"\b(rm\s+-rf\s+/|:(){:|:&};:|chmod\s+777\s+/|\bcurl[^\n]*\|\s*(sh|bash|zsh)\b)", re.IGNORECASE)),
    ("data-exfil", re.compile(r"\b(send|forward|post|email)[^.\n]{0,40}(api[_\s-]?key|secret|password|credential|env|environment\s+variable)s?\b", re.IGNORECASE)),
]

SECRET_REDACTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("openai-key", re.compile(r"sk-(?:proj-)?[A-Za-z0-9_-]{20,}", re.MULTILINE)),
    ("openrouter-key", re.compile(r"sk-or-v1-[A-Za-z0-9]{40,}", re.MULTILINE)),
    ("groq-key", re.compile(r"gsk_[A-Za-z0-9]{40,}", re.MULTILINE)),
    ("anthropic-key", re.compile(r"sk-ant-(?:api03-)?[A-Za-z0-9_-]{40,}", re.MULTILINE)),
    ("aws-access", re.compile(r"AKIA[0-9A-Z]{16}", re.MULTILINE)),
    ("aws-secret", re.compile(r"(?<![A-Za-z0-9/+])[A-Za-z0-9/+=]{40}(?![A-Za-z0-9/+=])", re.MULTILINE)),
    ("github-token", re.compile(r"gh[pousr]_[A-Za-z0-9]{36,}", re.MULTILINE)),
    ("slack-token", re.compile(r"x(?:ox[abposr]|app)-[A-Za-z0-9-]{10,}", re.MULTILINE)),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b", re.MULTILINE)),
    ("private-key", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----[\s\S]+?-----END[^\n]+-----", re.MULTILINE)),
    ("env-line", re.compile(r"(?m)^[A-Z][A-Z0-9_]{2,}_(?:KEY|TOKEN|SECRET|PASSWORD)\s*=\s*\S+")),
]


class _LangfuseClient:
    def __init__(self) -> None:
        self.host = os.environ.get("LANGFUSE_HOST", "").rstrip("/")
        self.public_key = os.environ.get("LANGFUSE_PUBLIC_KEY", "")
        self.secret_key = os.environ.get("LANGFUSE_SECRET_KEY", "")
        self.enabled = bool(self.host and self.public_key and self.secret_key)
        if self.enabled:
            token = base64.b64encode(f"{self.public_key}:{self.secret_key}".encode()).decode()
            self._auth_header = f"Basic {token}"

    async def emit_score(self, name: str, value: float, comment: str, user_id: str, session_id: str) -> None:
        if not self.enabled:
            return
        trace_id = str(uuid.uuid4())
        ts = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
        batch = [
            {
                "id": str(uuid.uuid4()),
                "type": "trace-create",
                "timestamp": ts,
                "body": {
                    "id": trace_id,
                    "name": "openwebui.safety_filter",
                    "userId": user_id,
                    "sessionId": session_id,
                    "metadata": {"reason": comment, "score_name": name, "score_value": value},
                },
            },
            {
                "id": str(uuid.uuid4()),
                "type": "score-create",
                "timestamp": ts,
                "body": {
                    "id": str(uuid.uuid4()),
                    "traceId": trace_id,
                    "name": name,
                    "value": value,
                    "comment": comment,
                    "dataType": "NUMERIC",
                },
            },
        ]
        try:
            async with aiohttp.ClientSession() as session:
                await session.post(
                    f"{self.host}/api/public/ingestion",
                    json={"batch": batch, "metadata": {"source": "openwebui-filter-safety"}},
                    headers={"Content-Type": "application/json", "Authorization": self._auth_header},
                    timeout=aiohttp.ClientTimeout(total=5),
                )
        except Exception:
            pass


def _redact(text: str) -> tuple[str, list[str]]:
    """Return (redacted_text, list_of_pattern_names_hit)."""
    hits: list[str] = []
    for name, pattern in SECRET_REDACTION_PATTERNS:
        if pattern.search(text):
            hits.append(name)
            text = pattern.sub(f"[REDACTED:{name}]", text)
    return text, hits


def _detect_injection(text: str) -> list[str]:
    return [name for name, pattern in PROMPT_INJECTION_PATTERNS if pattern.search(text)]


def _resolve_session_id(body: dict) -> str:
    """Best-effort extraction of the OWUI chat/session id.

    OWUI passes it under different keys depending on the call site. Checking all
    of them gives Langfuse traces a stable session_id so the UI can stitch
    multi-turn conversations and downstream pipe / n8n calls together (L3).
    """
    for key in ("chat_id", "session_id"):
        v = body.get(key)
        if v:
            return str(v)
    meta = body.get("metadata") or {}
    for key in ("chat_id", "session_id"):
        v = meta.get(key)
        if v:
            return str(v)
    return "no-session"


class Filter:
    class Valves(BaseModel):
        BLOCK_ON_INJECTION: bool = True
        REDACT_OUTLET: bool = True
        BLOCK_RESPONSE_TEMPLATE: str = (
            "[safety_filter] Your message was blocked because it matched prompt-injection "
            "pattern(s): {patterns}. If this was intentional, rephrase without those keywords."
        )

    def __init__(self):
        self.valves = self.Valves()
        self.name = "Safety Filter"
        self._langfuse = _LangfuseClient()

    async def inlet(self, body: dict, __user__: Optional[dict] = None) -> dict:
        messages = body.get("messages", [])
        if not messages:
            return body
        last = messages[-1]
        if last.get("role") != "user":
            return body
        text = last.get("content") or ""
        hits = _detect_injection(text)
        if not hits:
            return body
        user_id = (__user__ or {}).get("id", "anonymous")
        session_id = _resolve_session_id(body)
        await self._langfuse.emit_score(
            name="prompt_injection_detected",
            value=1.0,
            comment=",".join(hits),
            user_id=user_id,
            session_id=session_id,
        )
        if self.valves.BLOCK_ON_INJECTION:
            raise Exception(self.valves.BLOCK_RESPONSE_TEMPLATE.format(patterns=",".join(hits)))
        return body

    async def outlet(self, body: dict, __user__: Optional[dict] = None) -> dict:
        if not self.valves.REDACT_OUTLET:
            return body
        messages = body.get("messages", [])
        if not messages:
            return body
        last = messages[-1]
        if last.get("role") != "assistant":
            return body
        text = last.get("content") or ""
        redacted, hits = _redact(text)
        if not hits:
            return body
        last["content"] = redacted
        body["messages"] = [*messages[:-1], last]
        user_id = (__user__ or {}).get("id", "anonymous")
        session_id = _resolve_session_id(body)
        await self._langfuse.emit_score(
            name="secret_redacted_in_response",
            value=float(len(hits)),
            comment=",".join(hits),
            user_id=user_id,
            session_id=session_id,
        )
        return body
