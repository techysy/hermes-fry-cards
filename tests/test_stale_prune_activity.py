"""长回合不被新消息误剪：卡片会话剪枝按最近活动时间，不按创建时间.

原实现 ``now - s.created_at > card_ttl_sec``：一轮对话只要跑超过 10 分钟，
同 profile 下任意新消息进来触发 ``_prune_stale_sessions`` 就会把还在流式
输出的卡片会话清掉，收尾找不到会话 → 卡片停在「处理中」、终稿退回纯文本。
"""
from __future__ import annotations

import time

from test_controller import _make_session, _setup_ctrl


def _register(ctrl, msg_id: str, *, age: float, idle: float):
    session = _make_session(msg_id)
    now = time.time()
    session.created_at = now - age
    session.last_activity_at = now - idle
    ctrl._sessions[msg_id] = session
    return session


def test_active_long_turn_is_not_pruned() -> None:
    ctrl = _setup_ctrl()
    _register(ctrl, "msg_active", age=ctrl._session_ttl * 3, idle=1)
    ctrl._prune_stale_sessions()
    assert "msg_active" in ctrl._sessions


def test_idle_session_is_pruned() -> None:
    ctrl = _setup_ctrl()
    _register(ctrl, "msg_idle", age=ctrl._session_ttl * 3, idle=ctrl._session_ttl + 1)
    ctrl._prune_stale_sessions()
    assert "msg_idle" not in ctrl._sessions


def test_event_resolution_refreshes_activity() -> None:
    ctrl = _setup_ctrl()
    session = _register(ctrl, "msg_touch", age=ctrl._session_ttl * 3, idle=ctrl._session_ttl + 1)
    assert ctrl._resolve_session("msg_touch") is session
    ctrl._prune_stale_sessions()
    assert "msg_touch" in ctrl._sessions
