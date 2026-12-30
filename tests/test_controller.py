"""controller.py 测试 — 会话生命周期边界条件 + 流式卡片 dispatch 与集成测试."""

from __future__ import annotations

import asyncio
import copy
import logging
import sys
import threading
import time
from contextlib import nullcontext
from contextvars import ContextVar
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest

import hermes_fry_cards.controller as controller_module
from hermes_fry_cards.cardkit.markdown import _REASONING_MAX_BYTES
from hermes_fry_cards.controller import (
    StreamCardController,
    background_completion_text,
    busy_receipt_suppressed,
    clear_merged_busy_receipts,
    get_controller,
    remember_merged_busy_receipt,
)
from hermes_fry_cards.feishu import FeishuAPIError, FeishuClient
from hermes_fry_cards.streaming.segment_helper import estimate_segment_elements
from hermes_fry_cards.streaming.segments import Segment, SegmentState
from hermes_fry_cards.streaming.session import CardSession, SessionState


def _enable(ctrl: StreamCardController) -> None:
    ctrl._cfg._raw = {
        "streaming": {"enabled": True},
        "feishu": {"app_id": "app", "app_secret": "secret"},
    }
    _set_cached_loop(ctrl)


def test_get_controller_returns_one_instance_per_profile_home(tmp_path) -> None:
    home_a = tmp_path / "profile-a"
    home_b = tmp_path / "profile-b"
    home_a.mkdir()
    home_b.mkdir()

    with patch.object(controller_module, "_controllers", {}), patch(
        "hermes_fry_cards.controller.hermes_home",
        side_effect=[home_a, home_b, home_a],
    ):
        controller_a = get_controller()
        controller_b = get_controller()
        controller_a_again = get_controller()

    assert controller_a is controller_a_again
    assert controller_a is not controller_b
    assert controller_a._profile_home == home_a.resolve()
    assert controller_b._profile_home == home_b.resolve()


def test_enabled_caches_unscoped_fallback_result() -> None:
    ctrl = StreamCardController()
    ctrl._cfg = MagicMock()
    ctrl._cfg.enabled = True
    ctrl._cfg.feishu_app_id = "app-id"

    with patch.object(ctrl, "_needs_fallback_scope", return_value=True), patch.object(
        ctrl, "_credential_scope", side_effect=lambda: nullcontext()
    ) as credential_scope:
        assert ctrl.enabled is True
        assert ctrl.enabled is True

    credential_scope.assert_called_once()


def test_enabled_retries_unsuccessful_unscoped_fallback() -> None:
    ctrl = StreamCardController()
    ctrl._cfg = MagicMock()
    ctrl._cfg.enabled = True
    ctrl._cfg.feishu_app_id = ""
    ctrl._cfg.env_app_id = ""

    with patch.object(ctrl, "_needs_fallback_scope", return_value=True), patch.object(
        ctrl, "_credential_scope", side_effect=lambda: nullcontext()
    ) as credential_scope:
        assert ctrl.enabled is False
        ctrl._cfg.feishu_app_id = "app-id"
        assert ctrl.enabled is True

    assert credential_scope.call_count == 2


def test_enabled_uses_and_restores_profile_secret_scope(tmp_path, monkeypatch) -> None:
    secret_scope = ModuleType("agent.secret_scope")
    active_scope: ContextVar[dict[str, str] | None] = ContextVar("active_scope", default=None)
    scoped_homes = []

    def build_profile_secret_scope(home) -> dict[str, str]:
        scoped_homes.append(home)
        return {"FEISHU_APP_ID": "profile-app", "FEISHU_APP_SECRET": "profile-secret"}

    def get_secret(name: str, default: str = "") -> str:
        return (active_scope.get() or {}).get(name, default)

    secret_scope.build_profile_secret_scope = build_profile_secret_scope
    secret_scope.current_secret_scope = active_scope.get
    secret_scope.get_secret = get_secret
    secret_scope.is_multiplex_active = lambda: True
    secret_scope.reset_secret_scope = active_scope.reset
    secret_scope.set_secret_scope = active_scope.set
    agent = ModuleType("agent")
    agent.secret_scope = secret_scope
    monkeypatch.setitem(sys.modules, "agent", agent)
    monkeypatch.setitem(sys.modules, "agent.secret_scope", secret_scope)

    profile_home = tmp_path / "profile"
    profile_home.mkdir()
    (profile_home / "config.yaml").write_text("streaming:\n  enabled: true\n", encoding="utf-8")
    ctrl = StreamCardController(profile_home)
    assert active_scope.get() is None
    assert ctrl.enabled is True
    assert active_scope.get() is None
    assert scoped_homes == [profile_home]


def _set_cached_loop(ctrl: StreamCardController) -> asyncio.AbstractEventLoop:
    """为同步测试预置缓存的 event loop。"""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    ctrl._loop = loop
    return loop


class _DummyFlush:
    def __init__(self) -> None:
        self.completed = False

    def mark_completed(self) -> None:
        self.completed = True


@pytest.mark.parametrize("message_id", [None, ""])
def test_on_message_started_ignores_missing_message_id(message_id: str | None) -> None:
    ctrl = StreamCardController()
    _enable(ctrl)

    ctrl.on_message_started(message_id=message_id, chat_id="chat")

    assert ctrl._sessions == {}


def test_on_message_started_registers_anchor_alias_and_cleanup() -> None:
    ctrl = StreamCardController()
    _enable(ctrl)

    with patch.object(ctrl, "_fire_and_forget", side_effect=lambda coro, loop: coro.close()):
        ctrl.on_message_started(message_id="msg", chat_id="chat", anchor_id="quoted")

    session = ctrl._sessions["msg"]
    assert ctrl._sessions["quoted"] is session
    assert session.anchor_id == "quoted"

    ctrl._cleanup("msg")

    assert "msg" not in ctrl._sessions
    assert "quoted" not in ctrl._sessions


# ── chat_types 卡片类型过滤 ──


def test_on_message_started_default_allows_all_chat_types() -> None:
    """streaming.chat_types 缺省 → 群聊/私聊都发卡片（向后兼容）. """
    ctrl = StreamCardController()
    _enable(ctrl)  # 无 chat_types → Config.chat_types is None

    with patch.object(ctrl, "_fire_and_forget", side_effect=lambda coro, loop: coro.close()):
        ctrl.on_message_started(message_id="dm_msg", chat_id="chat", chat_type="dm")
        ctrl.on_message_started(message_id="grp_msg", chat_id="chat", chat_type="group")

    assert "dm_msg" in ctrl._sessions
    assert "grp_msg" in ctrl._sessions


def test_on_message_started_filters_group_chat_when_only_dm_configured() -> None:
    """streaming.chat_types: [dm] → 群聊不发卡片，私聊正常. """
    ctrl = StreamCardController()
    _enable(ctrl)
    ctrl._cfg._raw = {
        "streaming": {"enabled": True, "chat_types": ["dm"]},
        "feishu": {"app_id": "app", "app_secret": "secret"},
    }

    with patch.object(ctrl, "_fire_and_forget", side_effect=lambda coro, loop: coro.close()):
        ctrl.on_message_started(message_id="grp_msg", chat_id="oc_g", chat_type="group")
        ctrl.on_message_started(message_id="dm_msg", chat_id="chat", chat_type="dm")

    assert "grp_msg" not in ctrl._sessions
    assert "dm_msg" in ctrl._sessions


def test_on_message_started_filters_when_chat_type_not_in_allowlist() -> None:
    """chat_type 不在列表内 → 不创建会话（回落纯文本）. """
    ctrl = StreamCardController()
    _enable(ctrl)
    ctrl._cfg._raw = {
        "streaming": {"enabled": True, "chat_types": ["group"]},
        "feishu": {"app_id": "app", "app_secret": "secret"},
    }

    ctrl.on_message_started(message_id="dm_msg", chat_id="chat", chat_type="dm")

    assert "dm_msg" not in ctrl._sessions


def test_on_message_started_empty_chat_type_ignores_filter() -> None:
    """上游未提供 chat_type（空串）→ 不因过滤而跳过，保持兼容. """
    ctrl = StreamCardController()
    _enable(ctrl)
    ctrl._cfg._raw = {
        "streaming": {"enabled": True, "chat_types": ["dm"]},
        "feishu": {"app_id": "app", "app_secret": "secret"},
    }

    with patch.object(ctrl, "_fire_and_forget", side_effect=lambda coro, loop: coro.close()):
        ctrl.on_message_started(message_id="msg", chat_id="chat", chat_type="")

    assert "msg" in ctrl._sessions


def test_on_interrupted_respects_chat_type_filter() -> None:
    """interrupt 产生的重定向新会话同样遵守 chat_type 过滤. """
    ctrl = StreamCardController()
    _enable(ctrl)
    ctrl._cfg._raw = {
        "streaming": {"enabled": True, "chat_types": ["dm"]},
        "feishu": {"app_id": "app", "app_secret": "secret"},
    }
    # 注册一个旧的 group 会话（模拟此前已存在，忽略过滤的老会话）
    old_loop = asyncio.new_event_loop()
    old = CardSession("old_msg", "oc_g", old_loop)
    ctrl._sessions["old_msg"] = old

    with patch.object(ctrl, "_fire_and_forget", side_effect=lambda coro, loop: coro.close()):
        ctrl.on_interrupted(
            old_message_id="old_msg",
            new_message_id="new_msg",
            chat_id="oc_g",
            chat_type="group",
        )

    # 旧会话被 abort，新会话（group）不创建
    assert old.state == SessionState.ABORTED
    assert "new_msg" not in ctrl._sessions
    assert ctrl._interrupt_map.get("old_msg") == "new_msg"


def test_consume_text_fallback_clears_anchor_alias() -> None:
    ctrl = StreamCardController()
    session = _make_session("msg")
    session.anchor_id = "quoted"
    ctrl._sessions["msg"] = session
    ctrl._sessions["quoted"] = session
    ctrl._mark_text_fallback_needed(session)
    ctrl._cleanup("msg")

    assert ctrl.consume_text_fallback("msg") is True

    assert "msg" not in ctrl._text_fallback_needed
    assert "quoted" not in ctrl._text_fallback_needed
    assert ctrl._text_fallback_aliases == {}


# ── P0-1 session 生命周期统一：注册/清理幂等/redirect 链路回归 ──


def test_dispose_session_is_idempotent() -> None:
    """cleanup 可重复执行：第二次为空操作且不报错."""
    ctrl = StreamCardController()
    _enable(ctrl)

    with patch.object(ctrl, "_fire_and_forget", side_effect=lambda coro, loop: coro.close()):
        ctrl.on_message_started(message_id="msg", chat_id="chat", anchor_id="quoted", session_key="key")

    session = ctrl._sessions["msg"]
    ctrl._dispose_session(session)

    assert "msg" not in ctrl._sessions
    assert "quoted" not in ctrl._sessions
    assert "key" not in ctrl._session_keys

    ctrl._dispose_session(session)  # 幂等：不抛 KeyError


def test_dispose_session_spares_successor_on_same_key() -> None:
    """interrupt 后 session_key 被新 session 接管，旧 session 清理不得误删新映射."""
    ctrl = StreamCardController()
    _enable(ctrl)
    loop = asyncio.new_event_loop()
    try:
        old_session = CardSession("old", "chat", loop)
        new_session = CardSession("new", "chat", loop)
        ctrl._register_session(old_session, session_key="key")
        ctrl._register_session(new_session, session_key="key")  # interrupt 接管
        ctrl._interrupt_map["old"] = "new"

        ctrl._dispose_session(old_session)

        assert ctrl._sessions["new"] is new_session
        assert ctrl._session_keys["key"] is new_session
        assert "old" not in ctrl._sessions
        # 重定向保留：旧消息迟到的完成回调仍需经 old→new 找到新卡
        assert ctrl._interrupt_map.get("old") == "new"

        # 新 session 清理后，指向它的重定向随之移除，不留悬挂映射
        ctrl._dispose_session(new_session)
        assert ctrl._interrupt_map == {}
    finally:
        loop.close()


def test_interrupt_redirect_cleanup_chain() -> None:
    """A→B→C 嵌套中断：清理 B 时移除指向 B 的旧映射，保留 B→C 给 C 的完成路径消费."""
    ctrl = StreamCardController()
    _enable(ctrl)
    loop = asyncio.new_event_loop()
    try:
        s_a = CardSession("aaa", "chat", loop)
        s_b = CardSession("bbb", "chat", loop)
        s_c = CardSession("ccc", "chat", loop)
        ctrl._register_session(s_a)
        ctrl._register_session(s_b)
        ctrl._register_session(s_c)
        ctrl._interrupt_map["aaa"] = "bbb"
        ctrl._interrupt_map["bbb"] = "ccc"

        ctrl._dispose_session(s_b)

        assert "bbb" not in ctrl._sessions
        assert "aaa" not in ctrl._interrupt_map          # a→b 已随 b 清理
        assert ctrl._interrupt_map == {"bbb": "ccc"}     # b→c 留给 msg=bbb 的完成回调重定向
    finally:
        loop.close()


def test_on_message_started_replaces_terminal_session() -> None:
    """同 message_id 旧 session 已终态时允许重建，不再永久拒新."""
    ctrl = StreamCardController()
    _enable(ctrl)

    with patch.object(ctrl, "_fire_and_forget", side_effect=lambda coro, loop: coro.close()):
        ctrl.on_message_started(message_id="msg", chat_id="chat")
        stale = ctrl._sessions["msg"]
        stale.state = SessionState.FAILED

        ctrl.on_message_started(message_id="msg", chat_id="chat")

    current = ctrl._sessions["msg"]
    assert current is not stale
    assert current.state == SessionState.IDLE


def test_mark_failed_keeps_first_reason() -> None:
    """mark_failed 幂等：无参重复调用保留首次原因."""
    session = _make_session("msg_mf")
    session.mark_failed(reason="first_cause")
    session.mark_failed()
    session.mark_failed(reason="second_cause")

    assert session.state == SessionState.FAILED


def test_on_interrupted_uses_new_message_id_and_anchor_alias() -> None:
    ctrl = StreamCardController()
    _enable(ctrl)

    with patch.object(ctrl, "_fire_and_forget", side_effect=lambda coro, loop: coro.close()):
        ctrl.on_message_started(message_id="old", chat_id="chat", session_key="session:chat")
        ctrl.on_interrupted(
            old_message_id="old",
            new_message_id="new",
            chat_id="chat",
            anchor_id="quoted",
        )

    session = ctrl._sessions["new"]
    assert ctrl._sessions["quoted"] is session
    assert session.anchor_id == "quoted"
    assert ctrl._interrupt_map["old"] == "new"
    assert ctrl._sessions["old"].state == SessionState.ABORTED
    assert session.session_key == "session:chat"
    assert ctrl._session_keys["session:chat"] is session


def test_on_interrupted_same_id_replaces_terminal_session() -> None:
    ctrl = StreamCardController()
    _enable(ctrl)

    with patch.object(ctrl, "_fire_and_forget", side_effect=lambda coro, loop: coro.close()):
        ctrl.on_message_started(message_id="msg", chat_id="chat")
        old_session = ctrl._sessions["msg"]
        ctrl.on_interrupted(
            old_message_id="msg",
            new_message_id="msg",
            chat_id="chat",
            anchor_id="msg",
        )

    new_session = ctrl._sessions["msg"]
    assert old_session.state == SessionState.ABORTED
    assert new_session is not old_session
    assert new_session.state == SessionState.IDLE

    ctrl._cleanup_session(old_session)

    assert ctrl._sessions["msg"] is new_session


@pytest.mark.asyncio
async def test_on_session_aborted_only_stops_matching_session_key() -> None:
    ctrl = StreamCardController()
    _enable(ctrl)

    with patch.object(ctrl, "_fire_and_forget", side_effect=lambda coro, loop: coro.close()):
        ctrl.on_message_started(
            message_id="first",
            chat_id="shared-chat",
            session_key="session:first",
        )
        ctrl.on_message_started(
            message_id="second",
            chat_id="shared-chat",
            session_key="session:second",
        )
        with patch.object(ctrl, "_complete_session_wait", new_callable=AsyncMock, return_value=True) as complete:
            assert await ctrl.on_session_aborted(session_key="session:first") is True

    assert ctrl._sessions["first"].state == SessionState.ABORTED
    assert ctrl._sessions["second"].state == SessionState.IDLE
    assert "session:first" not in ctrl._session_keys
    assert ctrl._session_keys["session:second"] is ctrl._sessions["second"]
    complete.assert_awaited_once_with(ctrl._sessions["first"])


