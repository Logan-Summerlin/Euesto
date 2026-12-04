"""Context compaction in the agent loop: where it triggers, what it keeps, how it fails."""

from __future__ import annotations

import json

from server.agent import compaction as compaction_module
from server.agent.compaction import recent_exchanges
from server.agent.context import estimate_message_tokens
from server.agent.prompts import agent_prompt
from server.openrouter.errors import ProviderError
from tests.unit.gateway.agent_fakes import (
    FeedbackExecutor,
    ScriptedExecutor,
    call,
    final_turn,
    kinds,
    make_request,
    of_kind,
    run,
    tools_turn,
)


def test_compaction_happens_only_at_the_high_water_mark_and_keeps_tool_pairs(
    monkeypatch,
) -> None:
    # A 32,000-token window with the growth reserve suppressed holds 16,000 tokens once the
    # 16,000-token output cap is set aside, so the capacity bound sets the mark: the request
    # asks for 16,000 and the trigger is one summary request below it, 15,000. Each read adds
    # about 1,550 estimated prompt tokens, and the eighth check compacts.
    monkeypatch.setattr(compaction_module, "TURN_GROWTH_RESERVE_TOKENS", 0)
    turns = [tools_turn(call(f"r{index}", "read", {"path": f"f{index}"})) for index in range(8)]
    handoff = final_turn("Objective: finish.\nNext steps: read f9.")
    turns.insert(7, handoff)
    provider, events, saved, _runtime = run(
        monkeypatch,
        [*turns, final_turn()],
        executor=ScriptedExecutor(read_bytes=6_000),
        request=make_request(context_limit_tokens=32_000),
    )
    compactions = of_kind(events, "context.compacted")
    assert len(compactions) == 1 and compactions[0]["method"] == "summary"
    journal = compactions[0]
    assert journal["high_water_tokens"] == 16_000  # the request-derived mark
    assert journal["effective_high_water_tokens"] == 16_000
    assert journal["trigger_tokens"] == 15_000
    assert journal["tokens_before"] >= journal["trigger_tokens"]
    assert journal["tokens_after"] < journal["tokens_before"]
    assert journal["tokens_after"] <= journal["low_water_tokens"] == 5_333
    summary_request = provider.payloads[7]
    assert summary_request["tool_choice"] == "none"
    assert summary_request["max_tokens"] == 2_500
    assert summary_request["messages"][-1]["content"].startswith("COMPACTION REQUEST")
    # The summary request itself is sent below the effective mark.
    assert estimate_message_tokens(summary_request["messages"]) <= 16_000
    after = provider.payloads[8]["messages"]
    assert after[0]["content"] == agent_prompt("agent")
    assert after[1]["content"].startswith("SESSION CONTEXT")
    assert after[2]["content"].startswith("HANDOFF")
    ids = {c["id"] for m in after for c in m.get("tool_calls") or ()}
    assert all(m["tool_call_id"] in ids for m in after if m["role"] == "tool")
    assert "HANDOFF" in json.dumps(saved["snapshot"][1])  # survives pause and resume
    misses = [p["miss_cause"] for kind, p in events if kind == "usage.turn"]
    assert "unexpected" not in misses


def test_a_failed_summary_turn_falls_back_to_deterministic_compaction(monkeypatch) -> None:
    monkeypatch.setattr(compaction_module, "TURN_GROWTH_RESERVE_TOKENS", 0)
    turns = [tools_turn(call(f"r{index}", "read", {"path": f"f{index}"})) for index in range(8)]
    turns.insert(7, ProviderError("provider.agent_error", "context too long", retryable=False))
    _provider, events, _saved, _runtime = run(
        monkeypatch,
        [*turns, final_turn()],
        executor=ScriptedExecutor(read_bytes=6_000),
        request=make_request(context_limit_tokens=32_000),
    )
    compactions = of_kind(events, "context.compacted")
    assert compactions and compactions[0]["method"] == "deterministic"
    assert kinds(events)[-1] == "run.completed"


def test_recent_exchanges_cut_at_a_valid_boundary() -> None:
    history = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "a"}]},
        {"role": "tool", "tool_call_id": "a", "content": "x" * 4_000},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "b"}]},
        {"role": "tool", "tool_call_id": "b", "content": "y" * 400},
    ]
    kept = recent_exchanges(history, 200)
    assert kept[0]["role"] == "assistant" and kept[-1]["tool_call_id"] == "b"


