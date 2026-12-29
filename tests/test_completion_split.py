"""完成态整卡超飞书元素硬上限（300305）时按段落边界拆卡，思考/工具面板保留."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from test_controller import _make_session, _setup_ctrl

from hermes_fry_cards.cardkit.builder import build_complete_card, count_elements_recursive
from hermes_fry_cards.streaming.segment_helper import ELEMENT_THRESHOLD
from hermes_fry_cards.streaming.session import SessionState


def _overflow_session(ctrl, msg_id: str = "msg_overflow"):
    session = _make_session(msg_id)
    session.state = SessionState.STREAMING
    session.card_id = "card_first"
    session.card_msg_id = "msg_card_first"
    ss = session.segment_state
    # 3 轮思考 + 3 组工具（每组 20 步）：完成态统一面板递归节点数越过 200 硬上限
    for g in range(3):
        ss.on_reasoning_delta(f"思考第{g}轮 " * 8)
        for i in range(20):
            session.tool_use.record_start("read", f"g{g}f{i}")
            ss.on_tool_event(len(session.tool_use.build_display_steps()))
    for seg in ss.segments:
        seg.created = True
    ss.on_completion_answer("最终答案")
    ctrl._sessions[msg_id] = session
    return session


def _has_unified_panel(node) -> bool:
    if isinstance(node, dict):
        if node.get("element_id") == "unified_panel":
            return True
        return any(_has_unified_panel(v) for v in node.values())
    if isinstance(node, list):
        return any(_has_unified_panel(v) for v in node)
    return False


@pytest.mark.asyncio
async def test_completion_over_element_limit_splits_cards_and_keeps_panel() -> None:
    ctrl = _setup_ctrl()
    client = ctrl._client
    client.cardkit_create = AsyncMock(return_value="card_second")
    client.reply_card_by_id = AsyncMock(return_value="msg_card_second")
    session = _overflow_session(ctrl)

    before = build_complete_card(
        segments=session.active_segments(),
        all_tool_steps=session.tool_use.build_display_steps(),
    )
    assert count_elements_recursive(before) > ELEMENT_THRESHOLD, "用例要先真的超限"

    assert await ctrl._do_complete_card_inner(session) is True
    assert session.card_id == "card_second"
    assert session.state == SessionState.COMPLETED
    assert client.cardkit_create.await_count == 1

    old_updates = [c for c in client.cardkit_update.await_args_list if c.args[0] == "card_first"]
    new_updates = [c for c in client.cardkit_update.await_args_list if c.args[0] == "card_second"]
    assert old_updates, "旧卡要封成前一段的成品卡"
    assert new_updates, "新卡要收尾"
    for call in old_updates + new_updates:
        card = call.args[1]
        assert count_elements_recursive(card) <= ELEMENT_THRESHOLD
        assert _has_unified_panel(card), "思考/工具面板不能被剥掉"


@pytest.mark.asyncio
async def test_single_oversize_segment_falls_back_without_infinite_split() -> None:
    """单段本身就超限时拆不动，不拆卡，走既有兜底（不报错、不丢卡）。"""
    ctrl = _setup_ctrl()
    client = ctrl._client
    session = _make_session("msg_one")
    session.state = SessionState.STREAMING
    session.card_id = "card_only"
    session.card_msg_id = "msg_card_only"
    session.segment_state.on_answer_delta("# 大表格\n\n" + "| a | b |\n|---|---|\n" + "| x | y |\n" * 120)
    for seg in session.segment_state.segments:
        seg.created = True
    ctrl._sessions["msg_one"] = session

    assert await ctrl._split_completion_overflow(
        session, all_tool_steps=session.tool_use.build_display_steps(),
    ) is False
    assert session.card_id == "card_only"
    assert client.cardkit_create.await_count == 0