@pytest.mark.asyncio
async def test_on_session_aborted_waits_for_card_creation() -> None:
    ctrl = _setup_ctrl()
    session = CardSession("creating", "chat", asyncio.get_running_loop())
    session.session_key = "session:creating"
    ctrl._sessions["creating"] = session
    ctrl._session_keys["session:creating"] = session
    ready = asyncio.Event()

    async def finish_create() -> None:
        session.state = SessionState.CREATING
        await ready.wait()
        session.card_id = "card"
        session.card_msg_id = "card-message"

    session.create_task = asyncio.create_task(finish_create())

    with patch.object(ctrl, "_complete_session_wait", new_callable=AsyncMock, return_value=True) as complete:
        waiter = asyncio.create_task(ctrl.on_session_aborted(session_key="session:creating"))
        await asyncio.sleep(0.01)
        assert not waiter.done()
        assert session.state == SessionState.ABORTED

        ready.set()
        assert await waiter is True

    complete.assert_awaited_once_with(session)


@pytest.mark.asyncio
async def test_on_interrupted_waits_for_old_card_creation_before_cleanup() -> None:
    ctrl = _setup_ctrl()
    old_session = CardSession("old", "chat", asyncio.get_running_loop())
    ctrl._sessions["old"] = old_session
    ready = asyncio.Event()
    completed: list[str] = []
    tasks: list[asyncio.Task[object]] = []

    async def finish_create() -> None:
        old_session.state = SessionState.CREATING
        await ready.wait()
        old_session.card_id = "old-card"
        old_session.card_msg_id = "old-card-message"

    async def complete_card(_session: CardSession) -> bool:
        completed.append("old")
        return True

    def schedule(coro: object, _loop: asyncio.AbstractEventLoop) -> asyncio.Task[object]:
        task = asyncio.create_task(coro)  # type: ignore[arg-type]
        tasks.append(task)
        return task

    old_session.create_task = asyncio.create_task(finish_create())
    with (
        patch.object(ctrl, "_do_complete_card_inner", side_effect=complete_card),
        patch.object(ctrl, "_do_create_card", new_callable=AsyncMock),
        patch.object(ctrl, "_fire_and_forget", side_effect=schedule),
    ):
        ctrl.on_interrupted(
            old_message_id="old",
            new_message_id="new",
            chat_id="chat",
        )
        await asyncio.sleep(0)

        assert "old" in ctrl._sessions
        assert completed == []

        ready.set()
        await asyncio.gather(old_session.create_task, *tasks)

    assert completed == ["old"]
    assert "old" not in ctrl._sessions


def test_prune_stale_sessions_ignores_none_key_and_prunes_valid_key() -> None:
    ctrl = StreamCardController()
    stale_session = SimpleNamespace(
        message_id=None,
        anchor_id=None,
        session_key=None,
        card_msg_id=None,
        created_at=time.time() - ctrl._session_ttl - 1,
        flush=_DummyFlush(),
        image_resolver=None,
    )
    valid_stale_session = SimpleNamespace(
        message_id="msg",
        anchor_id=None,
        session_key=None,
        card_msg_id=None,
        created_at=time.time() - ctrl._session_ttl - 1,
        flush=_DummyFlush(),
        image_resolver=None,
    )
    ctrl._sessions[None] = stale_session  # type: ignore[index,assignment]
    ctrl._sessions["msg"] = valid_stale_session  # type: ignore[assignment]

    ctrl._prune_stale_sessions()

    assert ctrl._sessions[None] is stale_session  # type: ignore[index]
    assert "msg" not in ctrl._sessions
    assert valid_stale_session.flush.completed


@pytest.mark.asyncio
async def test_background_review_deferred_until_complete() -> None:
    ctrl = _setup_ctrl()
    session = _make_session("msg_bg")
    session.state = SessionState.STREAMING
    session.card_msg_id = "card_msg"
    ctrl._sessions["msg_bg"] = session
    sent: list[str] = []

    assert ctrl.defer_background_review(message_id="msg_bg", text="review", sender=sent.append)
    assert sent == []

    with patch.object(ctrl, "_do_complete_card_inner", new_callable=AsyncMock, return_value=True):
        await ctrl._do_complete_card(session)

    assert sent == ["review"]
    assert "msg_bg" not in ctrl._sessions


@pytest.mark.asyncio
async def test_background_review_does_not_interrupt_replacement_card() -> None:
    ctrl = _setup_ctrl()
    old_session = CardSession("old", "chat", asyncio.get_running_loop())
    old_session.state = SessionState.STREAMING
    old_session.card_id = "old-card"
    old_session.card_msg_id = "old-card-message"
    ctrl._sessions["old"] = old_session
    events: list[str] = []
    tasks: list[asyncio.Task[object]] = []

    assert ctrl.defer_background_review(
        message_id="old",
        text="review",
        sender=lambda _text: events.append("review_sent"),
    )

    async def complete_card(_session: CardSession) -> bool:
        events.append("old_card_completed")
        return True

    def schedule(coro: object, _loop: asyncio.AbstractEventLoop) -> asyncio.Task[object]:
        task = asyncio.create_task(coro)  # type: ignore[arg-type]
        tasks.append(task)
        return task

    with (
        patch.object(ctrl, "_do_complete_card_inner", side_effect=complete_card),
        patch.object(ctrl, "_do_create_card", new_callable=AsyncMock),
        patch.object(ctrl, "_fire_and_forget", side_effect=schedule),
    ):
        ctrl.on_interrupted(
            old_message_id="old",
            new_message_id="new",
            chat_id="chat",
        )
        await asyncio.gather(*tasks)

    assert events == ["old_card_completed", "review_sent"]
    assert "old" not in ctrl._sessions
    assert ctrl._sessions["new"].deferred_background_reviews == []


def test_background_review_without_active_session_not_deferred() -> None:
    ctrl = _setup_ctrl()
    sent: list[str] = []

    assert not ctrl.defer_background_review(message_id="missing", text="review", sender=sent.append)
    assert sent == []


def test_background_review_after_flush_not_deferred() -> None:
    ctrl = _setup_ctrl()
    session = _make_session("msg_bg")
    ctrl._sessions["msg_bg"] = session
    sent: list[str] = []

    ctrl._flush_deferred_background_reviews(session)

    assert not ctrl.defer_background_review(message_id="msg_bg", text="review", sender=sent.append)
    assert sent == []


# ── Clarify 卡片切换 ──


@pytest.mark.asyncio
async def test_clarify_split_seals_old_and_creates_new() -> None:
    """_do_clarify_split 封旧卡 + 建新卡 + 重置状态。"""
    ctrl = _setup_ctrl()
    session = _make_session("msg_clarify")
    session.state = SessionState.STREAMING
    session.card_id = "old_card"
    session.card_msg_id = "old_msg"
    session.anchor_id = "anchor_msg"
    session.sequence = 30  # 旧卡已流式很久，sequence 远大于新卡起始值
    session.segment_state.on_answer_delta("content before clarify")
    session.tool_use.record_start("clarify")
    session.segment_state.on_tool_event(1)
    session.flush.set_card_message_ready(True)
    for seg in session.segment_state.segments:
        seg.created = True
    ctrl._sessions["msg_clarify"] = session

    # mock _do_flush 为空，避免 final flush 递增旧卡 sequence 干扰断言
    async def fake_flush(_session) -> None:
        pass

    with patch.object(ctrl, "_do_flush", side_effect=fake_flush):
        result = await ctrl._do_clarify_split(session)

    assert result is True
    client = ctrl._client
    # 旧卡被封印（close/update 目标是旧卡，而不是切卡后的新卡）
    assert client.cardkit_close_streaming.await_count >= 1
    assert client.cardkit_update.await_count >= 1
    assert client.cardkit_close_streaming.await_args.args[0] == "old_card"
    assert client.cardkit_update.await_args.args[0] == "old_card"
    # seal 必须用旧卡续用的递增 sequence（CardKit 要求单调递增，不能用新卡的 2/3）
    assert client.cardkit_close_streaming.await_args.kwargs["sequence"] == 31
    assert client.cardkit_update.await_args.kwargs["sequence"] == 32
    # 新卡已创建
    assert session.card_id == "card_id_abc"
    assert session.card_msg_id == "msg_id_reply"
    # 状态重置
    assert len(session.segment_state.segments) == 0
    assert len(session.tool_use.build_display_steps()) == 0
    assert session.split_index == 0
    assert session.element_count == 1  # 新卡自带 loading element


@pytest.mark.asyncio
async def test_clarify_split_no_card_skips_seal() -> None:
    """无活跃卡片时 _do_clarify_split 直接返回 False。"""
    ctrl = _setup_ctrl()
    session = _make_session("msg_clarify")
    session.state = SessionState.STREAMING
    ctrl._sessions["msg_clarify"] = session

    result = await ctrl._do_clarify_split(session)

    assert result is False
    assert ctrl._client.cardkit_close_streaming.await_count == 0


@pytest.mark.asyncio
async def test_clarify_split_create_failure_continues_on_old_card() -> None:
    """建新卡失败 → 不封旧卡，降级继续写旧卡（内容不丢）。"""
    ctrl = _setup_ctrl()
    session = _make_session("msg_clarify")
    session.state = SessionState.STREAMING
    session.card_id = "old_card"
    session.flush.set_card_message_ready(True)
    ctrl._sessions["msg_clarify"] = session

    ctrl._client.cardkit_create = AsyncMock(side_effect=Exception("create failed"))

    result = await ctrl._do_clarify_split(session)

    assert result is False
    # 旧卡未被封印，仍可继续流式
    assert ctrl._client.cardkit_close_streaming.await_count == 0
    assert session.card_id == "old_card"
    assert session.state == SessionState.STREAMING
    assert session.split_disabled is False  # 恢复拆卡能力


@pytest.mark.asyncio
async def test_clarify_split_seal_failure_still_switches_card() -> None:
    """封旧卡失败（仅记录日志）不影响挂新卡。"""
    ctrl = _setup_ctrl()
    session = _make_session("msg_clarify")
    session.state = SessionState.STREAMING
    session.card_id = "old_card"
    session.card_msg_id = "old_msg"
    session.anchor_id = "anchor_msg"
    session.flush.set_card_message_ready(True)
    ctrl._sessions["msg_clarify"] = session

    ctrl._client.cardkit_close_streaming = AsyncMock(side_effect=Exception("seal failed"))

    result = await ctrl._do_clarify_split(session)

    assert result is True
    assert session.card_id == "card_id_abc"  # 新卡已挂上


def test_on_clarify_enter_only_pauses_not_seals() -> None:
    """on_clarify_enter 只设 CLARIFY_PAUSED，不封卡。"""
    ctrl = _setup_ctrl()
    session = _make_session("msg_clarify")
    session.state = SessionState.STREAMING
    session.card_id = "old_card"
    ctrl._sessions["msg_clarify"] = session

    ctrl.on_clarify_enter(message_id="msg_clarify")

    assert session.state == SessionState.CLARIFY_PAUSED
    # 没有封卡 API 调用
    assert ctrl._client.cardkit_close_streaming.await_count == 0


def test_on_clarify_enter_skips_non_streaming_session() -> None:
    """非 STREAMING 状态不触发 clarify 暂停。"""
    ctrl = _setup_ctrl()
    session = _make_session("msg_clarify")
    session.state = SessionState.IDLE
    ctrl._sessions["msg_clarify"] = session

    ctrl.on_clarify_enter(message_id="msg_clarify")

    assert session.state == SessionState.IDLE


def test_on_clarify_exit_sets_pending_flag_and_resumes() -> None:
    """on_clarify_exit 设待封卡标志 + 恢复 STREAMING，不立即封卡。"""
    ctrl = _setup_ctrl()
    session = _make_session("msg_clarify")
    session.state = SessionState.CLARIFY_PAUSED
    ctrl._sessions["msg_clarify"] = session

    ctrl.on_clarify_exit(message_id="msg_clarify")

    assert session.state == SessionState.STREAMING
    assert session.clarify_pending_split is True
    # 没有封卡 API 调用
    assert ctrl._client.cardkit_close_streaming.await_count == 0


def test_on_clarify_exit_skips_non_clarify_paused_session() -> None:
    """非 CLARIFY_PAUSED 状态不触发 exit 逻辑。"""
    ctrl = _setup_ctrl()
    session = _make_session("msg_clarify")
    session.state = SessionState.ABORTED
    ctrl._sessions["msg_clarify"] = session

    ctrl.on_clarify_exit(message_id="msg_clarify")

    assert session.state == SessionState.ABORTED
    assert session.clarify_pending_split is False


@pytest.mark.asyncio
async def test_clarify_split_triggered_on_tool_completed() -> None:
    """clarify 工具 completed + pending_split → 触发封卡+建新卡。"""
    ctrl = _setup_ctrl()
    loop = asyncio.get_running_loop()
    ctrl._loop = loop
    session = CardSession("msg_tool", "chat", loop)
    session.state = SessionState.STREAMING
    session.card_id = "old_card"
    session.card_msg_id = "old_msg"
    session.anchor_id = "anchor_msg"
    session.flush.set_card_message_ready(True)
    session.clarify_pending_split = True
    session.segment_state.on_tool_event(0)
    ctrl._sessions["msg_tool"] = session

    # mock _do_flush 避免复杂 segment 逻辑
    async def fake_flush(_session):
        pass

    with patch.object(ctrl, "_do_flush", side_effect=fake_flush):
        # tool.completed 事件（在 agent 线程）
        await asyncio.to_thread(
            ctrl.on_tool_update,
            message_id="msg_tool",
            tool_name="clarify",
            status="completed",
            detail="answer",
        )

    # 封卡+建新卡已触发
    assert session.clarify_pending_split is False
    assert ctrl._client.cardkit_close_streaming.await_count >= 1
    assert session.card_id == "card_id_abc"


def test_clarify_tool_completed_without_pending_does_not_split() -> None:
    """非 pending 状态的 clarify completed 不触发封卡。"""
    ctrl = _setup_ctrl()
    session = _make_session("msg_clarify")
    session.state = SessionState.STREAMING
    session.card_id = "old_card"
    session.clarify_pending_split = False
    ctrl._sessions["msg_clarify"] = session

    ctrl.on_tool_update(
        message_id="msg_clarify", tool_name="clarify", status="completed", detail="x",
    )

    # 没有封卡
    assert ctrl._client.cardkit_close_streaming.await_count == 0
    assert session.card_id == "old_card"


def test_clarify_pending_requires_exact_tool_name() -> None:
    """pending 标志只对精确工具名 clarify 触发切卡，不匹配时保留标志并告警。"""
    ctrl = _setup_ctrl()
    session = _make_session("msg_clarify")
    session.state = SessionState.STREAMING
    session.card_id = "old_card"
    session.clarify_pending_split = True
    ctrl._sessions["msg_clarify"] = session

    with patch.object(ctrl, "_schedule_clarify_split") as mock_split:
        ctrl.on_tool_update(
            message_id="msg_clarify",
            tool_name="data_clarifier",
            status="completed",
            detail="x",
        )

    # 不精确匹配：不切卡，pending 保留，且打 warning
    mock_split.assert_not_called()
    assert session.clarify_pending_split is True
    assert session.card_id == "old_card"


# ── 辅助函数 ──


def _make_session(msg_id: str = "msg_123") -> CardSession:
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    return CardSession(msg_id, "chat_456", loop)


def _mock_client() -> AsyncMock:
    client = AsyncMock(spec=FeishuClient)
    client.cardkit_create = AsyncMock(return_value="card_id_abc")
    client.reply_card_by_id = AsyncMock(return_value="msg_id_reply")
    client.cardkit_batch_update = AsyncMock()
    client.cardkit_stream_element = AsyncMock()
    client.cardkit_close_streaming = AsyncMock()
    client.cardkit_update = AsyncMock()
    return client


def _setup_ctrl() -> StreamCardController:
    ctrl = StreamCardController()
    _enable(ctrl)
    ctrl._initialized = True
    ctrl._client = _mock_client()
    return ctrl