def test_a_saved_threshold_changes_where_an_agent_run_compacts(monkeypatch) -> None:
    # The user's threshold is below the window's own capacity mark, so it binds: the run
    # compacts at the threshold, and the journal records the mark it actually used.
    monkeypatch.setattr(compaction_module, "TURN_GROWTH_RESERVE_TOKENS", 0)
    turns = [tools_turn(call(f"r{index}", "read", {"path": f"f{index}"})) for index in range(3)]
    turns.insert(3, final_turn("Objective: finish.\nNext steps: read f6."))
    _provider, events, _saved, _runtime = run(
        monkeypatch,
        [*turns, final_turn()],
        executor=ScriptedExecutor(read_bytes=6_000),
        request=make_request(context_limit_tokens=32_000, compaction_threshold_tokens=10_000),
    )
    started = of_kind(events, "run.started")
    assert started[0]["compaction_threshold_tokens"] == 10_000
    # The effective mark is journaled once the session layout exists.
    high_water = of_kind(events, "context.high_water")
    assert high_water[0]["requested_tokens"] == 10_000
    assert high_water[0]["effective_tokens"] == 10_000
    assert high_water[0]["binding"] == "requested"
    assert high_water[0]["trigger_tokens"] == 9_000
    compactions = of_kind(events, "context.compacted")
    assert len(compactions) == 1
    assert compactions[0]["high_water_tokens"] == 10_000
    assert compactions[0]["tokens_before"] >= compactions[0]["trigger_tokens"] == 9_000
    assert kinds(events)[-1] == "run.completed"


def test_a_5_percent_threshold_compacts_before_the_next_ordinary_call(monkeypatch) -> None:
    # 5% of a 200k window is 10,000 tokens, below the fixed-context floor once the workspace
    # instructions render into the session prefix, so the run works against the raised mark and
    # journals it. The provider reports the real size of each payload, so a run that waited for
    # the message-only estimate to catch up would show an ordinary call above the mark.
    turns = [
        tools_turn(call(f"r{index}", "read", {"path": f"f{index}"})) for index in range(10)
    ]
    turns.insert(0, final_turn("Objective: finish.\nNext steps: read f9."))
    provider, events, _saved, _runtime = run(
        monkeypatch,
        [*turns, final_turn()],
        executor=ScriptedExecutor(read_bytes=6_000),
        request=make_request(
            context_limit_tokens=160_000,
            compaction_threshold_tokens=10_000,
            workspace_config={"instructions": "x" * 32_000},
        ),
        usage_from_payload=True,
    )
    marks = of_kind(events, "context.high_water")
    assert marks[0]["requested_tokens"] == 10_000
    effective = marks[0]["effective_tokens"]
    trigger = marks[0]["trigger_tokens"]
    assert effective == marks[0]["floor_tokens"] > 10_000  # raised to the fixed-context floor
    assert marks[0]["binding"] == "prefix"
    assert trigger == effective - compaction_module.COMPACTION_REQUEST_RESERVE_TOKENS
    compactions = of_kind(events, "context.compacted")
    assert compactions, kinds(events)
    assert compactions[0]["effective_high_water_tokens"] == effective
    assert compactions[0]["trigger_tokens"] == trigger
    # Every ordinary call stayed at or below the mark, and no `usage.turn` reports a larger
    # prompt before the compaction that follows it.
    prompts = [payload["prompt_tokens"] for kind, payload in events if kind == "usage.turn"]
    assert prompts, kinds(events)
    assert all(tokens <= effective for tokens in prompts), prompts
    first_over = next(
        (index for index, tokens in enumerate(prompts) if tokens > effective), None
    )
    if first_over is not None:
        assert kinds(events).index("context.compacted") < _usage_index(events, first_over)
    # The summary request itself is sent at or below the mark.
    summary = next(payload for payload in provider.payloads if payload["tool_choice"] == "none")
    assert _payload_tokens(summary) <= effective


