from __future__ import annotations

from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import empty_checkpoint
from pydantic import JsonValue

from awesome_agent.agent import new_agent_state
from awesome_agent.core.citations import Citation
from awesome_agent.core.tools import ToolResult, ToolStatus
from awesome_agent.storage.checkpoints import (
    CheckpointCorrupt,
    LangGraphCheckpointStore,
    sqlite_checkpoint_saver,
)


async def test_sqlite_checkpoint_survives_saver_reopen(tmp_path: Path) -> None:
    database_path = tmp_path / "state" / "checkpoints.db"
    config: RunnableConfig = {
        "configurable": {
            "thread_id": str(uuid4()),
            "checkpoint_ns": "",
        }
    }
    checkpoint = empty_checkpoint()

    async with sqlite_checkpoint_saver(database_path) as saver:
        stored_config = await saver.aput(config, checkpoint, {}, {})

    assert database_path.is_file()

    async with sqlite_checkpoint_saver(database_path) as saver:
        stored = await saver.aget_tuple(stored_config)

    assert stored is not None
    assert stored.checkpoint["id"] == checkpoint["id"]


async def test_inventory_counts_rows_without_decoding_the_live_savers_payloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with sqlite_checkpoint_saver(tmp_path / "checkpoints.db") as saver:
        store = LangGraphCheckpointStore(saver)
        assert await store.checkpoint_turn_ids() == frozenset()
        config: RunnableConfig = {
            "configurable": {"thread_id": "turn_elsewhere", "checkpoint_ns": ""}
        }
        for _ in range(8):
            await saver.aput(config, empty_checkpoint(), {}, {})

        def unexpected_decode(*args: object, **kwargs: object) -> None:
            pytest.fail("inventory must not load graph data")

        with monkeypatch.context() as scoped:
            scoped.setattr(type(saver.serde), "loads_typed", unexpected_decode)
            assert await store.checkpoint_turn_ids() == frozenset({"turn_elsewhere"})

        assert await store.exists("turn_elsewhere")
        await saver.aput(config, empty_checkpoint(), {}, {})
        # Distinct snapshots for one Turn can span several pages.
        assert await store.checkpoint_turn_ids() == frozenset({"turn_elsewhere"})
        await store.delete("turn_elsewhere")
        assert await store.checkpoint_turn_ids() == frozenset()


async def test_inventory_never_skips_a_shared_checkpoint_id_at_a_page_break(
    tmp_path: Path,
) -> None:
    async with sqlite_checkpoint_saver(tmp_path / "checkpoints.db") as saver:
        store = LangGraphCheckpointStore(saver)
        # Two of the equal keys below straddle the strict 'before' cursor.
        checkpoints = [empty_checkpoint() for _ in range(10)]
        checkpoints.sort(key=lambda row: row["id"], reverse=True)
        for i in range(13):
            source = i if i < 8 else (8 if i < 12 else 9)
            await saver.aput(
                {"configurable": {"thread_id": f"turn_{i}", "checkpoint_ns": ""}},
                checkpoints[source],
                {},
                {},
            )
        assert await store.checkpoint_turn_ids() == frozenset(
            f"turn_{i}" for i in range(13)
        )
        # An entire page of identical keys cannot be advanced safely.
        for i in range(13, 18):
            await saver.aput(
                {"configurable": {"thread_id": f"turn_{i}", "checkpoint_ns": ""}},
                checkpoints[8],
                {},
                {},
            )
        assert await store.checkpoint_turn_ids() is None


async def test_checkpoint_store_reads_valid_state_rejects_corrupt_and_deletes(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "checkpoints.db"
    valid_id = "turn_valid"
    corrupt_id = "turn_corrupt"
    public_extra_id = "turn_public_extra"
    valid = empty_checkpoint()
    state = new_agent_state(
        thread_id="thread_1",
        turn_id=valid_id,
        workspace_key="workspace_1",
        provider="deepseek",
        model="deepseek/deepseek-v4-flash",
        thinking_enabled=False,
    )
    citation = Citation(
        id="S1",
        title="Checkpoint source",
        url="https://example.com/source",
    )
    state["tool_results"] = [
        cast(
            dict[str, JsonValue],
            ToolResult(
                call_id="call_1",
                tool_name="read_file",
                status=ToolStatus.SUCCESS,
                content="bounded",
                citations=(citation,),
            ).model_dump(mode="json"),
        )
    ]
    channel_values: dict[str, Any] = dict(state)
    channel_values["branch:to:call_model"] = None
    valid["channel_values"] = channel_values
    corrupt = empty_checkpoint()
    corrupt["channel_values"] = {"unexpected": True}
    public_extra = empty_checkpoint()
    public_extra["channel_values"] = {**state, "unexpected": True}

    async with sqlite_checkpoint_saver(database_path) as saver:
        await saver.aput(
            {"configurable": {"thread_id": valid_id, "checkpoint_ns": ""}},
            valid,
            {},
            {},
        )
        await saver.aput(
            {"configurable": {"thread_id": corrupt_id, "checkpoint_ns": ""}},
            corrupt,
            {},
            {},
        )
        await saver.aput(
            {
                "configurable": {
                    "thread_id": public_extra_id,
                    "checkpoint_ns": "",
                }
            },
            public_extra,
            {},
            {},
        )
        store = LangGraphCheckpointStore(saver)

        restored = await store.latest_state(valid_id)
        assert restored == state
        assert restored is not None
        [restored_result] = restored["tool_results"]
        [restored_citation] = ToolResult.model_validate(restored_result).citations
        assert (
            restored_citation.id,
            restored_citation.title,
            restored_citation.url,
        ) == (citation.id, citation.title, citation.url)
        with pytest.raises(CheckpointCorrupt):
            await store.latest_state(corrupt_id)
        with pytest.raises(CheckpointCorrupt):
            await store.latest_state(public_extra_id)
        await store.delete(valid_id)
        assert await store.exists(valid_id) is False