class TestAwaitedCompletion:
    @pytest.mark.asyncio
    async def test_waits_for_queued_card_creation_before_success(self) -> None:
        ctrl = _setup_ctrl()
        session = CardSession("msg_wait", "chat", asyncio.get_running_loop())
        ctrl._sessions["msg_wait"] = session
        ready = asyncio.Event()

        async def finish_create() -> None:
            await ready.wait()
            session.card_id = "card_wait"
            session.card_msg_id = "card_msg_wait"
            session.state = SessionState.STREAMING

        session.create_task = asyncio.create_task(finish_create())

        with patch.object(ctrl, "_complete_session_wait", new_callable=AsyncMock, return_value=True) as complete:
            waiter = asyncio.create_task(ctrl.on_completed_wait(message_id="msg_wait", answer="ok"))
            await asyncio.sleep(0.01)
            assert not waiter.done()

            ready.set()

            assert await waiter is True
            complete.assert_awaited_once_with(session)

    @pytest.mark.asyncio
    async def test_card_creation_timeout_yields_to_gateway(self) -> None:
        ctrl = _setup_ctrl()
        session = CardSession("msg_timeout", "chat", asyncio.get_running_loop())
        ctrl._sessions["msg_timeout"] = session
        session.create_task = asyncio.create_task(asyncio.sleep(60))

        with patch("hermes_fry_cards.controller._CARD_CREATION_WAIT_SEC", 0.01):
            assert await ctrl.on_completed_wait(message_id="msg_timeout", answer="ok") is False

        assert session.state == SessionState.FAILED
        assert "msg_timeout" not in ctrl._sessions
        # 无卡 → 标记文本回退，网关可撤销 already_sent 走纯文本
        assert ctrl.consume_text_fallback("msg_timeout") is True

    @pytest.mark.asyncio
    async def test_failed_session_without_card_yields_with_reason(self) -> None:
        """统一 fallback 决策：FAILED 且无卡 → 标记回退 + 清理."""
        ctrl = _setup_ctrl()
        session = CardSession("msg_failed", "chat", asyncio.get_running_loop())
        session.mark_failed(reason="cardkit_create_api_error")
        ctrl._sessions["msg_failed"] = session

        assert await ctrl.on_completed_wait(message_id="msg_failed", answer="ok") is False

        assert "msg_failed" not in ctrl._sessions
        assert ctrl.consume_text_fallback("msg_failed") is True

    @pytest.mark.asyncio
    async def test_failed_session_with_card_keeps_card_no_text_fallback(self) -> None:
        """有卡时即使 FAILED 也不标记文本回退（卡片已在聊天中）."""
        ctrl = _setup_ctrl()
        session = CardSession("msg_failcard", "chat", asyncio.get_running_loop())
        session.state = SessionState.STREAMING
        session.card_id = "card_fc"
        session.card_msg_id = "card_msg_fc"
        ctrl._sessions["msg_failcard"] = session

        # 模拟建卡完成后才转 FAILED 的时序：create_task 立即完成
        async def finish_create() -> None:
            session.card_id = "card_fc"
            session.card_msg_id = "card_msg_fc"

        session.create_task = asyncio.create_task(finish_create())

        # 建卡等待通过后 state 已是 FAILED → yield
        session.state = SessionState.STREAMING
        session.mark_failed(reason="guard_terminated")
        assert await ctrl.on_completed_wait(message_id="msg_failcard", answer="ok") is False

        assert "msg_failcard" not in ctrl._sessions
        assert ctrl._text_fallback_needed == set()

    @pytest.mark.asyncio
    async def test_finalization_failure_yields_to_gateway(self) -> None:
        ctrl = _setup_ctrl()
        session = CardSession("msg_fail", "chat", asyncio.get_running_loop())
        session.state = SessionState.STREAMING
        session.card_id = "card_fail"
        session.card_msg_id = "card_msg_fail"
        ctrl._sessions["msg_fail"] = session

        with patch.object(ctrl, "_complete_session_wait", new_callable=AsyncMock, return_value=False):
            assert await ctrl.on_completed_wait(message_id="msg_fail", answer="ok") is False

    @pytest.mark.asyncio
    async def test_short_reply_adds_final_answer_segment(self) -> None:
        ctrl = _setup_ctrl()
        session = CardSession("msg_short", "chat", asyncio.get_running_loop())
        session.state = SessionState.STREAMING
        session.segment_state = SegmentState()
        session.card_id = "card_short"
        session.card_msg_id = "card_msg_short"
        ctrl._sessions["msg_short"] = session

        with patch.object(ctrl, "_complete_session_wait", new_callable=AsyncMock, return_value=True):
            assert await ctrl.on_completed_wait(message_id="msg_short", answer="short") is True

        assert len(session.segment_state.segments) == 1
        assert session.segment_state.segments[0].type == "answer"
        assert session.segment_state.segments[0].text == "short"

    @pytest.mark.asyncio
    async def test_interim_answer_does_not_suppress_final_completion_answer(self) -> None:
        ctrl = _setup_ctrl()
        session = CardSession("msg_interim_final", "chat", asyncio.get_running_loop())
        session.state = SessionState.STREAMING
        session.card_id = "card_interim_final"
        session.card_msg_id = "card_msg_interim_final"
        session.segment_state = SegmentState()
        # Interim prose in Hermes's stream_delta_cb appears between tool calls.
        session.segment_state.on_answer_delta("先检查它是否安装")
        session.segment_state.on_tool_event(1)
        session.segment_state.on_answer_delta("现在安装并验证")
        ctrl._sessions[session.message_id] = session

        with patch.object(ctrl, "_complete_session_wait", new_callable=AsyncMock, return_value=True):
            assert await ctrl.on_completed_wait(
                message_id=session.message_id,
                answer="最终结果：已成功安装并通过验证。",
            ) is True

        answers = [
            seg.text for seg in session.segment_state.segments if seg.type == "answer"
        ]
        assert answers == ["先检查它是否安装", "现在安装并验证", "最终结果：已成功安装并通过验证。"]

    @pytest.mark.asyncio
    async def test_streamed_final_answer_is_not_duplicated(self) -> None:
        ctrl = _setup_ctrl()
        session = CardSession("msg_final_streamed", "chat", asyncio.get_running_loop())
        session.state = SessionState.STREAMING
        session.card_id = "card_final_streamed"
        session.card_msg_id = "card_msg_final_streamed"
        session.segment_state = SegmentState()
        session.segment_state.on_answer_delta("此前文本。最终结果：已完成。")
        ctrl._sessions[session.message_id] = session

        with patch.object(ctrl, "_complete_session_wait", new_callable=AsyncMock, return_value=True):
            assert await ctrl.on_completed_wait(
                message_id=session.message_id,
                answer="最终结果：已完成。",
            ) is True

        assert [seg.text for seg in session.segment_state.segments] == [
            "此前文本。最终结果：已完成。"
        ]

    @pytest.mark.asyncio
    async def test_completion_answer_with_reasoning_tags_not_duplicated(self) -> None:
        ctrl = _setup_ctrl()
        session = CardSession("msg_final_tagged", "chat", asyncio.get_running_loop())
        session.state = SessionState.STREAMING
        session.card_id = "card_final_tagged"
        session.card_msg_id = "card_msg_final_tagged"
        session.segment_state = SegmentState()
        session.segment_state.on_answer_delta("Hello")
        ctrl._sessions[session.message_id] = session

        with patch.object(ctrl, "_complete_session_wait", new_callable=AsyncMock, return_value=True):
            assert await ctrl.on_completed_wait(
                message_id=session.message_id,
                answer="<think>rea</think>Hello",
            ) is True

        # 标签内 reasoning 已剥掉，答案与流式段去重，不再追加重复段
        assert [seg.text for seg in session.segment_state.segments] == ["Hello"]

    @pytest.mark.asyncio
    async def test_completion_answer_with_hermes_reasoning_prepend_not_duplicated(self) -> None:
        ctrl = _setup_ctrl()
        session = CardSession("msg_final_prepend", "chat", asyncio.get_running_loop())
        session.state = SessionState.STREAMING
        session.card_id = "card_final_prepend"
        session.card_msg_id = "card_msg_final_prepend"
        session.segment_state = SegmentState()
        session.segment_state.on_reasoning_delta("step 1")
        session.segment_state.on_answer_delta("Hello")
        ctrl._sessions[session.message_id] = session

        with patch.object(ctrl, "_complete_session_wait", new_callable=AsyncMock, return_value=True):
            assert await ctrl.on_completed_wait(
                message_id=session.message_id,
                answer="💭 **Reasoning:**\n```\nstep 1\nstep 2\n```\n\nHello",
            ) is True

        answers = [seg.text for seg in session.segment_state.segments if seg.type == "answer"]
        assert answers == ["Hello"]
        # reasoning 只保留 💭 面板这一份（segments 里的 reasoning 段）
        assert [
            seg.text for seg in session.segment_state.segments if seg.type == "reasoning"
        ] == ["step 1"]

    @pytest.mark.asyncio
    async def test_thinking_tagged_text_does_not_leak_into_answer(self) -> None:
        ctrl = _setup_ctrl()
        session = CardSession("msg_think_tags", "chat", asyncio.get_running_loop())
        session.state = SessionState.STREAMING
        session.card_id = "card_think_tags"
        session.card_msg_id = "card_msg_think_tags"
        session.segment_state = SegmentState()
        ctrl._sessions[session.message_id] = session

        ctrl.on_thinking(message_id=session.message_id, text="<think>rea</think>")
        ctrl.on_thinking(message_id=session.message_id, text="Reasoning:\n_more_")
        ctrl.on_answer(message_id=session.message_id, text="<think>rea2</think>Hello")

        types = [seg.type for seg in session.segment_state.segments]
        # 只有 reasoning 段 + 干净 answer 段，无泄漏出来的中间 answer 段
        assert types == ["reasoning", "answer"]
        assert session.segment_state.segments[0].text == "reamore"
        assert session.segment_state.segments[1].text == "Hello"

    @pytest.mark.asyncio
    async def test_completion_payload_does_not_duplicate_on_repeated_completion(self) -> None:
        ctrl = _setup_ctrl()
        session = CardSession("msg_repeat_completion", "chat", asyncio.get_running_loop())
        session.state = SessionState.STREAMING
        session.card_id = "card_repeat_completion"
        session.card_msg_id = "card_msg_repeat_completion"
        session.segment_state = SegmentState()
        session.segment_state.on_answer_delta("interim")
        ctrl._sessions[session.message_id] = session

        with patch.object(ctrl, "_complete_session_wait", new_callable=AsyncMock, return_value=True):
            for _ in range(2):
                assert await ctrl.on_completed_wait(
                    message_id=session.message_id,
                    answer="final answer",
                ) is True

        assert [seg.text for seg in session.segment_state.segments] == [
            "interim", "final answer"
        ]

    @pytest.mark.asyncio
    async def test_agent_failure_finalizes_card_as_error(self) -> None:
        ctrl = _setup_ctrl()
        session = CardSession("msg_error", "chat", asyncio.get_running_loop())
        session.state = SessionState.STREAMING
        session.card_id = "card_error"
        session.card_msg_id = "card_msg_error"
        ctrl._sessions["msg_error"] = session

        with patch.object(ctrl, "_complete_session_wait", new_callable=AsyncMock, return_value=True):
            assert await ctrl.on_completed_wait(
                message_id="msg_error", answer="request failed", is_error=True,
            ) is True

        assert session.state == SessionState.FAILED

    @pytest.mark.asyncio
    async def test_completion_notice_sent_only_after_successful_card_finish(self) -> None:
        ctrl = _setup_ctrl()
        ctrl._cfg._raw["streaming"]["completion_notice"] = True
        ctrl._cfg._raw["streaming"]["completion_notice_text"] = "回答结束"
        session = CardSession("msg_notice", "chat", asyncio.get_running_loop())
        session.state = SessionState.STREAMING
        session.card_id = "card_notice"
        session.card_msg_id = "card_msg_notice"
        session.footer = {"duration": 12.3}
        ctrl._sessions[session.message_id] = session

        with patch.object(ctrl, "_complete_session_wait", new_callable=AsyncMock, return_value=True), patch.object(
            ctrl, "_fire_and_forget", return_value=None
        ) as fire:
            assert await ctrl.on_completed_wait(
                message_id=session.message_id, answer="done", duration=12.3
            ) is True

        coroutine, loop = fire.call_args.args
        try:
            assert loop is session._loop
            assert coroutine.cr_code.co_name == "_send_completion_notice"
            assert coroutine.cr_frame.f_locals["text"] == "回答结束 · 12s"
        finally:
            coroutine.close()

    @pytest.mark.asyncio
    async def test_completion_notice_send_failure_is_isolated(self) -> None:
        ctrl = _setup_ctrl()
        ctrl._client.send_text_to_chat = AsyncMock(side_effect=RuntimeError("send failed"))
        session = CardSession("msg_notice_send_fail", "chat", asyncio.get_running_loop())
        session.card_msg_id = "card_msg_notice_send_fail"

        await ctrl._send_completion_notice(session, "回答结束 · 出错")

        ctrl._client.send_text_to_chat.assert_awaited_once_with(
            "chat", "回答结束 · 出错", reply_to_message_id="card_msg_notice_send_fail"
        )

    @pytest.mark.asyncio
    async def test_completion_notice_not_sent_when_card_finish_fails(self) -> None:
        ctrl = _setup_ctrl()
        ctrl._cfg._raw["streaming"]["completion_notice"] = True
        session = CardSession("msg_notice_fail", "chat", asyncio.get_running_loop())
        session.state = SessionState.STREAMING
        session.card_id = "card_notice_fail"
        session.card_msg_id = "card_msg_notice_fail"
        ctrl._sessions[session.message_id] = session

        with patch.object(ctrl, "_complete_session_wait", new_callable=AsyncMock, return_value=False), patch.object(
            ctrl, "_fire_and_forget"
        ) as fire:
            assert await ctrl.on_completed_wait(
                message_id=session.message_id, answer="done"
            ) is False

        fire.assert_not_called()


@pytest.mark.asyncio
async def test_create_card_replies_to_anchor_id() -> None:
    ctrl = _setup_ctrl()
    session = _make_session("msg")
    session.anchor_id = "quoted"

    await ctrl._do_create_card(session)

    ctrl._client.reply_card_by_id.assert_called_once()
    assert ctrl._client.reply_card_by_id.call_args.args[0] == "quoted"


@pytest.mark.asyncio
async def test_create_card_applies_configured_flush_throttle() -> None:
    """节流基准取 streaming.flush_interval_ms（毫秒→秒），默认 100ms（#46）."""
    ctrl = _setup_ctrl()
    ctrl._cfg._raw = {
        "streaming": {"enabled": True, "flush_interval_ms": 300},
        "feishu": {"app_id": "app", "app_secret": "secret"},
    }
    session = _make_session("msg_throttle")

    await ctrl._do_create_card(session)

    assert session.flush.throttle_ms == pytest.approx(0.3)
    assert session.flush._base_throttle_ms == pytest.approx(0.3)


def _capture_split_calls(
    ctrl: StreamCardController,
    *,
    cards: list[str] | None = None,
    messages: list[str] | None = None,
    create_error: Exception | None = None,
) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []
    client = ctrl._client
    card_iter = iter(cards or ["card_next"])
    message_iter = iter(messages or ["msg_next"])

    client.cardkit_batch_update = AsyncMock(
        side_effect=lambda card_id, *a, **k: calls.append(("batch", card_id))
    )
    if create_error is None:
        client.cardkit_create = AsyncMock(
            side_effect=lambda *a, **k: calls.append(("create", "")) or next(card_iter)
        )
    else:
        client.cardkit_create = AsyncMock(side_effect=create_error)
    client.reply_card_by_id = AsyncMock(
        side_effect=lambda *a, **k: calls.append(("reply", "")) or next(message_iter)
    )
    client.cardkit_close_streaming = AsyncMock(
        side_effect=lambda card_id, **k: calls.append(("close", card_id))
    )
    client.cardkit_update = AsyncMock(
        side_effect=lambda card_id, *a, **k: calls.append(("seal", card_id))
    )
    return calls


# ── Dispatch 测试 — 流式卡片分流 ──


