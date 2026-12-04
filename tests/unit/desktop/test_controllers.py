from pathlib import Path
from types import SimpleNamespace

from src.controllers import ContextBudget, ConversationController, GenerationController
from src.desktop.conversations import usage_text
from src.models import ModelOption
from src.storage import Storage


def test_conversation_controller_keeps_branch_and_turn_rules_out_of_the_window(
    tmp_path: Path,
) -> None:
    storage = Storage(tmp_path / "chat.sqlite3")
    controller = ConversationController(storage)
    conversation = controller.create_new(None, [])

    user, retitled = controller.add_user_turn(
        conversation.id, "A useful first question", "model/a"
    )
    assert user.parent_message_id is None and retitled
    assert storage.get_conversation(conversation.id).title == "A useful first question"

    answer = storage.add_message(conversation.id, "assistant", "First", model_id="model/a")
    edited = storage.edit_user_message(user.id or 0, "A revised question")
    storage.add_message(conversation.id, "assistant", "Second", parent_message_id=edited.id)
    assert controller.branch_target(answer.id or 0, 1) is None
    assert controller.branch_target(edited.id or 0, -1) == conversation.id
    storage.close()


def test_generation_controller_persists_compaction_and_assistant_link(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "chat.sqlite3")
    conversation = storage.create_conversation("Chat", "model/a", "System")
    user = storage.add_message(conversation.id, "user", "Question")
    controller = GenerationController(storage)
    controller.begin(conversation.id, user.id, "model/a", "chat")
    controller.start_run("run-1")
    controller.save_event(
        SimpleNamespace(
            run_id="run-1",
            event_id=1,
            type="run.created",
            payload={"mode": "chat"},
            created_at="2026-01-01T00:00:00+00:00",
        )
    )
    assistant_id = controller.save_assistant(
        "Answer", {"prompt_tokens": 3, "completion_tokens": 2, "actual_model": "model/a"}
    )

    [run] = [
        item
        for item in storage.list_generation_runs(conversation.id)
        if item["run_id"] == "run-1"
    ]
    assert run["status"] == "completed"
    assert run["parent_message_id"] == user.id
    assert run["assistant_message_id"] == assistant_id
    assert storage.list_run_events(conversation.id)[0]["run_id"] == "run-1"
    storage.close()


def test_generation_request_preparation_has_one_compaction_boundary(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "chat.sqlite3")
    conversation = storage.create_conversation("Chat", "model/a", "System")
    for text in ("one " * 2_000, "two " * 2_000, "three"):
        storage.add_message(conversation.id, "user", text)
    controller = GenerationController(storage)
    catalog = [ModelOption("model/a", "A", context_length=4_000)]
    prepared = controller.prepare(
        conversation,
        storage.list_messages(conversation.id),
        "model/a",
        catalog,
        ContextBudget.for_model("model/a", catalog, None),
    )
    assert prepared.removed_messages > 0
    assert len(storage.list_compactions(conversation.id)) == 1
    storage.close()


def test_generation_queue_survives_each_new_run(tmp_path: Path) -> None:
    storage = Storage(tmp_path / "chat.sqlite3")
    controller = GenerationController(storage)
    controller.enqueue("first")
    controller.enqueue("second")

    controller.begin("conversation", 1, "model/a", "chat")
    assert controller.next_input().text == "first"  # type: ignore[union-attr]
    controller.begin("conversation", 2, "model/a", "chat")
    assert controller.next_input().text == "second"  # type: ignore[union-attr]
    storage.close()


def test_run_status_and_usage_summary_use_the_same_wording() -> None:
    status = GenerationController.format_usage(
        {"prompt_tokens": 1_000, "completion_tokens": 234, "cached_tokens": 5, "cost": 0.0012},
        cancelled=False,
    )
    summary = usage_text(
        {"input_tokens": 1_000, "output_tokens": 234, "cached_tokens": 5, "cost": 0.0012}
    )

    assert status == "Done · 1,234 tokens · 5 cached (<1% of input) · $0.001200"
    assert summary == "1,234 tokens · 5 cached (<1% of input) · $0.001200"
    # The cache hit rate (plan 1.1) is the cached share of input tokens.
    assert "800 cached (80% of input)" in GenerationController.format_usage(
        {"prompt_tokens": 1_000, "cached_tokens": 800}, cancelled=True
    )


def _budget(catalog: list[ModelOption], share: int | None = None) -> ContextBudget:
    return ContextBudget.for_model("model/a", catalog, share)


def test_preparation_passes_the_saved_threshold_and_bounds_chat_compaction(
    tmp_path: Path,
) -> None:
    storage = Storage(tmp_path / "chat.sqlite3")
    conversation = storage.create_conversation("Chat", "model/a", "System")
    storage.add_message(conversation.id, "user", "Question")
    controller = GenerationController(storage)
    messages = storage.list_messages(conversation.id)
    catalog = [ModelOption("model/a", "A", context_length=1_048_576)]

    automatic = controller.prepare(conversation, messages, "model/a", catalog, _budget(catalog))
    assert automatic.context_limit == 838_860
    assert automatic.compaction_threshold is None  # the gateway's profile cap alone

    chosen = controller.prepare(
        conversation, messages, "model/a", catalog, _budget(catalog, 30)
    )
    assert chosen.context_limit == 838_860
    assert chosen.compaction_threshold == 314_572

    # The 5% end of the range: on a 1M window it is 52,428 tokens, sent as requested.
    low = controller.prepare(conversation, messages, "model/a", catalog, _budget(catalog, 5))
    assert low.context_limit == 838_860
    assert low.compaction_threshold == 52_428

    # A small window's threshold is raised to the protocol floor and never sent below it.
    small = [ModelOption("model/a", "A", context_length=8_000)]
    floored = controller.prepare(conversation, messages, "model/a", small, _budget(small, 5))
    assert floored.compaction_threshold == 4_000
    floored_ten = controller.prepare(
        conversation, messages, "model/a", small, _budget(small, 10)
    )
    assert floored_ten.compaction_threshold == 4_000
    storage.close()