def test_the_previous_actual_prompt_is_a_lower_bound_for_the_next_check(monkeypatch) -> None:
    # A provider that reports far more prompt tokens than the local estimate must not be ignored:
    # the next check compacts, where the message-only estimate alone would not.
    turns = [
        tools_turn(call("r0", "read", {"path": "a"}), usage={"prompt_tokens": 60_000}),
        final_turn("Objective: finish."),
        tools_turn(call("r1", "read", {"path": "b"})),
        final_turn(),
    ]
    _provider, events, _saved, _runtime = run(
        monkeypatch,
        turns,
        executor=ScriptedExecutor(read_bytes=1_000),
        request=make_request(context_limit_tokens=160_000, compaction_threshold_tokens=50_000),
    )
    compactions = of_kind(events, "context.compacted")
    assert len(compactions) == 1, kinds(events)
    # The local estimate of that prompt was a few thousand tokens; the provider's own count is
    # what triggered the compaction.
    assert compactions[0]["tokens_before"] >= 60_000
    first_prompt = next(payload for kind, payload in events if kind == "usage.turn")
    assert first_prompt["prompt_tokens"] == 60_000
    assert kinds(events).index("context.compacted") < _usage_index(events, 1)


def test_a_window_that_cannot_hold_the_fixed_context_fails_closed(monkeypatch) -> None:
    # A 20,000-token prompt budget cannot hold the output turn and the growth reserve, let alone
    # the fixed prefix: the run names the reason instead of sending an over-limit prompt.
    provider, events, _saved, _runtime = run(
        monkeypatch,
        [final_turn()],
        request=make_request(context_limit_tokens=20_000),
    )
    assert provider.payloads == []  # no provider call was made
    failed = of_kind(events, "run.failed")
    assert failed and failed[0]["code"] == "context.floor_too_large"
    assert "fixed session context does not fit" in failed[0]["message"]
    assert "prompt budget 20,000 tokens" in failed[0]["message"]
    assert not any(kind == "context.high_water" for kind, _payload in events)


def _payload_tokens(payload: dict) -> int:
    schemas = json.dumps(payload["tools"], ensure_ascii=False, separators=(",", ":"))
    return estimate_message_tokens(payload["messages"]) + estimate_message_tokens(
        [{"role": "system", "content": schemas}]
    )


def _usage_index(events, ordinal: int) -> int:
    """The event index of the ``ordinal``-th ``usage.turn`` event."""
    seen = 0
    for index, (kind, _payload) in enumerate(events):
        if kind == "usage.turn":
            if seen == ordinal:
                return index
            seen += 1
    return len(events)


def test_a_fixed_prefix_above_the_requested_mark_compacts_once(monkeypatch) -> None:
    # The workspace instructions render into the session context, so the fixed prefix alone is
    # larger than the 5,000-token request. The run compacts once, learns the floor that keeps
    # it from compacting again immediately, and journals that decision.
    monkeypatch.setattr(compaction_module, "TURN_GROWTH_RESERVE_TOKENS", 0)
    turns = [tools_turn(call(f"r{index}", "read", {"path": f"f{index}"})) for index in range(6)]
    turns.insert(0, final_turn("Objective: finish.\nNext steps: read f2."))
    _provider, events, _saved, _runtime = run(
        monkeypatch,
        [*turns, final_turn()],
        executor=ScriptedExecutor(read_bytes=1_000),
        request=make_request(
            context_limit_tokens=160_000,
            compaction_threshold_tokens=5_000,
            workspace_config={"instructions": "x" * 32_000},
        ),
    )
    compactions = of_kind(events, "context.compacted")
    floors = of_kind(events, "context.compaction_floor")
    assert len(compactions) == 1, compactions
    assert len(floors) == 1, floors
    assert compactions[0]["high_water_tokens"] == 5_000
    assert compactions[0]["effective_high_water_tokens"] > 5_000  # raised to the prefix floor
    assert floors[0]["floor_tokens"] > compactions[0]["effective_high_water_tokens"]
    assert floors[0]["compacted_tokens"] > 0
    assert kinds(events)[-1] == "run.completed"
    # The floor outlives the compaction: the following turns are ordinary model calls.
    summary_calls = [p for p in _provider.payloads if p["tool_choice"] == "none"]
    assert len(summary_calls) == 1