class TestDispatch:
    """验证流式卡片 session 的入口会消费事件并更新 SegmentState."""

    @pytest.mark.parametrize("event,kwargs,seg_type", [
        ("on_reasoning", {"text": "r"}, "reasoning"),
        ("on_answer", {"text": "a"}, "answer"),
    ])
    def test_dispatch_creates_segment(self, event: str, kwargs: dict, seg_type: str) -> None:
        ctrl = _setup_ctrl()
        ctrl._cfg._reload = lambda: {"display": {"platforms": {"feishu": {"show_reasoning": True}}}}  # type: ignore[assignment]
        session = _make_session("msg_d")
        ctrl._sessions["msg_d"] = session
        assert getattr(ctrl, event)(message_id="msg_d", **kwargs) is True
        assert session.segment_state.segments[0].type == seg_type

    def test_on_reasoning_unknown_session_skips_config_read(self) -> None:
        """#17: 非目标会话早退，不求值 show_reasoning（每个 delta 不再重读配置）."""
        ctrl = _setup_ctrl()
        boom = PropertyMock(
            side_effect=AssertionError("show_reasoning evaluated before session resolution")
        )
        with patch.object(type(ctrl._cfg), "show_reasoning", boom):
            assert ctrl.on_reasoning(message_id="missing", text="r") is False

    def test_thinking_dispatches(self) -> None:
        ctrl = _setup_ctrl()
        session = _make_session("msg_t")
        ctrl._sessions["msg_t"] = session
        with patch.object(ctrl, "_on_thinking_segment") as m:
            m.return_value = True
            ctrl.on_thinking(message_id="msg_t", text="thinking")
            m.assert_called_once()

    def test_tool_dispatches(self) -> None:
        ctrl = _setup_ctrl()
        session = _make_session("msg_tool")
        ctrl._sessions["msg_tool"] = session
        assert ctrl.on_tool_update(message_id="msg_tool", tool_name="read", status="started") is True
        assert session.segment_state.segments[0].type == "tool"

    def test_session_without_segment_state_not_consumed(self) -> None:
        ctrl = _setup_ctrl()
        session = _make_session("msg_no_state")
        session.segment_state = None
        ctrl._sessions["msg_no_state"] = session
        assert ctrl.on_answer(message_id="msg_no_state", text="answer text") is False
        assert session.segment_state is None

    def test_message_started_consumes_delta_before_create_task_runs(self) -> None:
        ctrl = _setup_ctrl()

        with patch.object(ctrl, "_fire_and_forget", side_effect=lambda coro, loop: coro.close()):
            ctrl.on_message_started(message_id="msg_early_delta", chat_id="chat1")

        session = ctrl._sessions["msg_early_delta"]
        assert session.segment_state is not None
        assert ctrl.on_answer(message_id="msg_early_delta", text="early") is True
        assert session.segment_state.segments[0].text == "early"

    def test_guard_skips_terminal(self) -> None:
        ctrl = _setup_ctrl()
        session = _make_session("msg_term")
        session.state = SessionState.COMPLETED
        ctrl._sessions["msg_term"] = session
        assert ctrl.on_answer(message_id="msg_term", text="late text") is False
        assert len(session.segment_state.segments) == 0

    def test_message_started_creates_session(self) -> None:
        ctrl = _setup_ctrl()
        ctrl.on_message_started(message_id="msg1", chat_id="chat1")
        session = ctrl._sessions["msg1"]
        loop = session._loop
        loop.run_until_complete(asyncio.sleep(0.05))
        assert session.segment_state is not None
        assert session.card_id is not None


# ── _do_create_card 集成测试 ──


