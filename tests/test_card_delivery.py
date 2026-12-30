"""宿主卡片投递钩子：适配器提供 fry_card_delivery(event) 可接管卡片投递."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from test_controller import _make_session, _setup_ctrl

from hermes_fry_cards.patch import CARD_DELIVERY_API, resolve_card_delivery
from hermes_fry_cards.streaming.session import SessionState


def test_api_version_is_exposed() -> None:
    assert CARD_DELIVERY_API == 1


def test_resolve_card_delivery_returns_adapter_callback() -> None:
    sender = AsyncMock(return_value="om_card_msg")
    adapter = SimpleNamespace(fry_card_delivery=lambda event: sender)
    gateway = SimpleNamespace(_delivery_adapter_for=lambda source: adapter)
    event = SimpleNamespace(source=SimpleNamespace(chat_id="oc_x", thread_id="om_root"))
    assert resolve_card_delivery(gateway, event) is sender


def test_resolve_card_delivery_without_provider_returns_none() -> None:
    gateway = SimpleNamespace(_delivery_adapter_for=lambda source: SimpleNamespace())
    event = SimpleNamespace(source=SimpleNamespace())
    assert resolve_card_delivery(gateway, event) is None
    assert resolve_card_delivery(None, event) is None


@pytest.mark.asyncio
async def test_create_streaming_card_prefers_host_delivery() -> None:
    ctrl = _setup_ctrl()
    client = ctrl._client
    client.cardkit_create = AsyncMock(return_value="card_host")
    session = _make_session("msg_host")
    session.state = SessionState.STREAMING
    sender = AsyncMock(return_value="om_host_card")
    session.card_delivery = sender

    card_id, msg_id = await ctrl._create_streaming_card(session)

    assert (card_id, msg_id) == ("card_host", "om_host_card")
    sender.assert_awaited_once_with("card_host")
    client.reply_card_by_id.assert_not_called()
    client.send_card_to_chat.assert_not_called()


@pytest.mark.asyncio
async def test_controller_message_started_stores_card_delivery() -> None:
    ctrl = _setup_ctrl()
    sender = AsyncMock(return_value="om_x")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(ctrl, "_do_create_card", lambda session: asyncio.sleep(0))
        mid = ctrl.on_message_started(
            message_id="om_trigger", chat_id="oc_chat", chat_type="group",
            session_key="sk-1", card_delivery=sender,
        )
        session = ctrl._sessions[mid]
        assert session.card_delivery is sender
