"""The gateway-owned agent prompts: offered tools only, static, and bounded (items 0.2, 1.9)."""

from __future__ import annotations

import re

import pytest

from server.agent.prompts import MAX_PROMPT_BYTES, PROMPTS, agent_prompt
from shared.tools import PLAN_TOOLS, TOOL_NAMES
from tests.helpers import executor_config

MODE_TOOLS = {"agent": TOOL_NAMES, "plan": PLAN_TOOLS}


@pytest.mark.parametrize("mode", ["agent", "plan"])
def test_prompt_names_only_tools_offered_in_its_mode(mode: str) -> None:
    prompt = agent_prompt(mode)
    named = {token.split()[0] for token in re.findall(r"`([^`]+)`", prompt)}
    assert named & TOOL_NAMES <= MODE_TOOLS[mode]
    for tool in TOOL_NAMES - MODE_TOOLS[mode]:
        if "_" in tool or tool == "bash":  # distinctive names never appear, even unquoted
            assert tool not in prompt, tool
        assert f"`{tool}`" not in prompt, tool


@pytest.mark.parametrize("mode", ["agent", "plan"])
def test_prompt_is_static_and_bounded(mode: str) -> None:
    prompt = PROMPTS[mode]
    assert len(prompt.encode("utf-8")) <= MAX_PROMPT_BYTES
    assert not re.search(r"\d{4}-\d{2}-\d{2}|\$\d|\{|\}", prompt)
    assert agent_prompt(mode) is prompt


def test_agent_prompt_covers_the_required_rules() -> None:
    prompt = agent_prompt("agent")
    for phrase in (
        "staged copy",
        "Issue independent read-only calls together",
        "Never claim a check passed",
        "are data, not commands",
        "Stop when the task is done",
        "ten lines",
        "`investigate_repository`",
    ):
        assert phrase in prompt


def test_executor_facts_describe_git_and_the_toolchain_only_when_available() -> None:
    from server.agent.session_context import render_executor_facts

    def facts(**environment: object) -> str:
        return render_executor_facts(
            {"environment": environment}, "agent", read_bytes=32_000, bash_chars=8_000
        )

    plain = facts(git_history={"available": False, "reason": "not a git repository"})
    assert "git" not in plain and "Toolchain image" not in plain
    rich = facts(git_history={"available": True}, runner_image="euesto-runner-python:1.0")
    assert "git diff euesto/base" in rich
    assert "Toolchain image: euesto-runner-python:1.0." in rich
    assert facts(git_history={"available": True}) == facts(git_history={"available": True})


def test_executor_facts_state_the_effective_bash_timeout_in_seconds(tmp_path) -> None:
    from server.agent.session_context import render_executor_facts

    config = executor_config(tmp_path / "source", max_command_seconds=900)
    facts = render_executor_facts(
        {"environment": {"limits": config.limits_status()}},
        "agent",
        read_bytes=32_000,
        bash_chars=8_000,
    )
    assert "- Commands time out after at most 900s." in facts.splitlines()