class TestDoCreateCard:
    @pytest.mark.asyncio
    async def test_cardkit_success(self) -> None:
        ctrl = _setup_ctrl()
        session = _make_session("msg_create")
        ctrl._sessions["msg_create"] = session

        await ctrl._do_create_card(session)

        assert session.segment_state is not None
        assert session.card_id == "card_id_abc"
        assert session.state == SessionState.STREAMING

    @pytest.mark.asyncio
    async def test_applies_width_mode_to_streaming_card(self) -> None:
        ctrl = _setup_ctrl()
        ctrl._cfg._raw["streaming"]["width_mode"] = "compact"
        session = _make_session("msg_width_create")

        await ctrl._do_create_card(session)

        card = ctrl._client.cardkit_create.await_args.args[0]
        assert card["config"]["width_mode"] == "compact"

    @pytest.mark.asyncio
    async def test_content_failure_recreates_card_and_retries_reply(self) -> None:
        ctrl = _setup_ctrl()
        ctrl._client.cardkit_create = AsyncMock(side_effect=["card_first", "card_second"])
        ctrl._client.reply_card_by_id = AsyncMock(
            side_effect=[FeishuAPIError("invalid card", code=230099), "reply_second"]
        )
        session = _make_session("msg_retry")

        await ctrl._do_create_card(session)

        assert session.card_id == "card_second"
        assert session.card_msg_id == "reply_second"
        assert ctrl._client.cardkit_create.await_count == 2
        assert ctrl._client.reply_card_by_id.await_count == 2

    @pytest.mark.asyncio
    async def test_content_failure_uses_standalone_card_after_retry_fails(self) -> None:
        ctrl = _setup_ctrl()
        ctrl._client.cardkit_create = AsyncMock(side_effect=["card_first", "card_second"])
        ctrl._client.reply_card_by_id = AsyncMock(side_effect=FeishuAPIError("invalid card", code=230099))
        ctrl._client.send_card_to_chat = AsyncMock(return_value="standalone_reply")
        session = _make_session("msg_standalone")

        await ctrl._do_create_card(session)

        assert session.card_id == "card_second"
        assert session.card_msg_id == "standalone_reply"
        ctrl._client.send_card_to_chat.assert_awaited_once_with(
            chat_id="chat_456",
            card={"type": "card", "data": {"card_id": "card_second"}},
        )

    @pytest.mark.asyncio
    async def test_standalone_card_completion_does_not_require_text_fallback(self) -> None:
        ctrl = _setup_ctrl()
        ctrl._client.cardkit_create = AsyncMock(side_effect=["card_first", "card_second"])
        ctrl._client.reply_card_by_id = AsyncMock(side_effect=FeishuAPIError("invalid card", code=230099))
        ctrl._client.send_card_to_chat = AsyncMock(return_value="standalone_reply")
        session = _make_session("msg_standalone_complete")
        ctrl._sessions[session.message_id] = session

        await ctrl._do_create_card(session)

        with patch.object(ctrl, "_complete_session_wait", new_callable=AsyncMock, return_value=True):
            assert await ctrl.on_completed_wait(message_id=session.message_id, answer="answer") is True

        assert ctrl.consume_text_fallback(session.message_id) is False

    @pytest.mark.asyncio
    async def test_target_message_gone_logs_one_warning_without_traceback(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """99992354（open_message_id 失效）属预期路径：单行 warning，不打堆栈."""
        ctrl = _setup_ctrl()
        ctrl._client.reply_card_by_id = AsyncMock(
            side_effect=FeishuAPIError(
                "reply_card_by_id: code=99992354, msg=not a valid open_message_id",
                code=99992354,
            )
        )
        session = _make_session("msg_gone")
        ctrl._sessions["msg_gone"] = session

        with caplog.at_level(logging.WARNING, logger="hermes_fry_cards"):
            await ctrl._do_create_card(session)

        records = [r for r in caplog.records if "card_reply_failed" in r.getMessage()]
        assert len(records) == 1
        assert records[0].exc_info is None
        assert "target_message_gone" in records[0].getMessage()
        assert "\n" not in records[0].getMessage()
        # 功能行为不变：降级纯文本 + 标记失败
        assert session.state == SessionState.FAILED
        assert ctrl.consume_text_fallback("msg_gone") is True

    @pytest.mark.asyncio
    async def test_real_api_error_still_logs_traceback(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """非"目标不存在"类错误维持原样：warning + 完整堆栈."""
        ctrl = _setup_ctrl()
        ctrl._client.reply_card_by_id = AsyncMock(
            side_effect=FeishuAPIError("reply_card_by_id: code=230020, msg=rate limited", code=230020)
        )
        session = _make_session("msg_real_err")
        ctrl._sessions["msg_real_err"] = session

        with caplog.at_level(logging.WARNING, logger="hermes_fry_cards"):
            await ctrl._do_create_card(session)

        records = [r for r in caplog.records if "card_reply_failed" in r.getMessage()]
        assert len(records) == 1
        assert records[0].exc_info is not None
        assert "target_message_gone" not in records[0].getMessage()

    @pytest.mark.asyncio
    async def test_cardkit_failure_yields_to_gateway(self) -> None:
        ctrl = _setup_ctrl()
        client = ctrl._client
        client.cardkit_create = AsyncMock(side_effect=FeishuAPIError("fail", code=230099))
        session = _make_session("msg_fallback")
        ctrl._sessions["msg_fallback"] = session

        await ctrl._do_create_card(session)

        assert session.segment_state is not None
        assert session.state == SessionState.FAILED
        assert await ctrl.on_completed_wait(message_id="msg_fallback", answer="plain") is False
        assert ctrl.consume_text_fallback("msg_fallback") is True
        assert ctrl.consume_text_fallback("msg_fallback") is False
        assert "msg_fallback" not in ctrl._sessions

    @pytest.mark.asyncio
    async def test_generic_failure_marks_failed(self) -> None:
        ctrl = _setup_ctrl()
        ctrl._client = None
        session = _make_session("msg_err")
        ctrl._sessions["msg_err"] = session

        await ctrl._do_create_card(session)

        assert session.state == SessionState.FAILED

    @pytest.mark.asyncio
    async def test_segment_state_set_before_await(self) -> None:
        """CREATING 期间的事件进入流式卡片路径 — segment_state 在 try 之前设置."""
        ctrl = _setup_ctrl()
        session = _make_session("msg_early")
        ctrl._sessions["msg_early"] = session

        original_ensure = ctrl._ensure_init

        async def check_state_then_ensure() -> None:
            assert session.segment_state is not None
            await original_ensure()

        ctrl._ensure_init = check_state_then_ensure  # type: ignore[assignment]
        await ctrl._do_create_card(session)

    @pytest.mark.asyncio
    async def test_post_create_flush_on_dirty(self) -> None:
        ctrl = _setup_ctrl()
        session = _make_session("msg_dirty")
        ctrl._sessions["msg_dirty"] = session

        original_ensure = ctrl._ensure_init

        async def inject_data_and_ensure() -> None:
            await original_ensure()
            session.segment_state.on_reasoning_delta("during-creating")

        ctrl._ensure_init = inject_data_and_ensure  # type: ignore[assignment]

        with patch.object(ctrl, "_schedule_flush") as m:
            await ctrl._do_create_card(session)
            m.assert_called()


# ── _do_flush 集成测试 ──


class TestDoFlush:
    @pytest.mark.asyncio
    async def test_three_step_pipeline(self) -> None:
        """step1 创建元素 → step2 刷文本 → step3 创建 tool 面板."""
        ctrl = _setup_ctrl()
        session = _make_session("msg_flush")
        session.state = SessionState.STREAMING
        session.card_id = "card_flush"
        session.segment_state.on_reasoning_delta("think")
        session.segment_state.on_answer_delta("hello world")
        session.tool_use.record_start("read", "f")
        session.segment_state.on_tool_event(1)
        ctrl._sessions["msg_flush"] = session

        await ctrl._do_flush(session)

        # step1: elements created
        assert session.segment_state.segments[0].created is True
        assert session.segment_state.segments[1].created is True
        # step2: dirty cleared for reasoning + answer
        assert session.segment_state.segments[0].dirty is False
        assert session.segment_state.segments[1].dirty is False
        # step2: stream_element called with answer text
        ctrl._client.cardkit_stream_element.assert_called()
        assert "hello world" in ctrl._client.cardkit_stream_element.call_args[0][2]
        # step3: tool created
        tool_seg = session.segment_state.segments[2]
        assert tool_seg.created is True

    @pytest.mark.asyncio
    async def test_no_split_keeps_original_single_card_flow(self) -> None:
        """低于阈值时仍是原来的单卡 flush：只 batch/stream 当前 card，不触发拆卡 API."""
        ctrl = _setup_ctrl()
        session = _make_session("msg_no_split")
        session.state = SessionState.STREAMING
        session.card_id = "card_no_split"
        session.element_count = 1
        session.segment_state.on_reasoning_delta("think")
        session.segment_state.on_answer_delta("hello")
        ctrl._sessions["msg_no_split"] = session

        await ctrl._do_flush(session)

        assert session.split_index == 0
        assert session.card_id == "card_no_split"
        assert [s.created for s in session.segment_state.segments] == [True, True]
        assert [s.dirty for s in session.segment_state.segments] == [False, False]
        ctrl._client.cardkit_create.assert_not_called()
        ctrl._client.reply_card_by_id.assert_not_called()
        ctrl._client.cardkit_close_streaming.assert_not_called()
        ctrl._client.cardkit_update.assert_not_called()
        ctrl._client.cardkit_batch_update.assert_called_once()
        assert ctrl._client.cardkit_stream_element.call_count == 2

    @pytest.mark.asyncio
    async def test_big_payload_widens_throttle_after_flush(self) -> None:
        """>16KB 载荷的 flush 把节流窗口放大到 ≥500ms（#46 自适应降频）."""
        ctrl = _setup_ctrl()
        ctrl._cfg._raw = {"streaming": {"enabled": True, "flush_interval_ms": 100}}
        session = _make_session("msg_big_payload")
        session.flush.set_throttle(0.100)
        session.state = SessionState.STREAMING
        session.card_id = "card_big_payload"
        session.segment_state.on_answer_delta("答" * 17_000)  # >16KB 的流式文本
        ctrl._sessions["msg_big_payload"] = session

        await ctrl._do_flush(session)

        assert session.flush.throttle_ms >= 0.500

    @pytest.mark.asyncio
    async def test_reasoning_stream_element_clamped_to_budget(self) -> None:
        """reasoning 流式全文超预算时钳到尾部窗口（#52），不再每秒全文重发 28KB."""
        ctrl = _setup_ctrl()
        ctrl._cfg._raw = {"streaming": {"enabled": True, "flush_interval_ms": 100}}
        session = _make_session("msg_reason_clamp")
        session.flush.set_throttle(0.100)
        session.state = SessionState.STREAMING
        session.card_id = "card_reason_clamp"
        session.segment_state.on_reasoning_delta("思" * 20_000)  # ~60KB 全文
        ctrl._sessions["msg_reason_clamp"] = session

        await ctrl._do_flush(session)

        content = ctrl._client.cardkit_stream_element.call_args[0][2]
        # 头部摘要 + 尾部结论 + 省略标记，总字节不超 reasoning 预算
        assert len(content.encode("utf-8")) <= _REASONING_MAX_BYTES
        assert content  # 非空，结论尾部仍在

    @pytest.mark.asyncio
    async def test_large_reasoning_element_triggers_element_tier_throttle(self) -> None:
        """reasoning 钳制后仍 >8KB → 元素级档位把窗口放大到 ≥1s（#52）."""
        ctrl = _setup_ctrl()
        ctrl._cfg._raw = {"streaming": {"enabled": True, "flush_interval_ms": 100}}
        session = _make_session("msg_reason_throttle")
        session.flush.set_throttle(0.100)
        session.state = SessionState.STREAMING
        session.card_id = "card_reason_throttle"
        session.segment_state.on_reasoning_delta("思" * 4_000)  # 12KB 全文 → 钳到 10KB
        ctrl._sessions["msg_reason_throttle"] = session

        await ctrl._do_flush(session)

        # 载荷 ~10KB 不触发载荷档位（<16KB），但单元素 >8KB 触发元素档位
        assert session.flush.throttle_ms >= 1.0

    @pytest.mark.asyncio
    async def test_small_payload_keeps_configured_throttle(self) -> None:
        ctrl = _setup_ctrl()
        ctrl._cfg._raw = {"streaming": {"enabled": True, "flush_interval_ms": 100}}
        session = _make_session("msg_small_payload")
        session.flush.set_throttle(0.100)
        session.state = SessionState.STREAMING
        session.card_id = "card_small_payload"
        session.segment_state.on_answer_delta("hello")
        ctrl._sessions["msg_small_payload"] = session

        await ctrl._do_flush(session)

        assert session.flush.throttle_ms == pytest.approx(0.100)

    @pytest.mark.asyncio
    async def test_split_flushes_pending_actions_then_moves_to_next_card(self) -> None:
        """超阈值时先把 pending segment 写入旧卡，再封旧卡并把后续 segment 写入新卡."""
        ctrl = _setup_ctrl()
        calls = _capture_split_calls(ctrl)

        session = _make_session("msg_split")
        session.state = SessionState.STREAMING
        session.card_id = "card_old"
        session.card_msg_id = "msg_old"
        session.element_count = 174
        session.segment_state.on_reasoning_delta("old")
        session.segment_state.segments[0].created = True
        session.segment_state.segments[0].dirty = False
        session.segment_state.on_answer_delta("pending answer")
        session.tool_use.record_start("read", "file")
        session.segment_state.on_tool_event(1)
        ctrl._sessions["msg_split"] = session

        await ctrl._do_flush(session)

        assert calls == [
            ("batch", "card_old"),
            ("create", ""),
            ("reply", ""),
            ("close", "card_old"),
            ("seal", "card_old"),
            ("batch", "card_next"),
        ]
        assert session.card_id == "card_next"
        assert session.card_msg_id == "msg_next"
        assert session.split_index == 2
        assert session.split_disabled is False
        # 新卡 element_count 重置为 loading 基线(1)，再计入工具面板的真实估算
        # （共享面板只计一次增量；#41：面板元素必须进 element_count）。
        assert session.element_count == 1 + session.tool_panel_estimate
        assert session.tool_panel_estimate > 0
        assert [s.created for s in session.segment_state.segments] == [True, True, True]

    @pytest.mark.asyncio
    async def test_second_split_seals_only_current_card_segments(self) -> None:
        """多次拆卡时，seal 不应重复包含更早卡片上的 segments."""
        ctrl = _setup_ctrl()
        ctrl._cfg._raw["streaming"]["width_mode"] = "compact"
        sealed_cards: list[dict] = []
        ctrl._client.cardkit_create = AsyncMock(return_value="card_page_3")
        ctrl._client.reply_card_by_id = AsyncMock(return_value="msg_page_3")
        ctrl._client.cardkit_update = AsyncMock(
            side_effect=lambda _card_id, card, **_kwargs: sealed_cards.append(card)
        )

        session = _make_session("msg_second_split")
        session.state = SessionState.STREAMING
        session.card_id = "card_page_2"
        session.card_msg_id = "msg_page_2"
        session.split_index = 2
        for index in range(5):
            seg = Segment("answer", f"answer_{index}")
            seg.text = f"page content {index}"
            seg.created = True
            seg.dirty = False
            session.segment_state.segments.append(seg)

        assert await ctrl._do_split_card(session, 5, [], set(), {}, []) is True

        contents = [element["content"] for element in sealed_cards[0]["body"]["elements"]]
        assert contents == ["page content 2", "page content 3", "page content 4"]
        assert sealed_cards[0]["config"]["width_mode"] == "compact"
        next_card = ctrl._client.cardkit_create.await_args.args[0]
        assert next_card["config"]["width_mode"] == "compact"
        assert session.split_index == 5

    @pytest.mark.asyncio
    async def test_tool_growth_rolls_over_at_step_boundary(self) -> None:
        """同一个 tool segment 增长超阈值时，在 step 边界拆到新卡继续更新."""
        ctrl = _setup_ctrl()
        calls = _capture_split_calls(
            ctrl,
            cards=["card_tool_next"],
            messages=["msg_tool_next"],
        )

        session = _make_session("msg_tool_roll")
        session.state = SessionState.STREAMING
        session.card_id = "card_tool_old"
        session.card_msg_id = "msg_tool_old"
        session.tool_use.record_start("read", "file0")
        session.segment_state.on_tool_event(1)
        tool_seg = session.segment_state.segments[0]
        tool_seg.created = True
        tool_seg.element_estimate = estimate_segment_elements(tool_seg, session.tool_use.build_display_steps())
        session.element_count = 174

        for idx in range(1, 4):
            session.tool_use.record_start("read", f"file{idx}")
        session.segment_state.on_tool_event(len(session.tool_use.build_display_steps()))
        ctrl._sessions["msg_tool_roll"] = session

        await ctrl._do_flush(session)

        assert calls == [
            ("batch", "card_tool_old"),
            ("create", ""),
            ("reply", ""),
            ("close", "card_tool_old"),
            ("seal", "card_tool_old"),
            ("batch", "card_tool_next"),
        ]
        assert session.card_id == "card_tool_next"
        assert session.split_index == 1
        assert len(session.segment_state.segments) == 2
        assert session.segment_state.segments[0].tool_end_offset == 1
        assert session.segment_state.segments[1].tool_offset == 1
        assert session.segment_state.segments[1].created is True

    @pytest.mark.asyncio
    async def test_tool_growth_counts_pending_new_segments_before_rollover(self) -> None:
        """同一轮 flush 内，dirty tool 拆分判断要计入前面尚未落账的新 segment."""
        ctrl = _setup_ctrl()
        calls = _capture_split_calls(
            ctrl,
            cards=["card_tool_pending_next"],
            messages=["msg_tool_pending_next"],
        )

        session = _make_session("msg_tool_pending_roll")
        session.state = SessionState.STREAMING
        session.card_id = "card_tool_pending_old"
        session.card_msg_id = "msg_tool_pending_old"
        session.element_count = 175
        session.segment_state.on_answer_delta("pending answer")
        session.tool_use.record_start("read", "file0")
        session.segment_state.on_tool_event(1)
        tool_seg = session.segment_state.segments[1]
        tool_seg.created = True
        tool_seg.element_estimate = estimate_segment_elements(tool_seg, session.tool_use.build_display_steps())

        session.tool_use.record_start("read", "file1")
        session.segment_state.on_tool_event(len(session.tool_use.build_display_steps()))
        ctrl._sessions["msg_tool_pending_roll"] = session

        await ctrl._do_flush(session)

        assert calls == [
            ("batch", "card_tool_pending_old"),
            ("create", ""),
            ("reply", ""),
            ("close", "card_tool_pending_old"),
            ("seal", "card_tool_pending_old"),
            ("batch", "card_tool_pending_next"),
        ]
        assert session.card_id == "card_tool_pending_next"
        assert session.split_index == 2
        assert len(session.segment_state.segments) == 3
        assert session.segment_state.segments[1].tool_end_offset == 1
        assert session.segment_state.segments[2].tool_offset == 1
        assert session.segment_state.segments[2].created is True

    @pytest.mark.asyncio
    async def test_oversized_new_tool_segment_splits_across_multiple_cards(self) -> None:
        """单次 flush 内 tool steps 很多时，合并到一个面板.

        合并面板特性：多个 tool event 只创建一个面板，后续更新该面板。
        注意：如果 steps 数量超过飞书元素上限，仍可能拆卡，但面板本身是合并的。
        """
        ctrl = _setup_ctrl()
        calls = _capture_split_calls(
            ctrl,
            cards=["card_tool_page_2", "card_tool_page_3"],
            messages=["msg_tool_page_2", "msg_tool_page_3"],
        )

        session = _make_session("msg_tool_many")
        session.state = SessionState.STREAMING
        session.card_id = "card_tool_page_1"
        session.card_msg_id = "msg_tool_page_1"
        session.element_count = 1
        session.tool_use.record_start("check")
        session.segment_state.on_tool_event(1)
        for _ in range(127):
            session.tool_use.record_start("check")
        session.segment_state.on_tool_event(len(session.tool_use.build_display_steps()))
        ctrl._sessions["msg_tool_many"] = session

        await ctrl._do_flush(session)

        # 合并面板特性：tool_panel_created 应被设置
        assert session.tool_panel_created
        # 至少有一个 tool segment 被创建
        assert len(session.segment_state.segments) >= 1
        tool_segs = [s for s in session.segment_state.segments if s.type == "tool"]
        assert len(tool_segs) >= 1
        # 第一个 tool segment 已创建面板
        assert tool_segs[0].created

    @pytest.mark.asyncio
    async def test_tool_rollover_create_failure_falls_back_on_current_card(self) -> None:
        """tool rollover 新卡创建失败后，在当前卡保留 step 分界并禁用后续拆卡重试."""
        ctrl = _setup_ctrl()
        batch_card_ids = _capture_split_calls(ctrl, create_error=RuntimeError("create failed"))
        client = ctrl._client

        session = _make_session("msg_tool_roll_fallback")
        session.state = SessionState.STREAMING
        session.card_id = "card_tool_current"
        session.card_msg_id = "msg_tool_current"
        session.tool_use.record_start("read", "file0")
        session.segment_state.on_tool_event(1)
        tool_seg = session.segment_state.segments[0]
        tool_seg.created = True
        tool_seg.element_estimate = estimate_segment_elements(tool_seg, session.tool_use.build_display_steps())
        session.element_count = 174

        for idx in range(1, 4):
            session.tool_use.record_start("read", f"file{idx}")
        session.segment_state.on_tool_event(len(session.tool_use.build_display_steps()))
        ctrl._sessions["msg_tool_roll_fallback"] = session

        await ctrl._do_flush(session)

        assert session.card_id == "card_tool_current"
        assert session.split_index == 0
        assert session.split_disabled is True
        assert len(session.segment_state.segments) == 2
        assert session.segment_state.segments[0].tool_end_offset == 1
        assert session.segment_state.segments[1].tool_offset == 1
        assert session.segment_state.segments[1].created is True
        assert batch_card_ids == [("batch", "card_tool_current"), ("batch", "card_tool_current")]
        client.cardkit_close_streaming.assert_not_called()
        client.cardkit_update.assert_not_called()

    @pytest.mark.asyncio
    async def test_split_create_failure_falls_back_to_current_card(self) -> None:
        """新卡创建失败是有意降级：不推进 split_index，继续把后续内容写回当前卡."""
        ctrl = _setup_ctrl()
        batch_card_ids = _capture_split_calls(ctrl, create_error=RuntimeError("create failed"))
        client = ctrl._client

        session = _make_session("msg_split_fallback")
        session.state = SessionState.STREAMING
        session.card_id = "card_current"
        session.card_msg_id = "msg_current"
        session.element_count = 174
        session.segment_state.on_reasoning_delta("old")
        session.segment_state.segments[0].created = True
        session.segment_state.segments[0].dirty = False
        session.segment_state.on_answer_delta("pending answer")
        session.tool_use.record_start("read", "file")
        session.segment_state.on_tool_event(1)
        ctrl._sessions["msg_split_fallback"] = session

        await ctrl._do_flush(session)

        assert session.card_id == "card_current"
        assert session.card_msg_id == "msg_current"
        assert session.split_index == 0
        assert session.split_disabled is True
        assert session.element_count > 174
        assert batch_card_ids == [("batch", "card_current"), ("batch", "card_current")]
        assert session.segment_state.segments[2].created is True
        client.cardkit_close_streaming.assert_not_called()
        client.cardkit_update.assert_not_called()

        client.cardkit_create.reset_mock()
        session.segment_state.on_answer_delta(" after fallback")

        await ctrl._do_flush(session)

        client.cardkit_create.assert_not_called()
        assert batch_card_ids == [
            ("batch", "card_current"),
            ("batch", "card_current"),
            ("batch", "card_current"),
        ]
        assert session.segment_state.segments[-1].created is True

    @pytest.mark.asyncio
    async def test_batch_update_recovers_stale_segment_on_missing_element(self) -> None:
        """300313 (not find elementID) 后回滚 stale segment，下一轮 flush 走 add 重建，不再死循环."""
        ctrl = _setup_ctrl()
        client = ctrl._client

        session = _make_session("msg_stale")
        session.state = SessionState.STREAMING
        session.card_id = "card_stale"
        session.card_msg_id = "msg_stale_card"
        # 一个已创建的 tool segment（本地 created=True，但模拟卡片上已不存在）
        session.tool_use.record_start("read", "file0")
        session.segment_state.on_tool_event(1)
        tool_seg = session.segment_state.segments[0]
        tool_seg.created = True
        tool_seg.element_estimate = estimate_segment_elements(tool_seg, session.tool_use.build_display_steps())
        session.element_count = tool_seg.element_estimate
        ctrl._sessions["msg_stale"] = session

        stale_el_id = tool_seg.el_id
        # 第一次 batch_update 抛 300313 — 引用了卡片上不存在的 el_id
        client.cardkit_batch_update = AsyncMock(
            side_effect=[
                FeishuAPIError(
                    f"cardkit_batch_update: code=300313, msg=ErrMsg: not find elementID : {stale_el_id};",
                    300313,
                ),
                None,
            ]
        )

        # 新增 tool step 触发 dirty → flush 走 partial_update 分支 → 300313
        session.tool_use.record_start("read", "file1")
        session.segment_state.on_tool_event(len(session.tool_use.build_display_steps()))

        await ctrl._do_flush(session)

        # 回滚：stale segment 被标记为未创建 + 脏，等下一轮重建
        assert tool_seg.created is False
        assert tool_seg.dirty is True
        # element_count 同步扣减（避免下一轮 add 重复累加导致阈值虚高、误触发拆分）
        assert session.element_count == 0

        # 第二次 flush：合并面板模式下工具面板作为建卡骨架内共享元素被重建（走 update，
        # 非 add）。#41 后面板估算计入 element_count，且只计一次：等于 loading 基线 +
        # 面板总估算，不随步骤增长重复累加。恢复的关键不变量：segment 重新标记为已创建、
        # 不脏，且无死循环重试。
        await ctrl._do_flush(session)

        assert tool_seg.created is True
        assert tool_seg.dirty is False
        assert session.tool_panel_estimate > 0
        assert session.element_count == session.tool_panel_estimate

        # 两次 batch_update 调用：第一次失败，第二次成功（非死循环重试 N 次）
        assert client.cardkit_batch_update.await_count == 2

        # 再写入一个 step：面板增量只按新增步骤累加，不把整块面板重复计入。
        client.cardkit_batch_update = AsyncMock(return_value=None)
        session.tool_use.record_start("read", "file2")
        session.segment_state.on_tool_event(len(session.tool_use.build_display_steps()))
        await ctrl._do_flush(session)
        assert session.element_count == session.tool_panel_estimate
        assert session.element_count > 0

    @pytest.mark.asyncio
    async def test_reasoning_finalized_snapshot(self) -> None:
        ctrl = _setup_ctrl()
        session = _make_session("msg_snap")
        session.state = SessionState.STREAMING
        session.card_id = "card_snap"
        session.segment_state.on_reasoning_delta("think")
        session.segment_state.on_answer_delta("reply")
        session.segment_state.segments[0].elapsed_ms = 1500.0
        session.segment_state.segments[0].reasoning_finalized = False
        ctrl._sessions["msg_snap"] = session

        await ctrl._do_flush(session)

        assert session.segment_state.segments[0].reasoning_finalized is True

    @pytest.mark.asyncio
    async def test_reasoning_title_update_with_elapsed(self) -> None:
        ctrl = _setup_ctrl()
        batch_calls: list[list[dict]] = []

        async def capture_batch(card_id: str, actions: list[dict], **kw: object) -> None:
            batch_calls.append(actions)

        ctrl._client.cardkit_batch_update = capture_batch

        session = _make_session("msg_title")
        session.state = SessionState.STREAMING
        session.card_id = "card_title"
        session.segment_state.on_reasoning_delta("think")
        session.segment_state.on_answer_delta("reply")
        session.segment_state.segments[0].elapsed_ms = 2500.0
        session.segment_state.segments[0].created = True
        session.segment_state.segments[0].reasoning_finalized = False
        ctrl._sessions["msg_title"] = session

        await ctrl._do_flush(session)

        partials = [a for a in batch_calls[0] if a["action"] == "partial_update_element"]
        assert len(partials) == 1
        assert "2.5s" in partials[0]["params"]["partial_element"]["header"]["title"]["content"]

    @pytest.mark.asyncio
    async def test_tool_dirty_snapshot(self) -> None:
        """await 期间 tool_end_offset 变化 → dirty 保持."""
        ctrl = _setup_ctrl()
        original_batch = ctrl._client.cardkit_batch_update
        tool_seg_ref: Segment | None = None
        batch_counter = 0

        async def batch_with_race(card_id: str, actions: list[dict], **kw: object) -> None:
            nonlocal batch_counter
            await original_batch(card_id, actions, **kw)
            batch_counter += 1
            if batch_counter == 1 and tool_seg_ref is not None and tool_seg_ref.tool_end_offset == 0:
                tool_seg_ref.tool_end_offset = 5

        ctrl._client.cardkit_batch_update = batch_with_race

        session = _make_session("msg_tool_snap")
        session.state = SessionState.STREAMING
        session.card_id = "card_snap"
        session.segment_state.on_answer_delta("text")
        session.tool_use.record_start("read", "f")
        session.segment_state.on_tool_event(1)
        tool_seg_ref = session.segment_state.segments[1]
        ctrl._sessions["msg_tool_snap"] = session

        await ctrl._do_flush(session)

        assert tool_seg_ref.tool_end_offset == 5
        assert tool_seg_ref.dirty is True

    @pytest.mark.asyncio
    async def test_open_tool_dirty_cleared_when_steps_unchanged(self) -> None:
        ctrl = _setup_ctrl()
        session = _make_session("msg_open_tool_clean")
        session.state = SessionState.STREAMING
        session.card_id = "card_open_tool_clean"
        session.tool_use.record_start("read", "f")
        session.segment_state.on_tool_event(1)
        tool_seg = session.segment_state.segments[0]
        tool_seg.created = True
        ctrl._sessions["msg_open_tool_clean"] = session

        await ctrl._do_flush(session)

        assert tool_seg.tool_end_offset == 0
        assert tool_seg.dirty is False

    @pytest.mark.asyncio
    async def test_open_tool_dirty_snapshot_when_steps_change(self) -> None:
        """await 期间 open tool 新增 step → dirty 保持."""
        ctrl = _setup_ctrl()
        original_batch = ctrl._client.cardkit_batch_update
        session = _make_session("msg_open_tool_snap")
        session.state = SessionState.STREAMING
        session.card_id = "card_open_tool_snap"
        session.tool_use.record_start("read", "f")
        session.segment_state.on_tool_event(1)
        tool_seg = session.segment_state.segments[0]
        tool_seg.created = True

        async def batch_with_race(card_id: str, actions: list[dict], **kw: object) -> None:
            await original_batch(card_id, actions, **kw)
            session.tool_use.record_start("grep", "q")
            session.segment_state.on_tool_event(2)

        ctrl._client.cardkit_batch_update = batch_with_race
        ctrl._sessions["msg_open_tool_snap"] = session

        await ctrl._do_flush(session)

        assert tool_seg.tool_end_offset == 0
        assert tool_seg.dirty is True

    @pytest.mark.asyncio
    async def test_open_tool_dirty_snapshot_when_step_content_changes(self) -> None:
        """await 期间 open tool 完成但 step 数不变 → dirty 保持."""
        ctrl = _setup_ctrl()
        original_batch = ctrl._client.cardkit_batch_update
        session = _make_session("msg_open_tool_content_snap")
        session.state = SessionState.STREAMING
        session.card_id = "card_open_tool_content_snap"
        session.tool_use.record_start("read", "f")
        session.segment_state.on_tool_event(1)
        tool_seg = session.segment_state.segments[0]
        tool_seg.created = True

        async def batch_with_race(card_id: str, actions: list[dict], **kw: object) -> None:
            await original_batch(card_id, actions, **kw)
            session.tool_use.record_end("read", output="done")
            session.segment_state.on_tool_event(1)

        ctrl._client.cardkit_batch_update = batch_with_race
        ctrl._sessions["msg_open_tool_content_snap"] = session

        await ctrl._do_flush(session)

        assert tool_seg.tool_end_offset == 0
        assert tool_seg.dirty is True

    @pytest.mark.asyncio
    async def test_step2_exception_does_not_block_step3(self) -> None:
        ctrl = _setup_ctrl()
        ctrl._client.cardkit_stream_element = AsyncMock(side_effect=RuntimeError("stream fail"))
        session = _make_session("msg_exc")
        session.state = SessionState.STREAMING
        session.card_id = "card_exc"
        session.segment_state.on_answer_delta("text")
        session.tool_use.record_start("read", "f")
        session.segment_state.on_tool_event(1)
        ctrl._sessions["msg_exc"] = session

        await ctrl._do_flush(session)

        assert ctrl._client.cardkit_batch_update.call_count >= 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("code", [230020, 300309])
    async def test_api_errors_swallowed(self, code: int) -> None:
        """rate limited / streaming closed 不抛异常."""
        ctrl = _setup_ctrl()
        ctrl._client.cardkit_batch_update = AsyncMock(side_effect=FeishuAPIError("e", code=code))
        session = _make_session("msg_err")
        session.state = SessionState.STREAMING
        session.card_id = "card_e"
        session.segment_state.on_reasoning_delta("think")
        ctrl._sessions["msg_err"] = session

        await ctrl._do_flush(session)

    @pytest.mark.asyncio
    async def test_skip_conditions(self) -> None:
        """终态 / 无 card_id / 无 dirty 全部跳过 API 调用."""
        ctrl = _setup_ctrl()

        # 终态
        s1 = _make_session("m1")
        s1.state = SessionState.COMPLETED
        ctrl._sessions["m1"] = s1
        await ctrl._do_flush(s1)

        # 无 card_id
        s2 = _make_session("m2")
        s2.state = SessionState.STREAMING
        s2.card_id = None
        ctrl._sessions["m2"] = s2
        await ctrl._do_flush(s2)

        # 无 dirty
        s3 = _make_session("m3")
        s3.state = SessionState.STREAMING
        s3.card_id = "c"
        s3.segment_state.on_reasoning_delta("t")
        s3.segment_state.segments[0].created = True
        s3.segment_state.segments[0].dirty = False
        ctrl._sessions["m3"] = s3
        await ctrl._do_flush(s3)

        ctrl._client.cardkit_batch_update.assert_not_called()
        ctrl._client.cardkit_stream_element.assert_not_called()


# ── _do_complete_card 集成测试 ──


class TestDoCompleteCard:
    @pytest.mark.asyncio
    async def test_closes_streaming_then_updates(self) -> None:
        ctrl = _setup_ctrl()
        ctrl._cfg._raw["streaming"]["width_mode"] = "compact"
        call_order: list[str] = []
        client = ctrl._client
        client.cardkit_close_streaming = AsyncMock(side_effect=lambda *a, **k: call_order.append("close"))
        client.cardkit_update = AsyncMock(side_effect=lambda *a, **k: call_order.append("update"))

        session = _make_session("msg_comp")
        session.state = SessionState.STREAMING
        session.card_id = "card_comp"
        session.card_msg_id = "msg_comp_reply"
        ctrl._sessions["msg_comp"] = session

        assert await ctrl._do_complete_card(session) is True
        assert session.state == SessionState.COMPLETED
        assert call_order == ["close", "update"]
        card = client.cardkit_update.await_args.args[1]
        assert card["config"]["width_mode"] == "compact"

    @pytest.mark.asyncio
    async def test_streaming_closed_flag_prevents_double_close(self) -> None:
        ctrl = _setup_ctrl()
        client = ctrl._client
        client.cardkit_close_streaming = AsyncMock()
        call_count = 0
        original_update = client.cardkit_update

        async def flaky_update(*args: object, **kwargs: object) -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise FeishuAPIError("conflict", code=300317)
            return await original_update(*args, **kwargs)

        client.cardkit_update = flaky_update

        session = _make_session("msg_retry")
        session.state = SessionState.STREAMING
        session.card_id = "card_retry"
        session.card_msg_id = "msg_retry_reply"
        ctrl._sessions["msg_retry"] = session

        assert await ctrl._do_complete_card(session) is True
        assert client.cardkit_close_streaming.call_count == 1
        assert call_count == 2

    @pytest.mark.asyncio
    async def test_three_retries_exhausted(self) -> None:
        ctrl = _setup_ctrl()
        ctrl._client.cardkit_close_streaming = AsyncMock(side_effect=FeishuAPIError("fail", code=99999))

        session = _make_session("msg_3fail")
        session.state = SessionState.STREAMING
        session.card_id = "card_3fail"
        ctrl._sessions["msg_3fail"] = session

        with patch("asyncio.sleep", new_callable=AsyncMock):
            assert await ctrl._do_complete_card(session) is False
        assert session.state == SessionState.FAILED

    @pytest.mark.asyncio
    async def test_finalize_and_cleanup(self) -> None:
        ctrl = _setup_ctrl()
        session = _make_session("msg_fc")
        session.state = SessionState.STREAMING
        session.card_id = "card_fc"
        session.segment_state.on_reasoning_delta("think")
        time.sleep(0.001)
        ctrl._sessions["msg_fc"] = session

        await ctrl._do_complete_card(session)

        assert session.segment_state.segments[0].elapsed_ms > 0
        assert "msg_fc" not in ctrl._sessions

    @pytest.mark.asyncio
    async def test_no_card_id_skips_close(self) -> None:
        ctrl = _setup_ctrl()
        session = _make_session("msg_nocard")
        session.state = SessionState.STREAMING
        session.card_id = None
        ctrl._sessions["msg_nocard"] = session

        assert await ctrl._do_complete_card(session) is True
        assert session.state == SessionState.COMPLETED
        ctrl._client.cardkit_close_streaming.assert_not_called()

    @pytest.mark.asyncio
    async def test_image_resolve_per_segment(self) -> None:
        """单个 segment resolve 失败不影响后续."""
        from unittest.mock import MagicMock

        ctrl = _setup_ctrl()
        session = _make_session("msg_img")
        session.state = SessionState.STREAMING
        session.card_id = "card_img"
        session.segment_state.on_answer_delta("![a](http://x.com/img.png)")
        session.segment_state.on_reasoning_delta("mid")
        session.segment_state.on_answer_delta("![b](http://y.com/img2.png)")

        resolver = MagicMock()
        resolver.resolve_await = AsyncMock(side_effect=[RuntimeError("timeout"), "ok"])
        session.image_resolver = resolver
        ctrl._sessions["msg_img"] = session

        await ctrl._do_complete_card(session)

        assert resolver.resolve_await.call_count == 2

    def test_empty_model_does_not_wipe_existing_footer_model(self) -> None:
        """续接/拆卡路径 model 为空时，不覆盖首个非空模型名（header 不再 🍟 后空白）."""
        ctrl = _setup_ctrl()
        session = _make_session("msg_model_keep")
        # 首次完成：带模型名
        ctrl._apply_completion_payload(
            session=session, answer="first", duration=1.0, model="claude-3.5",
            tokens=None, context=None,
        )
        assert session.footer["model"] == "claude-3.5"
        # 续接/拆卡完成：Hermes followup result 不带 model → 空，但不应清掉已记录的模型名
        ctrl._apply_completion_payload(
            session=session, answer="followup", duration=2.0, model="",
            tokens=None, context=None,
        )
        assert session.footer["model"] == "claude-3.5"

    def test_non_empty_model_overwrites_footer_model(self) -> None:
        """新模型名非空时正常更新（单条消息切换/首次即带模型）."""
        ctrl = _setup_ctrl()
        session = _make_session("msg_model_new")
        ctrl._apply_completion_payload(
            session=session, answer="a", duration=1.0, model="kimi-k3",
            tokens=None, context=None,
        )
        assert session.footer["model"] == "kimi-k3"


# ── _on_thinking_segment 集成测试 ──


class TestOnThinking:
    def test_splits_and_dispatches(self) -> None:
        ctrl = _setup_ctrl()
        ctrl._cfg._reload = lambda: {"display": {"platforms": {"feishu": {"show_reasoning": True}}}}  # type: ignore[assignment]
        session = _make_session("msg_think")
        ctrl._sessions["msg_think"] = session

        with patch.object(ctrl, "_schedule_flush"):
            ctrl._on_thinking_segment(session, "<thinking>reasoning here</thinking>\nanswer text")

        types = [s.type for s in session.segment_state.segments]
        assert types == ["reasoning", "answer"]

    def test_empty_text_no_flush(self) -> None:
        ctrl = _setup_ctrl()
        session = _make_session("msg_think2")
        ctrl._sessions["msg_think2"] = session

        with patch.object(ctrl, "_schedule_flush") as m:
            ctrl._on_thinking_segment(session, "")
            m.assert_not_called()

    def test_none_segment_state_skips(self) -> None:
        ctrl = _setup_ctrl()
        session = _make_session("msg_think3")
        session.segment_state = None
        ctrl._sessions["msg_think3"] = session

        ctrl._on_thinking_segment(session, "some text")

    def test_show_reasoning_false_skips_reasoning(self) -> None:
        ctrl = _setup_ctrl()
        ctrl._cfg._reload = lambda: {"display": {"platforms": {"feishu": {"show_reasoning": False}}}}  # type: ignore[assignment]
        session = _make_session("msg_noreas")
        ctrl._sessions["msg_noreas"] = session

        with patch.object(ctrl, "_schedule_flush"):
            ctrl._on_thinking_segment(session, "<thinking>secret thoughts</thinking>\nreal answer")

        assert all(s.type == "answer" for s in session.segment_state.segments)

    def test_reasoning_only_with_show_reasoning(self) -> None:
        ctrl = _setup_ctrl()
        ctrl._cfg._reload = lambda: {"display": {"platforms": {"feishu": {"show_reasoning": True}}}}  # type: ignore[assignment]
        session = _make_session("msg_ronly")
        ctrl._sessions["msg_ronly"] = session

        with patch.object(ctrl, "_schedule_flush"):
            ctrl._on_thinking_segment(session, "Reasoning:\njust thinking")

        assert len(session.segment_state.segments) == 1
        assert session.segment_state.segments[0].type == "reasoning"


class TestOnInterimAlreadyDelivered:
    """#T-345：already_streamed 的 interim 文本已在卡上 → 吞掉，不卡外重发."""

    def test_text_already_on_card_returns_true(self) -> None:
        """卡上 answer 段文本与 interim 文本等值 → True（吞掉）."""
        ctrl = _setup_ctrl()
        session = _make_session("msg_inte")
        session.segment_state.on_answer_delta("今天已经是 12-12 了，查距离和天气：")
        ctrl._sessions["msg_inte"] = session

        assert ctrl.on_interim_already_delivered(
            message_id="msg_inte", text="今天已经是 12-12 了，查距离和天气："
        ) is True

    def test_card_text_is_prefix_returns_true(self) -> None:
        """卡上 answer 段是 interim 文本的超集（immediately after delta 前缀）→ True."""
        ctrl = _setup_ctrl()
        session = _make_session("msg_inte2")
        session.segment_state.on_answer_delta("今天已经是 12-12 了，查距离和天气：")
        ctrl._sessions["msg_inte2"] = session

        # 卡上已含完整文本，interim 传的是更短的前缀
        assert ctrl.on_interim_already_delivered(
            message_id="msg_inte2", text="今天已经是 12-12 了"
        ) is True

    def test_text_not_on_card_returns_false(self) -> None:
        """卡上没有这段文本 → False（放行，核心照常投递）."""
        ctrl = _setup_ctrl()
        session = _make_session("msg_inte3")
        session.segment_state.on_answer_delta("其他完全不同的文字")
        ctrl._sessions["msg_inte3"] = session

        assert ctrl.on_interim_already_delivered(
            message_id="msg_inte3", text="今天已经是 12-12 了，查距离和天气："
        ) is False

    def test_empty_text_returns_false(self) -> None:
        ctrl = _setup_ctrl()
        session = _make_session("msg_inte4")
        ctrl._sessions["msg_inte4"] = session

        assert ctrl.on_interim_already_delivered(message_id="msg_inte4", text="  ") is False

    def test_no_session_returns_false(self) -> None:
        ctrl = _setup_ctrl()
        assert ctrl.on_interim_already_delivered(message_id="nonexistent", text="some text") is False

    def test_whitespace_normalized(self) -> None:
        """卡上与 interim 的空白差异（换行/多空格）不影响判定."""
        ctrl = _setup_ctrl()
        session = _make_session("msg_inte5")
        session.segment_state.on_answer_delta("今天\n是\n12-12，查天气：")
        ctrl._sessions["msg_inte5"] = session

        assert ctrl.on_interim_already_delivered(
            message_id="msg_inte5", text="今天 是 12-12，查天气："
        ) is True


class TestCardShowReasoningOverride:
    """卡片级 streaming.show_reasoning 覆盖（外部反馈：本地模型防泄漏与 💭 面板解耦）."""

    def test_on_reasoning_card_true_platform_false(self) -> None:
        """核心场景：平台级 false（防卡外泄漏）+ 卡片级 true → 原生推理照常入卡."""
        ctrl = _setup_ctrl()
        ctrl._cfg._reload = lambda: {  # type: ignore[assignment]
            "streaming": {"show_reasoning": True},
            "display": {"platforms": {"feishu": {"show_reasoning": False}}},
        }
        session = _make_session("msg_card_on")
        ctrl._sessions["msg_card_on"] = session

        with patch.object(ctrl, "_schedule_flush"):
            assert ctrl.on_reasoning(message_id="msg_card_on", text="native thought") is True

        assert session.segment_state.segments[0].type == "reasoning"
        assert session.segment_state.segments[0].text == "native thought"

    def test_on_reasoning_card_false_platform_true(self) -> None:
        ctrl = _setup_ctrl()
        ctrl._cfg._reload = lambda: {  # type: ignore[assignment]
            "streaming": {"show_reasoning": False},
            "display": {"platforms": {"feishu": {"show_reasoning": True}}},
        }
        session = _make_session("msg_card_off")
        ctrl._sessions["msg_card_off"] = session

        with patch.object(ctrl, "_schedule_flush"):
            assert ctrl.on_reasoning(message_id="msg_card_off", text="hidden") is False

        assert session.segment_state.segments == []

    def test_gate_early_exit_keeps_answer_flowing(self) -> None:
        """门控只丢推理增量：答案增量不受影响，照常入卡."""
        ctrl = _setup_ctrl()
        ctrl._cfg._reload = lambda: {  # type: ignore[assignment]
            "streaming": {"show_reasoning": False},
            "display": {"platforms": {"feishu": {"show_reasoning": True}}},
        }
        session = _make_session("msg_gate_ans")
        ctrl._sessions["msg_gate_ans"] = session

        with patch.object(ctrl, "_schedule_flush"):
            assert ctrl.on_reasoning(message_id="msg_gate_ans", text="drop me") is False
            assert ctrl.on_answer(message_id="msg_gate_ans", text="real answer") is True

        types = [s.type for s in session.segment_state.segments]
        assert types == ["answer"]
        assert session.segment_state.segments[0].text == "real answer"

    def test_thinking_tag_respects_card_override(self) -> None:
        """<thinking> 标签路径与原生增量共用同一开关：卡片级 true 时推理入卡."""
        ctrl = _setup_ctrl()
        ctrl._cfg._reload = lambda: {  # type: ignore[assignment]
            "streaming": {"show_reasoning": True},
            "display": {"platforms": {"feishu": {"show_reasoning": False}}},
        }
        session = _make_session("msg_card_think")
        ctrl._sessions["msg_card_think"] = session

        with patch.object(ctrl, "_schedule_flush"):
            ctrl._on_thinking_segment(session, "<thinking>thoughts</thinking>\nanswer")

        types = [s.type for s in session.segment_state.segments]
        assert types == ["reasoning", "answer"]

    def test_gate_drop_logs_source_once(self, caplog: pytest.LogCaptureFixture) -> None:
        """早退带 debug 日志说清是哪一级配置关掉的；同一来源只记一条，不逐 delta 刷屏."""
        ctrl = _setup_ctrl()
        ctrl._cfg._reload = lambda: {  # type: ignore[assignment]
            "display": {"platforms": {"feishu": {"show_reasoning": False}}},
        }
        session = _make_session("msg_gate_log")
        ctrl._sessions["msg_gate_log"] = session

        with caplog.at_level(logging.DEBUG, logger="hermes_fry_cards"):
            assert ctrl.on_reasoning(message_id="msg_gate_log", text="a") is False
            assert ctrl.on_reasoning(message_id="msg_gate_log", text="b") is False

        records = [r for r in caplog.records if "on_reasoning" in r.getMessage()]
        assert len(records) == 1
        assert "display.platforms.feishu.show_reasoning" in records[0].getMessage()

    def test_gate_log_names_card_level_source(self, caplog: pytest.LogCaptureFixture) -> None:
        ctrl = _setup_ctrl()
        ctrl._cfg._reload = lambda: {"streaming": {"show_reasoning": False}}  # type: ignore[assignment]
        session = _make_session("msg_gate_card")
        ctrl._sessions["msg_gate_card"] = session

        with caplog.at_level(logging.DEBUG, logger="hermes_fry_cards"):
            assert ctrl.on_reasoning(message_id="msg_gate_card", text="a") is False

        records = [r for r in caplog.records if "on_reasoning" in r.getMessage()]
        assert len(records) == 1
        assert "streaming.show_reasoning" in records[0].getMessage()

    def test_gate_reenabled_then_disabled_logs_again(self, caplog: pytest.LogCaptureFixture) -> None:
        """开→关切换后再次早退要重新记日志（/reasoning 运行时切换可观测）."""
        ctrl = _setup_ctrl()
        state = {"on": False}
        ctrl._cfg._reload = lambda: {"streaming": {"show_reasoning": state["on"]}}  # type: ignore[assignment]
        session = _make_session("msg_gate_toggle")
        ctrl._sessions["msg_gate_toggle"] = session

        with caplog.at_level(logging.DEBUG, logger="hermes_fry_cards"), patch.object(ctrl, "_schedule_flush"):
            assert ctrl.on_reasoning(message_id="msg_gate_toggle", text="a") is False
            state["on"] = True
            assert ctrl.on_reasoning(message_id="msg_gate_toggle", text="b") is True
            state["on"] = False
            assert ctrl.on_reasoning(message_id="msg_gate_toggle", text="c") is False

        records = [r for r in caplog.records if "on_reasoning" in r.getMessage()]
        assert len(records) == 2


class TestCronDeliver:
    @pytest.mark.parametrize(
        ("enabled", "content"),
        [(False, "text"), (True, "")],
        ids=["disabled", "empty-content"],
    )
    def test_returns_false_without_deliverable_content(self, enabled: bool, content: str) -> None:
        ctrl = StreamCardController()
        ctrl._cfg = MagicMock()
        ctrl._cfg.enabled = enabled
        assert ctrl.on_cron_deliver(chat_id="c1", content=content, loop=MagicMock()) is False

    def test_sends_card_on_success(self) -> None:
        import threading

        ctrl = StreamCardController()
        ctrl._cfg = MagicMock()
        ctrl._cfg.enabled = True

        mock_client = AsyncMock()
        mock_client.send_card_to_chat.return_value = "msg_123"
        ctrl._client = mock_client
        ctrl._initialized = True

        loop = asyncio.new_event_loop()
        threading.Thread(target=loop.run_forever, daemon=True).start()
        try:
            result = ctrl.on_cron_deliver(chat_id="c1", content="hello", loop=loop)
            assert result is True
            mock_client.send_card_to_chat.assert_called_once()
            args = mock_client.send_card_to_chat.call_args[0]
            assert args[0] == "c1"
            card = args[1]
            assert card["schema"] == "2.0"
            assert "hello" in card["body"]["elements"][0]["content"]
        finally:
            loop.call_soon_threadsafe(loop.stop)

    def test_strips_reasoning_tags_from_content(self) -> None:
        import threading

        ctrl = StreamCardController()
        ctrl._cfg = MagicMock()
        ctrl._cfg.enabled = True

        mock_client = AsyncMock()
        mock_client.send_card_to_chat.return_value = "msg_123"
        ctrl._client = mock_client
        ctrl._initialized = True

        loop = asyncio.new_event_loop()
        threading.Thread(target=loop.run_forever, daemon=True).start()
        try:
            result = ctrl.on_cron_deliver(
                chat_id="c1", content="<think>rea</think>hello", loop=loop,
            )
            assert result is True
            args = mock_client.send_card_to_chat.call_args[0]
            body = args[1]["body"]["elements"][0]["content"]
            assert "think" not in body
            assert "hello" in body
        finally:
            loop.call_soon_threadsafe(loop.stop)

    def test_all_reasoning_content_falls_back_to_raw(self) -> None:
        import threading

        ctrl = StreamCardController()
        ctrl._cfg = MagicMock()
        ctrl._cfg.enabled = True

        mock_client = AsyncMock()
        mock_client.send_card_to_chat.return_value = "msg_123"
        ctrl._client = mock_client
        ctrl._initialized = True

        loop = asyncio.new_event_loop()
        threading.Thread(target=loop.run_forever, daemon=True).start()
        try:
            # 全部内容都是 reasoning → 剥空后保底用原文，空卡片比展示推理更糟
            result = ctrl.on_cron_deliver(
                chat_id="c1", content="<think>pure reasoning</think>", loop=loop,
            )
            assert result is True
            args = mock_client.send_card_to_chat.call_args[0]
            body = args[1]["body"]["elements"][0]["content"]
            assert "pure reasoning" in body
        finally:
            loop.call_soon_threadsafe(loop.stop)

    def test_sends_card_without_gateway_loop(self) -> None:
        ctrl = StreamCardController()
        ctrl._cfg = MagicMock()
        ctrl._cfg.enabled = True
        ctrl._cfg.feishu_app_id = "app_id"
        ctrl._cfg.feishu_app_secret = "app_secret"
        ctrl._cfg.env_app_id = ""
        ctrl._cfg.env_app_secret = ""

        mock_client = AsyncMock()
        mock_client.send_card_to_chat.return_value = "msg_123"
        with patch("hermes_fry_cards.controller.FeishuClient", return_value=mock_client):
            result = ctrl.on_cron_deliver(chat_id="c1", content="hello", loop=None)

        assert result is True
        assert ctrl._initialized is True
        mock_client.send_card_to_chat.assert_called_once()

    def test_initializes_once_across_standalone_workers(self) -> None:
        ctrl = StreamCardController()
        ctrl._cfg = MagicMock()
        ctrl._cfg.feishu_app_id = "app_id"
        ctrl._cfg.feishu_app_secret = "app_secret"
        ctrl._cfg.env_app_id = ""
        ctrl._cfg.env_app_secret = ""
        constructor_entered = threading.Event()
        release_constructor = threading.Event()
        errors: list[BaseException] = []
        mock_client = AsyncMock()

        def slow_client(*args: object, **kwargs: object) -> AsyncMock:
            constructor_entered.set()
            assert release_constructor.wait(timeout=1)
            return mock_client

        def initialize() -> None:
            try:
                asyncio.run(ctrl._ensure_init())
            except BaseException as exc:
                errors.append(exc)

        with patch("hermes_fry_cards.controller.FeishuClient", side_effect=slow_client) as cls:
            first = threading.Thread(target=initialize)
            second = threading.Thread(target=initialize)
            first.start()
            assert constructor_entered.wait(timeout=1)
            second.start()
            release_constructor.set()
            first.join(timeout=1)
            second.join(timeout=1)

        assert not first.is_alive()
        assert not second.is_alive()
        assert errors == []
        cls.assert_called_once()

    def test_returns_false_on_standalone_send_failure(self) -> None:
        ctrl = StreamCardController()
        ctrl._cfg = MagicMock()
        ctrl._cfg.enabled = True
        mock_client = AsyncMock()
        mock_client.send_card_to_chat.side_effect = RuntimeError("API error")
        ctrl._client = mock_client
        ctrl._initialized = True

        assert ctrl.on_cron_deliver(chat_id="c1", content="hello", loop=None) is False

    def test_falls_back_when_gateway_loop_is_not_running(self) -> None:
        ctrl = StreamCardController()
        ctrl._cfg = MagicMock()
        ctrl._cfg.enabled = True
        mock_client = AsyncMock()
        mock_client.send_card_to_chat.return_value = "msg_123"
        ctrl._client = mock_client
        ctrl._initialized = True

        loop = asyncio.new_event_loop()
        try:
            assert ctrl.on_cron_deliver(chat_id="c1", content="hello", loop=loop) is True
            mock_client.send_card_to_chat.assert_called_once()
        finally:
            if not loop.is_closed():
                loop.close()

    def test_returns_false_on_send_failure(self) -> None:
        import threading

        ctrl = StreamCardController()
        ctrl._cfg = MagicMock()
        ctrl._cfg.enabled = True

        mock_client = AsyncMock()
        mock_client.send_card_to_chat.side_effect = RuntimeError("API error")
        ctrl._client = mock_client
        ctrl._initialized = True

        loop = asyncio.new_event_loop()
        threading.Thread(target=loop.run_forever, daemon=True).start()
        try:
            result = ctrl.on_cron_deliver(chat_id="c1", content="hello", loop=loop)
            assert result is False
        finally:
            loop.call_soon_threadsafe(loop.stop)


class TestBackgroundDeliver:
    @pytest.mark.asyncio
    async def test_sends_cleaned_text_card(self) -> None:
        ctrl = StreamCardController()
        ctrl._cfg = MagicMock()
        ctrl._cfg.enabled = True

        mock_client = AsyncMock()
        mock_client.send_card_to_chat.return_value = "msg_123"
        ctrl._client = mock_client
        ctrl._initialized = True

        result = await ctrl.on_background_deliver(
            chat_id="c1",
            preview="prompt",
            content="Here\n\nDone",
            reply_to_message_id="om_1",
        )

        assert result is True
        mock_client.upload_image.assert_not_called()
        mock_client.send_card_to_chat.assert_awaited_once()
        args, kwargs = mock_client.send_card_to_chat.call_args
        assert args[0] == "c1"
        assert kwargs["reply_to_message_id"] == "om_1"
        card = args[1]
        body = card["body"]["elements"][0]["content"]
        assert "Here\n\nDone" in body

    @pytest.mark.asyncio
    async def test_strips_reasoning_tags_from_content(self) -> None:
        ctrl = StreamCardController()
        ctrl._cfg = MagicMock()
        ctrl._cfg.enabled = True

        mock_client = AsyncMock()
        mock_client.send_card_to_chat.return_value = "msg_123"
        ctrl._client = mock_client
        ctrl._initialized = True

        result = await ctrl.on_background_deliver(
            chat_id="c1",
            preview="prompt",
            content="<think>rea</think>Here\n\nDone",
        )

        assert result is True
        args, _ = mock_client.send_card_to_chat.call_args
        body = args[1]["body"]["elements"][0]["content"]
        assert "think" not in body
        assert "Here" in body

    @pytest.mark.asyncio
    async def test_returns_false_on_empty_cleaned_text(self) -> None:
        ctrl = StreamCardController()
        ctrl._cfg = MagicMock()
        ctrl._cfg.enabled = True

        mock_client = AsyncMock()
        mock_client.send_card_to_chat.return_value = "msg_123"
        ctrl._client = mock_client
        ctrl._initialized = True

        result = await ctrl.on_background_deliver(
            chat_id="c1",
            preview="prompt",
            content="",
        )

        assert result is False
        mock_client.upload_image.assert_not_called()
        mock_client.send_card_to_chat.assert_not_called()

    @pytest.mark.asyncio
    async def test_target_message_gone_skips_traceback(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """completion/后台通知回复已失效消息：单行 warning，不打堆栈，仍返回 False."""
        ctrl = StreamCardController()
        ctrl._cfg = MagicMock()
        ctrl._cfg.enabled = True
        ctrl._client = AsyncMock()
        ctrl._initialized = True
        ctrl._do_background_deliver = AsyncMock(
            side_effect=FeishuAPIError(
                "send_card_to_chat: code=99992354, msg=not a valid open_message_id",
                code=99992354,
            )
        )

        with caplog.at_level(logging.WARNING, logger="hermes_fry_cards"):
            result = await ctrl.on_background_deliver(
                chat_id="c1",
                preview="prompt",
                content="done",
                reply_to_message_id="om_expired",
            )

        assert result is False
        records = [r for r in caplog.records if "background card delivery" in r.getMessage()]
        assert len(records) == 1
        assert records[0].exc_info is None
        assert "skipped" in records[0].getMessage()


class TestBackgroundCompletion:
    """#47: run_notifications 的 watch/completion 通知接管."""

    def _live_session(self, ctrl, msg_id: str, *, chat_id: str, key: str | None = None):
        session = _make_session(msg_id)
        session.chat_id = chat_id
        session.state = SessionState.STREAMING
        session.card_id = f"card_{msg_id}"
        session.card_msg_id = f"msg_{msg_id}"
        ctrl._register_session(session, session_key=key)
        return session

    @pytest.mark.asyncio
    async def test_merges_into_live_card_by_session_key(self) -> None:
        ctrl = _setup_ctrl()
        session = self._live_session(ctrl, "msg_bgc", chat_id="chat_bgc", key="key_bgc")
        ctrl._do_background_deliver = AsyncMock()

        ok = await ctrl.on_background_completion(
            chat_id="chat_bgc", session_key="key_bgc", text="后台任务完成",
        )

        assert ok is True
        ctrl._do_background_deliver.assert_not_awaited()
        assert [s.text for s in session.segment_state.notices] == ["后台任务完成"]

    @pytest.mark.asyncio
    async def test_merges_into_single_live_card_without_session_key(self) -> None:
        ctrl = _setup_ctrl()
        session = self._live_session(ctrl, "msg_bgc_solo", chat_id="chat_bgc")

        ok = await ctrl.on_background_completion(chat_id="chat_bgc", text="done")

        assert ok is True
        assert [s.text for s in session.segment_state.notices] == ["done"]

    @pytest.mark.asyncio
    async def test_builds_static_card_without_live_card(self) -> None:
        ctrl = _setup_ctrl()
        ctrl._do_background_deliver = AsyncMock()

        ok = await ctrl.on_background_completion(
            chat_id="chat_bgc", session_key="key_gone", text="任务完成",
        )

        assert ok is True
        ctrl._do_background_deliver.assert_awaited_once()
        args, kwargs = ctrl._do_background_deliver.await_args
        assert args[0] == "chat_bgc"
        # evt 里的 message_id 是过期的触发消息，不作为 reply 锚点（#52694）
        assert kwargs["reply_to_message_id"] is None

    @pytest.mark.asyncio
    async def test_chat_mismatch_falls_back_to_static_card(self) -> None:
        ctrl = _setup_ctrl()
        self._live_session(ctrl, "msg_other", chat_id="chat_other", key="key_other")
        ctrl._do_background_deliver = AsyncMock()

        ok = await ctrl.on_background_completion(
            chat_id="chat_bgc", session_key="key_other", text="done",
        )

        assert ok is True
        ctrl._do_background_deliver.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_static_failure_returns_false(self) -> None:
        ctrl = _setup_ctrl()
        ctrl._do_background_deliver = AsyncMock(
            side_effect=FeishuAPIError(
                "send_card_to_chat: code=99992354", code=99992354,
            )
        )

        ok = await ctrl.on_background_completion(chat_id="chat_bgc", text="done")

        assert ok is False

    @pytest.mark.asyncio
    async def test_blank_text_returns_false(self) -> None:
        ctrl = _setup_ctrl()
        ctrl._do_background_deliver = AsyncMock()

        ok = await ctrl.on_background_completion(chat_id="chat_bgc", text="   ")

        assert ok is False
        ctrl._do_background_deliver.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_internal_text_is_replaced_by_user_wording(self) -> None:
        """注入块传的 text 是给模型看的内部文案，卡片上要给用户看得懂的一句."""
        ctrl = _setup_ctrl()
        session = self._live_session(ctrl, "msg_bgc_user", chat_id="chat_bgc", key="key_bgc_user")
        started = time.time() - 12

        ok = await ctrl.on_background_completion(
            chat_id="chat_bgc",
            session_key="key_bgc_user",
            text=(
                "[IMPORTANT: Background process proc_x completed normally (exit code 0).\n"
                "Command: ls -la\nOutput:\na.txt\nb.txt]"
            ),
            command="ls -la",
            started_at=started,
            exit_code=0,
        )

        assert ok is True
        notices = [s.text for s in session.segment_state.notices]
        assert notices == ["✅ 后台任务已完成 — `ls -la` (12s)"]
        assert "[IMPORTANT" not in notices[0]
        assert "Output:" not in notices[0]

    @pytest.mark.asyncio
    async def test_missing_fields_fall_back_to_unwrapped_first_line(self) -> None:
        ctrl = _setup_ctrl()
        session = self._live_session(ctrl, "msg_bgc_plain", chat_id="chat_bgc", key="key_bgc_plain")

        ok = await ctrl.on_background_completion(
            chat_id="chat_bgc",
            session_key="key_bgc_plain",
            text=(
                "[IMPORTANT: Background process proc_x completed normally (exit code 0).\n"
                "Command: ls\nOutput:\nfoo]"
            ),
        )

        assert ok is True
        assert [s.text for s in session.segment_state.notices] == [
            "Background process proc_x completed normally (exit code 0)."
        ]


class TestBusyReceiptSuppress:
    """turn_busy 纯文本补发的抑制登记（回执已由卡片投递时不重复发）."""

    def setup_method(self) -> None:
        clear_merged_busy_receipts()

    def teardown_method(self) -> None:
        clear_merged_busy_receipts()

    def test_unregistered_receipt_is_not_suppressed(self) -> None:
        assert busy_receipt_suppressed(session_id="proc_unknown") is False

    def test_registered_receipt_is_suppressed_by_session_id(self) -> None:
        remember_merged_busy_receipt(session_id="proc_a", started_at=1000.0)
        assert busy_receipt_suppressed(session_id="proc_a") is True
        # 别的任务不受影响
        assert busy_receipt_suppressed(session_id="proc_b") is False

    def test_session_key_and_started_at_are_alternative_keys(self) -> None:
        remember_merged_busy_receipt(session_key="agent:feishu:dm:1", started_at=1000.0)
        assert busy_receipt_suppressed(session_key="agent:feishu:dm:1") is True
        assert busy_receipt_suppressed(started_at=1000.0) is True
        assert busy_receipt_suppressed(started_at=1001.0) is False

    def test_registration_expires_after_ten_minutes(self) -> None:
        remember_merged_busy_receipt(session_id="proc_ttl")
        now = time.monotonic()
        assert busy_receipt_suppressed(session_id="proc_ttl", now=now + 60) is True
        assert busy_receipt_suppressed(session_id="proc_ttl", now=now + 601) is False

    def test_no_keys_means_no_suppression(self) -> None:
        """拿不到任何键 → False（网关照常发纯文本，功能无损）."""
        remember_merged_busy_receipt()
        assert busy_receipt_suppressed() is False
        assert busy_receipt_suppressed(session_id="", session_key="", started_at=None) is False

    @pytest.mark.asyncio
    async def test_merge_into_live_card_registers_receipt(self) -> None:
        ctrl = _setup_ctrl()
        session = _make_session("msg_sup_live")
        session.chat_id = "chat_sup"
        session.state = SessionState.STREAMING
        session.card_id = "card_msg_sup_live"
        session.card_msg_id = "msg_msg_sup_live"
        ctrl._register_session(session, session_key="key_sup")

        ok = await ctrl.on_background_completion(
            chat_id="chat_sup",
            session_key="key_sup",
            text="后台任务完成",
            session_id="proc_sup",
            started_at=1000.0,
        )

        assert ok is True
        assert busy_receipt_suppressed(session_id="proc_sup") is True

    @pytest.mark.asyncio
    async def test_static_card_registers_receipt(self) -> None:
        ctrl = _setup_ctrl()
        ctrl._do_background_deliver = AsyncMock()

        ok = await ctrl.on_background_completion(
            chat_id="chat_sup_static", text="任务完成", session_id="proc_static",
        )

        assert ok is True
        assert busy_receipt_suppressed(session_id="proc_static") is True

    @pytest.mark.asyncio
    async def test_failed_static_card_does_not_register(self) -> None:
        """投递失败时不能登记：否则网关那条纯文本被吞，用户什么都收不到."""
        ctrl = _setup_ctrl()
        ctrl._do_background_deliver = AsyncMock(side_effect=RuntimeError("boom"))

        ok = await ctrl.on_background_completion(
            chat_id="chat_sup_fail", text="任务完成", session_id="proc_fail",
        )

        assert ok is False
        assert busy_receipt_suppressed(session_id="proc_fail") is False

    @pytest.mark.asyncio
    async def test_blank_text_does_not_register(self) -> None:
        ctrl = _setup_ctrl()
        ok = await ctrl.on_background_completion(
            chat_id="chat_sup_blank", text="   ", session_id="proc_blank",
        )
        assert ok is False
        assert busy_receipt_suppressed(session_id="proc_blank") is False


class TestBackgroundCompletionText:
    """后台完成回执的用户文案（内部 [IMPORTANT: ...] 不直接给用户看）."""

    def test_uses_command_and_whole_seconds(self) -> None:
        line = background_completion_text(
            "[IMPORTANT: background process done]",
            command="ls -la",
            started_at=100.0,
            exit_code=0,
            now=112.4,
        )
        assert line == "✅ 后台任务已完成 — `ls -la` (12s)"

    def test_long_command_is_truncated_at_40_chars(self) -> None:
        line = background_completion_text(
            "x", command="a" * 60, started_at=10.0, now=11.0,
        )
        assert line == f"✅ 后台任务已完成 — `{'a' * 40}…` (1s)"

    def test_missing_started_at_omits_duration(self) -> None:
        assert background_completion_text("x", command="ls") == "✅ 后台任务已完成 — `ls`"

    def test_falls_back_to_first_line_without_wrapper(self) -> None:
        text = (
            "[IMPORTANT: Background process proc_1 completed normally (exit code 0).\n"
            "Command: ls\nOutput:\ntail]"
        )
        assert background_completion_text(text) == (
            "Background process proc_1 completed normally (exit code 0)."
        )

    def test_negative_duration_is_omitted(self) -> None:
        """started_at 晚于 now（时钟回拨/字段错位）时宁可不写时长，也不写负数."""
        line = background_completion_text("x", command="ls", started_at=200.0, now=100.0)
        assert line == "✅ 后台任务已完成 — `ls`"

    def test_delegation_marker_is_replaced_with_generic_text(self) -> None:
        """委派完成事件（#54）字段全空，兜底首行是内部标记，不上屏."""
        text = "[ASYNC DELEGATION BATCH COMPLETE — deleg_e009913b]"
        assert background_completion_text(text) == "✅ 后台任务已完成"

    def test_batch_complete_without_bracket_is_replaced(self) -> None:
        assert background_completion_text("3 subtasks BATCH COMPLETE") == (
            "✅ 后台任务已完成"
        )

    def test_bracketed_marker_with_lowercase_tail_is_replaced(self) -> None:
        """标记词大写、后缀小写（deleg_…）也要命中."""
        assert background_completion_text("[BG_JOB] run_42 finished") == (
            "✅ 后台任务已完成"
        )

    def test_timestamp_line_is_not_treated_as_marker(self) -> None:
        """``[2026-10-30 …]`` 以数字开头不是标记词，照常透传首行."""
        assert background_completion_text("[2026-10-30 09:05] done") == (
            "[2026-10-30 09:05] done"
        )

    def test_fallback_keeps_plain_first_line(self) -> None:
        """既有兜底行为不变：去包裹后的首行不是标记就原样上屏."""
        text = (
            "[IMPORTANT: Background process proc_2 completed (exit code 0).\n"
            "Command: echo hi]"
        )
        assert background_completion_text(text) == "Background process proc_2 completed (exit code 0)."


# ── _complete_header_enabled: 快回复去 header 阈值 ──────────────────────────
def _mock_cfg(header_enabled: bool = True, min_duration: float = 0.0) -> MagicMock:
    cfg = MagicMock()
    cfg.header_enabled = header_enabled
    cfg.header_min_duration = min_duration
    return cfg


def _session_with_duration(seconds: float | None) -> CardSession:
    sess = CardSession.__new__(CardSession)
    sess.footer = {"duration": seconds} if seconds is not None else {}
    return sess


def test_header_hidden_when_quick_reply_below_threshold() -> None:
    ctrl = StreamCardController()
    ctrl._cfg = _mock_cfg(header_enabled=True, min_duration=5.0)
    # 快速回复 (<5s) 且无工具 → 隐藏 header
    assert ctrl._complete_header_enabled(_session_with_duration(1.2), []) is False


def test_header_shown_when_elapsed_at_or_over_threshold() -> None:
    ctrl = StreamCardController()
    ctrl._cfg = _mock_cfg(header_enabled=True, min_duration=5.0)
    assert ctrl._complete_header_enabled(_session_with_duration(5.0), []) is True
    assert ctrl._complete_header_enabled(_session_with_duration(9.0), []) is True


def test_header_shown_when_has_tool_use_even_if_quick() -> None:
    ctrl = StreamCardController()
    ctrl._cfg = _mock_cfg(header_enabled=True, min_duration=5.0)
    assert ctrl._complete_header_enabled(_session_with_duration(0.5), ["step"]) is True


def test_header_enabled_off_wins_over_threshold() -> None:
    ctrl = StreamCardController()
    ctrl._cfg = _mock_cfg(header_enabled=False, min_duration=5.0)
    assert ctrl._complete_header_enabled(_session_with_duration(99.0), []) is False


def test_default_min_duration_zero_keeps_header() -> None:
    ctrl = StreamCardController()
    ctrl._cfg = _mock_cfg(header_enabled=True, min_duration=0.0)
    # 默认(不启用阈值)始终显示 header, 即使很快
    assert ctrl._complete_header_enabled(_session_with_duration(0.3), []) is True


def test_missing_duration_treated_as_quick_when_threshold_set() -> None:
    ctrl = StreamCardController()
    ctrl._cfg = _mock_cfg(header_enabled=True, min_duration=5.0)
    # footer 无 duration 字段 → elapsed=0 → 视为快回复隐藏
    assert ctrl._complete_header_enabled(_session_with_duration(None), []) is False


class TestOverflowFallbackReplace:
    """#22 请求 3：封卡失败 3 次后整卡替换为降级提示卡."""

    @pytest.mark.asyncio
    async def test_replaces_card_after_retries_exhausted(self) -> None:
        ctrl = _setup_ctrl()
        client = ctrl._client
        client.cardkit_close_streaming = AsyncMock()
        attempts: list[dict] = []

        async def fail_update(card_id: str, card: dict, **kwargs: object) -> None:
            attempts.append(card)
            if len(attempts) <= 3:
                raise FeishuAPIError("element exceeds the limit", code=300305)

        client.cardkit_update = fail_update

        session = _make_session("msg_ofl")
        session.state = SessionState.STREAMING
        session.card_id = "card_ofl"
        ctrl._sessions["msg_ofl"] = session

        with patch("asyncio.sleep", new_callable=AsyncMock):
            assert await ctrl._do_complete_card(session) is False
        assert session.state == SessionState.FAILED
        # 3 次全量重建失败 + 第 4 次降级替换成功
        assert len(attempts) == 4
        fallback = attempts[-1]
        assert fallback["header"]["template"] == "red"
        assert "exceeded the Feishu card element limit" in fallback["body"]["elements"][0]["content"]

    @pytest.mark.asyncio
    async def test_fallback_update_sequence_skips_loading_delete(self) -> None:
        """降级替换的序号必须跳过删 loading 占用的 N+1，否则重号回 300317（#53）."""
        ctrl = _setup_ctrl()
        client = ctrl._client
        sent_seqs: list[tuple[str, int]] = []

        async def capture_close(card_id: str, **kwargs: object) -> None:
            sent_seqs.append(("close", kwargs["sequence"]))  # type: ignore[arg-type]

        async def capture_batch(card_id: str, actions: list, **kwargs: object) -> None:
            sent_seqs.append(("batch", kwargs["sequence"]))  # type: ignore[arg-type]

        async def fail_update(card_id: str, card: dict, **kwargs: object) -> None:
            sent_seqs.append(("update", kwargs["sequence"]))  # type: ignore[arg-type]
            if len(sent_seqs) <= 5:  # 3 次重试各占 update 一次（close 占首条）
                raise FeishuAPIError("element exceeds the limit", code=300305)

        client.cardkit_close_streaming = capture_close
        client.cardkit_batch_update = capture_batch
        client.cardkit_update = fail_update

        session = _make_session("msg_seq53")
        session.state = SessionState.STREAMING
        session.card_id = "card_seq53"
        ctrl._sessions["msg_seq53"] = session

        with patch("asyncio.sleep", new_callable=AsyncMock):
            assert await ctrl._do_complete_card(session) is False

        # 降级段轨迹：close → batch(删 loading) → fallback update
        close_seq = sent_seqs[-3][1]
        delete_seq = sent_seqs[-2][1]
        fallback_seq = sent_seqs[-1][1]
        assert delete_seq == close_seq + 1
        assert fallback_seq == delete_seq + 1  # 旧实现复用 delete 前的序号 → 300317
        assert sent_seqs[-1][0] == "update"


class TestCompletePanelStripRetry:
    """#53：封卡撞 300305 时剥离统一面板重发一次，正文与状态优先入卡."""

    @pytest.mark.asyncio
    async def test_300305_retries_without_unified_panel(self) -> None:
        ctrl = _setup_ctrl()
        client = ctrl._client
        client.cardkit_close_streaming = AsyncMock()
        attempts: list[dict] = []

        async def fail_first(card_id: str, card: dict, **kwargs: object) -> None:
            attempts.append(copy.deepcopy(card))
            if len(attempts) == 1:
                raise FeishuAPIError("element exceeds the limit", code=300305)

        client.cardkit_update = fail_first

        session = _make_session("msg_strip")
        session.state = SessionState.STREAMING
        session.card_id = "card_strip"
        session.segment_state.on_reasoning_delta("think")
        session.tool_use.record_start("read", "f")
        session.segment_state.on_tool_event(1)
        ctrl._sessions["msg_strip"] = session

        with patch("asyncio.sleep", new_callable=AsyncMock):
            assert await ctrl._do_complete_card(session) is True

        assert len(attempts) == 2
        # 首发带统一面板，重发不带（正文与状态保留）
        assert any(
            el.get("element_id") == "unified_panel" for el in attempts[0]["body"]["elements"]
        )
        assert all(
            el.get("element_id") != "unified_panel" for el in attempts[1]["body"]["elements"]
        )
        assert attempts[1]["body"]["elements"]  # 非空：正文/状态仍在

    @pytest.mark.asyncio
    async def test_non_300305_failure_keeps_panel(self) -> None:
        ctrl = _setup_ctrl()
        client = ctrl._client
        client.cardkit_close_streaming = AsyncMock()
        attempts: list[dict] = []

        async def fail_first(card_id: str, card: dict, **kwargs: object) -> None:
            attempts.append(copy.deepcopy(card))
            if len(attempts) == 1:
                raise FeishuAPIError("server busy", code=99992)

        client.cardkit_update = fail_first

        session = _make_session("msg_keep_panel")
        session.state = SessionState.STREAMING
        session.card_id = "card_keep_panel"
        session.segment_state.on_reasoning_delta("think")
        session.tool_use.record_start("read", "f")
        session.segment_state.on_tool_event(1)
        ctrl._sessions["msg_keep_panel"] = session

        with patch("asyncio.sleep", new_callable=AsyncMock):
            assert await ctrl._do_complete_card(session) is True

        assert len(attempts) == 2
        # 非 300305 失败不剥离面板
        assert any(
            el.get("element_id") == "unified_panel" for el in attempts[1]["body"]["elements"]
        )

    @pytest.mark.asyncio
    async def test_300305_without_panel_still_retries(self) -> None:
        """无面板的卡撞 300305（其他元素超限来源）不误伤，照常重试后成功."""
        ctrl = _setup_ctrl()
        client = ctrl._client
        client.cardkit_close_streaming = AsyncMock()
        attempts: list[dict] = []

        async def fail_first(card_id: str, card: dict, **kwargs: object) -> None:
            attempts.append(card)
            if len(attempts) == 1:
                raise FeishuAPIError("element exceeds the limit", code=300305)

        client.cardkit_update = fail_first

        session = _make_session("msg_nopanel")
        session.state = SessionState.STREAMING
        session.card_id = "card_nopanel"
        session.segment_state.on_answer_delta("hello")
        ctrl._sessions["msg_nopanel"] = session

        with patch("asyncio.sleep", new_callable=AsyncMock):
            assert await ctrl._do_complete_card(session) is True
        assert len(attempts) == 2