def test_a_large_window_run_compacts_at_the_working_set_and_keeps_going(monkeypatch) -> None:
    # Twenty-four reads at the 32,000-byte read cap put about 154,000 tokens of live context in
    # the window, which crosses the 400k-window request's mark: the profile cap, 150,000. The
    # trigger sits one summary request below it, at 149,000, so the compaction lands on the
    # twentieth check.
    turns = [
        tools_turn(call(f"r{index}", "read", {"path": f"f{index}.py"})) for index in range(24)
    ]
    turns.insert(19, final_turn("HANDOFF\nObjective: finish.\nNext steps: read f99.py."))
    provider, events, _saved, _runtime = run(
        monkeypatch,
        [*turns, final_turn()],
        executor=ScriptedExecutor(read_bytes=32_000),
        request=make_request(context_limit_tokens=320_000),
    )
    inspections = of_kind(events, "context.inspected")
    assert [item["high_water_tokens"] for item in inspections] == [150_000]
    marks = of_kind(events, "context.high_water")
    assert marks[0]["requested_tokens"] == 150_000
    assert marks[0]["effective_tokens"] == 150_000
    assert marks[0]["trigger_tokens"] == 149_000
    compactions = of_kind(events, "context.compacted")
    assert len(compactions) == 1
    journal = compactions[0]
    assert journal["high_water_tokens"] == 150_000
    assert journal["effective_high_water_tokens"] == 150_000
    assert journal["trigger_tokens"] == 149_000
    assert journal["low_water_tokens"] == 50_000
    assert journal["method"] == "summary"
    # The run compacts before the next ordinary call can exceed the mark, not after it.
    assert journal["tokens_before"] >= journal["trigger_tokens"]
    assert journal["low_water_tokens"] >= journal["tokens_after"]
    # The compaction turn is the only extra model call, and the run still finishes normally.
    assert len(provider.payloads) == 26
    assert kinds(events)[-1] == "run.completed"
    resumed = provider.payloads[-1]["messages"]
    assert any(str(item.get("content", "")).startswith("HANDOFF") for item in resumed)


def test_compaction_uses_a_fresh_status_in_the_handoff(monkeypatch) -> None:
    # A 32,000-token window compacts on the eighth check, one summary request below its
    # 16,000-token effective mark.
    monkeypatch.setattr(compaction_module, "TURN_GROWTH_RESERVE_TOKENS", 0)
    executor = FeedbackExecutor(read_bytes=6_000)
    turns = [tools_turn(call(f"r{index}", "read", {"path": f"f{index}"})) for index in range(8)]
    turns.insert(7, final_turn("Objective: finish.\nNext steps: read f6."))
    provider, events, _saved, _runtime = run(
        monkeypatch,
        [*turns, final_turn()],
        executor=executor,
        request=make_request(context_limit_tokens=32_000),
    )
    status_requests = [item for item in executor.requests if item.tool == "status"]
    assert len(status_requests) == 1
    summary = provider.payloads[7]["messages"][-1]["content"]
    assert "COMPACTION REQUEST" in summary
    assert (
        'Fresh staged status (application-generated; use this for "Files touched")' in summary
    )
    assert "1 created" in summary
    after = provider.payloads[8]["messages"]
    handoff = next(item for item in after if str(item.get("content", "")).startswith("HANDOFF"))
    assert "Fresh staged status (application-generated):" in handoff["content"]
    snapshots = of_kind(events, "context.status_snapshot")
    assert snapshots and snapshots[0]["ok"] is True
    assert snapshots[0]["counts"]["created"] == 1
    assert snapshots[0]["bytes"] <= 4_000


def test_a_failed_status_call_does_not_fail_compaction(monkeypatch) -> None:
    monkeypatch.setattr(compaction_module, "TURN_GROWTH_RESERVE_TOKENS", 0)
    executor = FeedbackExecutor(status_ok=False, read_bytes=6_000)
    turns = [tools_turn(call(f"r{index}", "read", {"path": f"f{index}"})) for index in range(8)]
    turns.insert(7, final_turn("Objective: finish."))
    provider, events, _saved, _runtime = run(
        monkeypatch,
        [*turns, final_turn()],
        executor=executor,
        request=make_request(context_limit_tokens=32_000),
    )
    assert "context.status_unavailable" in [kind for kind, _payload in events]
    compactions = of_kind(events, "context.compacted")
    assert compactions and compactions[0]["method"] == "summary"
    assert (
        "status unavailable; run status after compaction"
        in provider.payloads[7]["messages"][-1]["content"]
    )
