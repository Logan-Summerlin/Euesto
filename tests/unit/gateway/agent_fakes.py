"""Scripted fakes for driving the gateway agent loop without a provider or an executor.

``run`` patches the provider call with a ``Provider`` that pops scripted turns and records the
exact request bytes, runs one agent run against a ``ScriptedExecutor``, and returns the
provider, the journaled events, the saved snapshot, and the runtime.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from server.agent import turns as turns_module
from server.agent.context import estimate_message_tokens
from server.agent.runtime import AgentRuntime
from server.openrouter.agent import AgentTurn, agent_payload, serialize_payload
from shared.requests import AgentRunRequest
from shared.tools import ToolResult


class ScriptedExecutor:
    """Answers every tool with a deterministic result; reads return large text on demand."""

    def __init__(self, read_bytes: int = 100, *, file_hash: str = "a" * 64) -> None:
        self.read_bytes = read_bytes
        self.file_hash = file_hash
        self.requests = []

    async def status(self):
        return {
            "workspace_id": "workspace",
            "environment": {
                "workspace_root": ".",
                "limits": {
                    "max_command_seconds": {
                        "requested": None,
                        "configured": 900,
                        "hard_ceiling": 3600,
                        "effective": 900,
                        "source": "constructor",
                    }
                },
                "developer_executables": ["python3", "git"],
            },
        }

    async def workspace_snapshot(self):
        return {
            "agents_md": "Run the fast checks.",
            "snapshot": {
                "file_count": 3,
                "directory_count": 1,
                "languages": [{"name": "Python", "files": 2}],
                "manifests": ["pyproject.toml"],
                "checks": ["python -m pytest"],
                "layout": [{"path": "src", "type": "directory", "files": 2}],
            },
        }

    async def execute(self, request):
        self.requests.append(request)
        if request.tool == "read":
            text = "x" * min(self.read_bytes, int(request.arguments.get("max_bytes") or 10**9))
            return ToolResult(
                request.request_id,
                True,
                output=text,
                data={
                    "path": request.arguments["path"],
                    "sha256": self.file_hash,
                    "size_bytes": self.read_bytes,
                    "content_bytes": len(text),
                    "consumed_bytes": len(text),
                    "start_line": 1,
                    "end_line": 1,
                    "line_count": 1,
                    "byte_offset": 0,
                    "truncated": False,
                },
            )
        if request.tool in {"edit", "write"}:
            return ToolResult(
                request.request_id,
                True,
                output="ok",
                data={
                    "path": request.arguments["path"],
                    "old_sha256": self.file_hash,
                    "new_sha256": "b" * 64,
                    "actual_occurrences": 1,
                    "diff": {
                        "text": "--- a\n+++ a\n@@ -1,2 +1,2 @@\n ctx\n-old\n+new",
                        "added_lines": 1,
                        "removed_lines": 1,
                    },
                    "workspace_status": {"staged": True, "created": [], "modified": ["a"]},
                },
            )
        return ToolResult(request.request_id, True, output="ok", data={})

    async def cancel(self, request_id):
        return None

    async def manifest(self, run_id, approval_id):
        return SimpleNamespace(operations=())


class FeedbackExecutor(ScriptedExecutor):
    """A minimal session context, reads with chosen fields, and an optional status failure."""

    def __init__(
        self, *, read_data: dict | None = None, status_ok: bool = True, read_bytes: int = 20
    ) -> None:
        super().__init__(read_bytes)
        self.read_data = read_data or {}
        self.status_ok = status_ok

    async def status(self):
        return {"workspace_id": "workspace", "environment": {}}

    async def workspace_snapshot(self):
        return {}

    async def execute(self, request):
        self.requests.append(request)
        if request.tool == "read":
            data = {
                "path": request.arguments["path"],
                "sha256": "a" * 64,
                "byte_offset": 0,
                "truncated": False,
                **self.read_data,
            }
            data.setdefault("size_bytes", 100)
            data.setdefault("start_line", 1)
            data.setdefault("end_line", 10)
            data.setdefault("line_count", 10)
            return ToolResult(request.request_id, True, output="x" * self.read_bytes, data=data)
        if request.tool == "status":
            if not self.status_ok:
                return ToolResult(
                    request.request_id,
                    False,
                    output="status unavailable",
                    error_code="io.internal",
                )
            return ToolResult(
                request.request_id,
                True,
                output="status: 1 created, 0 modified, 0 deleted, 0 mode changes (1 total)",
                data={
                    "counts": {
                        "created": 1,
                        "modified": 0,
                        "deleted": 0,
                        "permission_changes": 0,
                    },
                    "total_known": 1,
                    "changes": [{"path": "new.py", "operation": "create"}],
                },
            )
        if request.tool in {"write", "edit"}:
            return ToolResult(
                request.request_id,
                True,
                output="ok",
                data={
                    "path": request.arguments["path"],
                    "mode": request.arguments.get("mode", "replace"),
                    "old_sha256": "a" * 64,
                    "new_sha256": "b" * 64,
                    "size_bytes": 10,
                    "appended_bytes": 0,
                    "workspace_status": {"staged": True, "created": [], "modified": ["a"]},
                },
            )
        return ToolResult(request.request_id, True, output="ok", data={})


class AllowApprovals:
    async def wait(self, *args, **kwargs):
        from shared.permissions import PermissionDecision

        return PermissionDecision.ALLOW_RUN


class Provider:
    """A scripted provider: each call pops the next turn (or raises it) and records the
    exact request bytes the gateway would send.

    With ``usage_from_payload`` it reports the prompt tokens the serialized payload actually
    holds (messages plus tool schemas), so a scenario can check that the loop compacts before a
    real prompt exceeds the mark instead of trusting the fixed fixture count.
    """

    def __init__(self, turns, *, usage_from_payload: bool = False) -> None:
        self.turns = list(turns)
        self.usage_from_payload = usage_from_payload
        self.payloads: list[dict] = []
        self.bodies: list[bytes] = []
        self.on_call = None

    async def __call__(
        self,
        model,
        messages,
        api_key,
        mode,
        provider_preferences=None,
        allowed_tools=None,
        **kwargs,
    ):
        for name in ("idle_timeout", "turn_timeout", "on_delta"):
            kwargs.pop(name, None)
        payload = agent_payload(
            model, messages, mode, provider_preferences, allowed_tools, **kwargs
        )
        self.payloads.append(json.loads(serialize_payload(payload)))
        self.bodies.append(serialize_payload(payload))
        if self.on_call:
            self.on_call(len(self.payloads))
        turn = self.turns.pop(0)
        if isinstance(turn, Exception):
            raise turn
        return self._measured(turn) if self.usage_from_payload else turn

    def _measured(self, turn: AgentTurn) -> AgentTurn:
        payload = self.payloads[-1]
        schemas = json.dumps(payload["tools"], ensure_ascii=False, separators=(",", ":"))
        prompt = estimate_message_tokens(payload["messages"]) + estimate_message_tokens(
            [{"role": "system", "content": schemas}]
        )
        usage = {**turn.usage, "prompt_tokens": prompt, "cached_tokens": prompt // 2}
        return AgentTurn(
            turn.content,
            turn.tool_calls,
            turn.message,
            usage,
            turn.finish_reason,
            turn.provider,
            turn.model,
        )


def call(call_id: str, name: str, arguments: dict) -> dict:
    return raw_call(call_id, name, json.dumps(arguments))


def raw_call(call_id: str, name: str, arguments: str) -> dict:
    """A tool call whose argument text is sent as given, valid JSON or not."""
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def tools_turn(*calls, content: str = "", usage=None, finish_reason=None) -> AgentTurn:
    return AgentTurn(
        content,
        tuple(calls),
        {"role": "assistant", "content": content, "tool_calls": list(calls)},
        usage or {"prompt_tokens": 100, "cached_tokens": 100, "total_tokens": 110},
        finish_reason,
        "Provider-A",
    )


def final_turn(text: str = "done", usage=None) -> AgentTurn:
    return AgentTurn(
        text,
        (),
        {"role": "assistant", "content": text},
        usage or {"prompt_tokens": 100, "total_tokens": 110},
        "stop",
        "Provider-A",
    )


def make_request(**overrides) -> AgentRunRequest:
    values = {
        "model": "openai/test-model",
        "messages": ({"role": "user", "content": "do the task"},),
        "mode": "agent",
        "workspace_id": "workspace",
        "approval_policy": "auto",
        "session_id": "session-1",
        "context_limit_tokens": 400_000,
    }
    values.update(overrides)
    return AgentRunRequest(**values)


def run(
    monkeypatch,
    turns,
    *,
    executor=None,
    request=None,
    runtime=None,
    events=None,
    usage_from_payload=False,
    **run_kwargs,
):
    provider = Provider(turns, usage_from_payload=usage_from_payload)
    monkeypatch.setattr(turns_module, "agent_turn", provider)
    monkeypatch.setattr("server.agent.turns.RETRY_BASE_DELAY", 0.0)
    events = [] if events is None else events
    saved: dict = {}

    async def append(_run_id, event_type, payload):
        events.append((event_type, payload))

    def snapshot_saver(run_id, request_dict, messages, visible, budget, safe):
        saved["snapshot"] = (request_dict, [dict(m) for m in messages], visible, budget, safe)

    runtime = runtime or AgentRuntime(
        executor or ScriptedExecutor(), AllowApprovals(), append, snapshot_saver=snapshot_saver
    )
    runtime.append = append
    runtime.snapshot_saver = snapshot_saver
    asyncio.run(runtime.run("run-1", request or make_request(), "key", **run_kwargs))
    return provider, events, saved, runtime


def kinds(events) -> list[str]:
    return [kind for kind, _payload in events]


def of_kind(events, kind: str) -> list[dict]:
    """The payloads of the journal events of one kind, in order."""
    return [payload for event_kind, payload in events if event_kind == kind]


def tool_contents(payload: dict) -> list[str]:
    return [m["content"] for m in payload["messages"] if m["role"] == "tool"]
