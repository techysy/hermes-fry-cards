"""Feishu clarify button cards — runtime patch for the Hermes Feishu adapter.

Hermes's Feishu adapter ships no ``send_clarify`` override, so option
prompts degrade to a plain numbered text list (Telegram/Discord render
native buttons).  This module implements the interactive-card path and
monkey-patches it onto ``FeishuAdapter`` when the adapter module is
imported (injected by ``ClarifyPatcher`` at the end of adapter.py).

Capabilities:
  * single-select: one button per choice + "✏️ 其他" (flips into the
    gateway's text-capture so the next typed message becomes the answer)
  * multi-select: toggle buttons with an in-place checked state + submit
  * resolved clicks seal the card green with the chosen answer (sync
    callback response — renders on every client, same mechanism as the
    approval cards)
  * authorization via the adapter's own interactive-operator gate, chat
    mismatch protection, expired-entry cleanup, bounded state (FIFO cap)

Hermes 1.0.0 moved the Feishu adapter into the official ``feishu`` plugin,
which ships its OWN clarify card (``FeishuChoiceCardsMixin.send_clarify``)
and its own click authorization (``cards/authz.py``).  The fry card is kept
there (the richer multi-select / inline-answer UX): the patch overrides the
upstream ``send_clarify`` at runtime, and speaks the plugin's language so
keeping the fry card does not weaken the 1.0.0 rules:

  * authorization comes from the plugin's ``validate_card_action`` (passed
    in by the injected block as ``ValidateCardAction``); on older Hermes
    (≤ 0.23.x) the adapter's own ``_is_interactive_operator_authorized`` is
    used instead — that helper is GONE in 1.0.0, and calling into it would
    fail closed and refuse every legitimate click.
  * the "only the requester (or an admin) may answer" rule lives in
    ``gateway.approval_actor.clarify_refusal`` since 1.0.0; the patch
    applies it when available so keeping the fry card does not weaken it.
  * ``retire_clarify_card`` (called by the 1.0.0 gateway when a prompt ends
    without a click) is overridden so a retired fry card loses its buttons
    instead of staying clickable.
  * every clarify click is answered here — including a late click on an
    already-resolved card — otherwise the 1.0.0 router answers it from its
    own (empty) state and rewrites the card as "expired", undoing the fry
    card's own resolution.

The patch is idempotent and never raises into the adapter import path.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import sys
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

_logger = logging.getLogger("hermes_fry_cards")

# Global (per-process) clarify card state. clarify_id is a uuid, so a
# module-level dict is collision-free and survives adapter restarts.
_CLARIFY_STATE: Dict[str, Dict[str, Any]] = {}
_CLARIFY_SELECTIONS: Dict[str, List[int]] = {}
_STATE_CAP = 100
_TOAST_UNLOADED = object()
_TOAST_MODULE = "lark_oapi.event.callback.model.p2_card_action_trigger"


def _get_callback_toast(self: Any) -> Any:
    """Load the optional SDK toast class only when callback feedback is needed."""
    toast_cls = getattr(self, "_hl_CallBackToast", _TOAST_UNLOADED)
    if toast_cls is _TOAST_UNLOADED:
        try:
            toast_cls = getattr(
                __import__(_TOAST_MODULE, fromlist=["CallBackToast"]), "CallBackToast"
            )
        except Exception:
            toast_cls = None
        self._hl_CallBackToast = toast_cls
    return toast_cls


_CG_MODULE: Any = None


def _clarify_module() -> Any:
    """The gateway's pending-clarify registry (the adapter-side view of the wait).

    Hermes 1.0.0 moved it to ``approval.clarify_gateway`` and left a generated
    forward-shim behind at ``tools.clarify_gateway`` (the shim re-exports the very
    same module, so both names share one ``_entries`` dict); older Hermes only has
    ``tools.clarify_gateway``.  Resolved lazily — the gateway may not have imported
    it yet when the adapter module loads.
    """
    global _CG_MODULE
    if _CG_MODULE is None:
        for name in ("approval.clarify_gateway", "tools.clarify_gateway"):
            try:
                _CG_MODULE = importlib.import_module(name)
                break
            except Exception:
                _logger.debug(
                    "[fry-cards] clarify gateway module %s unavailable", name, exc_info=True
                )
    return _CG_MODULE


def _pending_entry(clarify_id: str) -> Any:
    """The still-unanswered registry entry for *clarify_id* (None when gone/resolved)."""
    module = _clarify_module()
    if module is None:
        return None
    getter = getattr(module, "get_pending", None)
    if getter is not None:
        try:
            entry = getter(clarify_id)
            if entry is not None:
                return entry
        except Exception:
            _logger.debug(
                "[fry-cards] pending lookup failed for %s", clarify_id, exc_info=True
            )
    try:
        with module._lock:
            return module._entries.get(clarify_id)
    except Exception:
        _logger.debug("[fry-cards] pending lookup failed for %s", clarify_id, exc_info=True)
        return None


# ---------------------------------------------------------------------------
# Card builders
# ---------------------------------------------------------------------------

def flatten_choice(choice: Any) -> str:
    """Unwrap a clarify choice to display text (LLMs emit str or dict)."""
    if choice is None:
        return ""
    if isinstance(choice, str):
        return choice.strip()
    if isinstance(choice, dict):
        for key in ("label", "description", "text", "title"):
            val = choice.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        return ""
    return str(choice).strip()


def build_clarify_card(
    *,
    question: str,
    choices: List[str],
    clarify_id: str,
    multi_select: bool,
    selected: Optional[List[int]] = None,
    show_input: bool = False,
) -> Dict[str, Any]:
    """Build the interactive clarify card JSON (blue header, button rows).

    ``show_input`` flips the card into custom-answer mode: an inline input
    box + submit button (Feishu form container) replaces the "其他" button.
    """
    selected_set = set(selected or [])
    if multi_select:
        option_lines = "\n".join(
            f"{i + 1}. {'☑' if i in selected_set else '⬜'} {c}"
            for i, c in enumerate(choices)
        )
    else:
        option_lines = "\n".join(f"{i + 1}. {c}" for i, c in enumerate(choices))
    body = f"**❓ {question}**"
    if option_lines:
        body += f"\n\n{option_lines}"
    if show_input:
        body += (
            "\n\n<font color='green'>✏️ **已切换自定义输入**：在下方输入框写下你的回答并点"
            "「📤 提交自定义回答」；也可以直接点上面的选项按钮，或在聊天里发消息。</font>"
        )
    elif multi_select:
        hint = "可多选，点选项切换勾选，再点「提交选择」"
        if selected_set:
            hint += f"（已选 {len(selected_set)} 项）"
        body += f"\n\n<font color='grey'>{hint}</font>"
    else:
        body += "\n\n<font color='grey'>点击选项按钮作答，或点「✏️ 其他」后直接回复文字</font>"

    def _btn(label: str, value: Dict[str, Any], btn_type: str = "default") -> dict:
        return {
            "tag": "button",
            "text": {"tag": "plain_text", "content": label},
            "type": btn_type,
            "value": value,
        }

    actions: List[dict] = []
    for idx in range(len(choices)):
        if multi_select:
            actions.append(_btn(
                f"{'☑' if idx in selected_set else '⬜'} {idx + 1}",
                {"hermes_clarify_action": "toggle", "clarify_id": clarify_id, "idx": idx},
                "primary" if idx in selected_set else "default",
            ))
        else:
            actions.append(_btn(
                str(idx + 1),
                {"hermes_clarify_action": "choose", "clarify_id": clarify_id, "idx": idx},
                "primary",
            ))
    if multi_select and selected_set:
        actions.append(_btn(
            f"提交选择({len(selected_set)})",
            {"hermes_clarify_action": "submit", "clarify_id": clarify_id},
            "primary",
        ))
    if not show_input:
        actions.append(_btn(
            "✏️ 其他",
            {"hermes_clarify_action": "other", "clarify_id": clarify_id},
        ))
    elements: List[dict] = [{"tag": "markdown", "content": body}]
    for i in range(0, len(actions), 5):
        elements.append({"tag": "action", "actions": actions[i:i + 5]})
    if show_input:
        elements.append({
            "tag": "form",
            "name": f"hermes_clarify_form_{clarify_id}",
            "elements": [
                {
                    "tag": "input",
                    "name": "hermes_clarify_input",
                    "input_type": "multiline_text",
                    "rows": 2,
                    "auto_resize": True,
                    "max_rows": 5,
                    "required": True,
                    "placeholder": {
                        "tag": "plain_text",
                        "content": "输入你的自定义回答…",
                    },
                    "fallback": {
                        "tag": "fallback_text",
                        "text": {
                            "tag": "plain_text",
                            "content": "当前客户端版本过低，请升级后使用输入框；可直接在聊天中回复文字。",
                        },
                    },
                },
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "📤 提交自定义回答"},
                    "type": "primary",
                    "action_type": "form_submit",
                    "complex_interaction": True,
                    "name": "hermes_clarify_submit",
                    "value": {"hermes_clarify_action": "text_submit", "clarify_id": clarify_id},
                },
            ],
        })
    return {
        # ``update_multi``: the card is shared in a group, so an update (retire) must
        # reach every recipient — same flag the 1.0.0 plugin sets on its own cards.
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {
            "title": {"content": "❓ 需要你选择", "tag": "plain_text"},
            "template": "blue",
        },
        "elements": elements,
    }


def build_resolved_clarify_card(
    *, question: str, response_text: str, user_name: str
) -> Dict[str, Any]:
    return {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {
            "title": {"content": "✅ 已收到你的选择", "tag": "plain_text"},
            "template": "green",
        },
        "elements": [
            {
                "tag": "markdown",
                "content": f"**❓ {question}**\n\n**{user_name}** 选择了：**{response_text}**",
            },
        ],
    }


def build_retired_clarify_card(*, question: str, notice: str) -> dict[str, Any]:
    """Button-less card for a clarify that ended without a click.

    Hermes 1.0.0 retires a clarify card when the wait ends (timeout, typed answer,
    superseding prose) so it stops looking answerable; the fry card replaces the
    upstream one, so it has to retire itself the same way.
    """
    body = f"**❓ {question}**" if question else ""
    if notice:
        body += (f"\n\n{notice}" if body else notice)
    return {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {
            "title": {"content": "⏳ 本次提问已结束", "tag": "plain_text"},
            "template": "grey",
        },
        "elements": [{"tag": "markdown", "content": body or "本次提问已结束"}],
    }


# ---------------------------------------------------------------------------
# Patched methods (plain functions; ``self`` is the FeishuAdapter instance)
# ---------------------------------------------------------------------------

async def send_clarify(
    self: Any,
    chat_id: str,
    question: str,
    choices: Optional[list],
    clarify_id: str,
    session_key: str,
    metadata: Optional[Dict[str, Any]] = None,
) -> Any:
    """Render a clarify prompt as an interactive card with buttons."""
    SendResult = self._hl_SendResult
    if not self._client:
        return SendResult(success=False, error="Not connected")

    flat = [c for c in (flatten_choice(x) for x in (choices or [])) if c]
    if not flat:
        # Open-ended prompt: plain text, gateway text-intercept captures reply.
        return await self.send(
            chat_id=chat_id, content=f"❓ {question}", reply_to=None, metadata=metadata
        )

    is_multi = False
    try:
        _entry = _pending_entry(clarify_id)
        is_multi = bool(_entry and getattr(_entry, "multi_select", False))
    except Exception:
        _logger.debug("[fry-cards] multi_select lookup failed for %s", clarify_id, exc_info=True)

    try:
        card = build_clarify_card(
            question=str(question or ""),
            choices=flat,
            clarify_id=clarify_id,
            multi_select=is_multi,
        )
        response = await self._feishu_send_with_retry(
            chat_id=chat_id,
            msg_type="interactive",
            payload=json.dumps(card, ensure_ascii=False),
            reply_to=None,
            metadata=metadata,
        )
        result = self._finalize_send_result(response, "send_clarify failed")
        if result.success:
            while len(_CLARIFY_STATE) >= _STATE_CAP:
                _old_id = next(iter(_CLARIFY_STATE))
                _CLARIFY_STATE.pop(_old_id, None)
                _CLARIFY_SELECTIONS.pop(_old_id, None)
            _CLARIFY_STATE[clarify_id] = {
                "session_key": session_key,
                "chat_id": chat_id,
                "message_id": result.message_id or "",
                "question": str(question or ""),
                "choices": flat,
                "multi_select": is_multi,
            }
        return result
    except Exception as exc:
        _logger.warning("[fry-cards] send_clarify failed: %s", exc)
        return SendResult(success=False, error=str(exc))


def _empty_trigger_response(self: Any) -> Any:
    if (
        getattr(self, "_hl_P2CardActionTriggerResponse", None) is None
        or getattr(self, "_hl_CallBackCard", None) is None
    ):
        try:
            from lark_oapi.event.callback.model.p2_card_action_trigger import (
                CallBackCard,
                P2CardActionTriggerResponse,
            )
            if getattr(self, "_hl_P2CardActionTriggerResponse", None) is None:
                self._hl_P2CardActionTriggerResponse = P2CardActionTriggerResponse
            if getattr(self, "_hl_CallBackCard", None) is None:
                self._hl_CallBackCard = CallBackCard
        except Exception:
            _logger.debug("[fry-cards] lazy load callback SDK models failed", exc_info=True)
    P2 = getattr(self, "_hl_P2CardActionTriggerResponse", None)
    return P2() if P2 else None


def _callback_card(
    self: Any,
    card_data: Dict[str, Any],
    *,
    toast_type: str = "",
    toast_content: str = "",
) -> Any:
    """Wrap rebuilt card JSON into a sync callback response.

    The in-place card update renders on every client; ``toast`` additionally
    shows a transient popup for the clicking user (immediate click feedback).
    """
    response = _empty_trigger_response(self)
    CallBackCard = self._hl_CallBackCard
    if response is not None and CallBackCard is not None:
        card = CallBackCard()
        card.type = "raw"
        card.data = card_data
        response.card = card
    if toast_content and response is not None:
        CallBackToast = _get_callback_toast(self)
        if CallBackToast is not None:
            toast = CallBackToast()
            toast.type = toast_type or "info"
            toast.content = toast_content
            response.toast = toast
    return response


# ---------------------------------------------------------------------------
# Click authorization (Hermes 1.0.0 gates vs. the old adapter helper)
# ---------------------------------------------------------------------------

def _authorize_clarify_click(
    self: Any,
    *,
    event: Any,
    state: dict[str, Any],
    clarify_id: str,
    open_id: str,
    user_id: str,
) -> tuple[bool, str, str]:
    """Decide whether this click may answer the clarify; returns (allowed, open_id, user_id).

    Hermes 1.0.0 (official feishu plugin): the plugin's own
    ``cards/authz.validate_card_action`` decides — admins/allowlist first, else the
    gateway authorization the inbound message lane gets — and it also matches the
    callback chat against the prompt's chat.  Older Hermes (≤ 0.23.x): the adapter's
    own ``_is_interactive_operator_authorized`` (same admins/allowlist gate).

    A missing helper must NOT fail closed: upstream removed it in 1.0.0, and
    refusing every click would break clarify entirely.
    """
    validate = getattr(self, "_hl_validate_card_action", None)
    if validate is not None:
        try:
            checked = validate(
                self, event=event, state=state, label="clarify", ident=clarify_id
            )
        except Exception:
            _logger.warning(
                "[fry-cards] clarify authorization raised for %s", clarify_id, exc_info=True
            )
            return False, open_id, user_id
        if not checked:
            return False, open_id, user_id
        c_open_id, _chat_id, _user_name, c_user_id, _union_id = checked
        return True, str(c_open_id or open_id), str(c_user_id or user_id)

    checker = getattr(self, "_is_interactive_operator_authorized", None)
    if checker is None:
        _logger.warning(
            "[fry-cards] no operator gate available for clarify %s; trusting the callback",
            clarify_id,
        )
        return True, open_id, user_id
    try:
        allowed = bool(checker(open_id))
    except Exception:
        _logger.warning("[fry-cards] operator check raised for %s", clarify_id, exc_info=True)
        return False, open_id, user_id
    return allowed, open_id, user_id


def _requester_refusal(self: Any, clarify_id: str, actor_id: str) -> str:
    """Hermes 1.0.0's requester-only rule; empty string when it does not apply.

    A clarify belongs to the person it was asked of (or an admin), so another chat
    member may not answer it.  The fry card replaces the upstream card on 1.0.0, so
    it has to keep that rule.  Older Hermes has no ``gateway.approval_actor``.
    """
    if not actor_id:
        return ""
    try:
        from gateway.approval_actor import (  # type: ignore[import-not-found]
            clarify_refusal,
            refusal_text,
        )
    except Exception:
        return ""
    try:
        extra = getattr(getattr(self, "config", None), "extra", None)
        requester = clarify_refusal(clarify_id, actor_id, extra=extra)
    except Exception:
        _logger.warning(
            "[fry-cards] clarify requester check failed for %s", clarify_id, exc_info=True
        )
        return ""
    if not requester:
        return ""
    try:
        return str(refusal_text(requester))
    except Exception:
        return str(requester)


def _toast_only_response(self: Any, toast_type: str, toast_content: str) -> Any:
    """A callback response carrying only a toast — the card on screen stays as it is."""
    response = _empty_trigger_response(self)
    if response is None or not toast_content:
        return response
    CallBackToast = _get_callback_toast(self)
    if CallBackToast is None:
        return response
    toast = CallBackToast()
    toast.type = toast_type or "info"
    toast.content = toast_content
    response.toast = toast
    return response


# ---------------------------------------------------------------------------
# Retire (Hermes 1.0.0 ends a clarify without a click)
# ---------------------------------------------------------------------------

def _build_patch_request(self: Any, message_id: str, card: dict[str, Any]) -> Any:
    """Build a Feishu ``PatchMessageRequest`` for rewriting a sent card.

    The plugin binds the lark-oapi request classes lazily (they are ``None`` until
    Feishu connects), so they are looked up in the adapter's module namespace at
    call time and only imported from the SDK as a fallback.
    """
    module = sys.modules.get(type(self).__module__)
    request_cls = getattr(module, "PatchMessageRequest", None)
    body_cls = getattr(module, "PatchMessageRequestBody", None)
    if request_cls is None or body_cls is None:
        try:
            from lark_oapi.api.im.v1 import (
                PatchMessageRequest,
                PatchMessageRequestBody,
            )

            request_cls = request_cls or PatchMessageRequest
            body_cls = body_cls or PatchMessageRequestBody
        except Exception:
            _logger.debug("[fry-cards] lark SDK patch classes unavailable", exc_info=True)
    content = json.dumps(card, ensure_ascii=False)
    if request_cls is None or body_cls is None:
        return SimpleNamespace(
            message_id=message_id, request_body=SimpleNamespace(content=content)
        )
    body = body_cls.builder().content(content).build()
    return request_cls.builder().message_id(message_id).request_body(body).build()


async def _call_blocking(self: Any, func: Any, *args: Any) -> Any:
    """Run a blocking Feishu SDK call off the event loop."""
    runner = getattr(self, "_run_blocking", None)
    if runner is not None:
        return await runner(func, *args)
    return await asyncio.to_thread(func, *args)


async def retire_clarify_card(self: Any, clarify_id: str, notice: str) -> None:
    """Drop the buttons of a clarify that ended without a click.

    Hermes 1.0.0 calls this when the wait ends (timeout, typed answer, superseded
    by prose, session reset) so the card stops looking answerable.  The fry card
    replaces the upstream one, so it retires itself; the state pop happens before
    the first await, so a click racing this call is refused.
    """
    state = _CLARIFY_STATE.pop(clarify_id, None)
    _CLARIFY_SELECTIONS.pop(clarify_id, None)
    if not state:
        return
    message_id = str(state.get("message_id") or "")
    client = getattr(self, "_client", None)
    if not message_id or client is None:
        return
    card = build_retired_clarify_card(
        question=str(state.get("question") or ""), notice=str(notice or "")
    )
    try:
        request = _build_patch_request(self, message_id, card)
        response = await _call_blocking(self, client.im.v1.message.patch, request)
    except Exception:
        _logger.warning(
            "[fry-cards] retiring clarify card %s failed", clarify_id, exc_info=True
        )
        return
    if response is not None and getattr(response, "success", None) is not None:
        try:
            if not response.success():
                _logger.debug(
                    "[fry-cards] retiring clarify card %s rejected: code=%s",
                    clarify_id,
                    getattr(response, "code", None),
                )
        except Exception:
            _logger.debug("[fry-cards] clarify retire response check failed", exc_info=True)


async def retire_clarify_card_patched(
    self: Any, clarify_id: str, notice: str
) -> None:
    """Retire the fry card, then let the upstream handler retire its own state."""
    await retire_clarify_card(self, clarify_id, notice)
    original = getattr(self, "_hl_orig_retire_clarify_card", None)
    if original is None:
        return
    try:
        await original(clarify_id, notice)
    except Exception:
        _logger.debug("[fry-cards] upstream clarify retire failed", exc_info=True)


def handle_clarify_card_action(
    self: Any, *, event: Any, action_value: Dict[str, Any], loop: Any
) -> Any:
    """Handle a clarify button click: resolve/toggle, return in-place card update."""
    _cg = _clarify_module()
    if _cg is None:
        _logger.warning("[fry-cards] clarify gateway registry unavailable; click ignored")
        return _empty_trigger_response(self)

    clarify_id = str(action_value.get("clarify_id") or "")
    state = _CLARIFY_STATE.get(clarify_id)
    if not state:
        _logger.debug("[fry-cards] Clarify %s already resolved or unknown", clarify_id)
        return _empty_trigger_response(self)

    operator = getattr(event, "operator", None)
    open_id = str(getattr(operator, "open_id", "") or "")
    user_id = str(getattr(operator, "user_id", "") or "")
    # Same gate as update-prompt buttons: interactive callbacks authorize
    # against admins/allowlist, independent of group-message admission
    # policy (which rejects when no rule matches the chat).
    allowed, open_id, user_id = _authorize_clarify_click(
        self, event=event, state=state, clarify_id=clarify_id, open_id=open_id, user_id=user_id
    )
    if not allowed:
        _logger.warning("[fry-cards] Unauthorized clarify click by %s", open_id or "<unknown>")
        return _empty_trigger_response(self)
    callback_chat_id = str(getattr(getattr(event, "context", None), "open_chat_id", "") or "")
    expected_chat_id = str(state.get("chat_id", "") or "")
    if callback_chat_id and expected_chat_id and callback_chat_id != expected_chat_id:
        _logger.warning("[fry-cards] Clarify callback chat mismatch for %s", clarify_id)
        return _empty_trigger_response(self)

    # Hermes 1.0.0 added a requester-only rule on top of the operator gate
    # (gateway.approval_actor.clarify_refusal): a clarify belongs to the person
    # it was asked of, so an unrelated chat member may not answer it. The fry
    # card replaces the upstream card on 1.0.0, so it has to keep that rule.
    refusal = _requester_refusal(self, clarify_id, user_id or open_id)
    if refusal:
        _logger.warning("[fry-cards] Clarify click refused for %s: %s", clarify_id, refusal)
        return _toast_only_response(self, "warning", refusal)

    user_name = self._get_cached_sender_name(open_id) or open_id
    action = str(action_value.get("hermes_clarify_action") or "")
    choices: List[str] = state.get("choices") or []
    question = str(state.get("question") or "")

    if action == "other":
        flipped = False
        try:
            flipped = _cg.mark_awaiting_text(clarify_id)
        except Exception:
            _logger.warning("[fry-cards] mark_awaiting_text failed for %s", clarify_id, exc_info=True)
        if not flipped:
            _CLARIFY_STATE.pop(clarify_id, None)
            _CLARIFY_SELECTIONS.pop(clarify_id, None)
            return _empty_trigger_response(self)
        # Visible click feedback: toast popup + card flips into inline
        # input mode (form container). Text-typing in chat still works.
        card = build_clarify_card(
            question=question, choices=choices, clarify_id=clarify_id,
            multi_select=bool(state.get("multi_select")),
            selected=_CLARIFY_SELECTIONS.get(clarify_id),
            show_input=True,
        )
        return _callback_card(
            self, card,
            toast_type="info",
            toast_content="已切换自定义输入：在卡片输入框填写，或直接在聊天里回复",
        )

    if action == "text_submit":
        text = ""
        try:
            form_value = getattr(getattr(event, "action", None), "form_value", None) or {}
            raw = form_value.get("hermes_clarify_input")
            if isinstance(raw, str):
                text = raw.strip()
        except Exception:
            _logger.debug("[fry-cards] text_submit form_value parse failed", exc_info=True)
        if not text:
            return _callback_card(
                self,
                build_clarify_card(
                    question=question, choices=choices, clarify_id=clarify_id,
                    multi_select=bool(state.get("multi_select")),
                    selected=_CLARIFY_SELECTIONS.get(clarify_id),
                    show_input=True,
                ),
                toast_type="warning",
                toast_content="请先在输入框里写点什么再提交",
            )
        try:
            resolved = _cg.resolve_gateway_clarify(clarify_id, text)
        except Exception:
            _logger.warning("[fry-cards] resolve failed for text_submit %s", clarify_id, exc_info=True)
            resolved = False
        _CLARIFY_STATE.pop(clarify_id, None)
        _CLARIFY_SELECTIONS.pop(clarify_id, None)
        if not resolved:
            return _empty_trigger_response(self)
        try:
            self.resume_typing_for_chat(expected_chat_id or callback_chat_id)
        except Exception:
            _logger.debug("[fry-cards] resume_typing after text_submit failed", exc_info=True)
        _logger.info(
            "clarify custom text resolved (id=%s, text=%r, user=%s)",
            clarify_id, text[:60], user_name,
        )
        return _callback_card(
            self,
            build_resolved_clarify_card(question=question, response_text=text, user_name=user_name),
            toast_type="success",
            toast_content="已提交你的自定义回答",
        )

    if action == "toggle" and state.get("multi_select"):
        try:
            idx = int(action_value.get("idx"))
        except (TypeError, ValueError):
            idx = -1
        if not (0 <= idx < len(choices)):
            return _empty_trigger_response(self)
        sel = _CLARIFY_SELECTIONS.setdefault(clarify_id, [])
        if idx in sel:
            sel.remove(idx)
        else:
            sel.append(idx)
            if len(sel) > 4:
                sel.pop(0)  # choices are capped at 4 by the tool schema
        return _callback_card(self, build_clarify_card(
            question=question, choices=choices, clarify_id=clarify_id,
            multi_select=True, selected=sel,
        ))

    # Single-select "choose" or multi-select "submit" → resolve the wait.
    resolved_text: Optional[str] = None
    display_text = ""
    if action == "choose":
        try:
            idx = int(action_value.get("idx"))
        except (TypeError, ValueError):
            idx = -1
        resolved_text = choices[idx] if 0 <= idx < len(choices) else f"choice {idx + 1}"
        display_text = resolved_text
    elif action == "submit" and state.get("multi_select"):
        sel = sorted(_CLARIFY_SELECTIONS.get(clarify_id) or [])
        picked = [choices[i] for i in sel if 0 <= i < len(choices)]
        if not picked:
            return _empty_trigger_response(self)
        # A multi-select answer is a JSON array (the clarify tool parses it back
        # into a list of labels); a joined string would read as one answer.
        resolved_text = json.dumps(picked, ensure_ascii=False)
        display_text = "、".join(picked)
    if resolved_text is None:
        return _empty_trigger_response(self)

    try:
        resolved = _cg.resolve_gateway_clarify(clarify_id, resolved_text)
    except Exception:
        _logger.warning("[fry-cards] resolve_gateway_clarify failed for %s", clarify_id, exc_info=True)
        resolved = False
    _CLARIFY_STATE.pop(clarify_id, None)
    _CLARIFY_SELECTIONS.pop(clarify_id, None)
    if not resolved:
        _logger.info("[fry-cards] Clarify %s already expired/timed out; click ignored", clarify_id)
        return _empty_trigger_response(self)

    # Unblock the agent thread's typing pause (mirrors the gateway's text
    # intercept path, which resumes typing after resolving).
    try:
        self.resume_typing_for_chat(expected_chat_id or callback_chat_id)
    except Exception:
        _logger.debug("[fry-cards] resume_typing after clarify failed", exc_info=True)

    _logger.info(
        "clarify button resolved (id=%s, choice=%r, user=%s)",
        clarify_id, display_text[:60], user_name,
    )
    return _callback_card(self, build_resolved_clarify_card(
        question=question, response_text=display_text, user_name=user_name,
    ))


def _on_card_action_trigger_patched(self: Any, data: Any) -> Any:
    """Wrap the adapter's card-action router; intercept clarify buttons.

    Every click carrying the clarify action key is handled here — including one
    for a clarify that is already resolved or retired.  On Hermes 1.0.0 the
    upstream router would otherwise answer it from its own (empty) clarify state
    and rewrite the card as "expired", undoing the fry card's own resolution.
    """
    try:
        event = getattr(data, "event", None)
        action = getattr(event, "action", None)
        action_value = getattr(action, "value", {}) or {}
        if (
            isinstance(action_value, dict)
            and action_value.get("hermes_clarify_action")
        ):
            return self._hl_handle_clarify(
                event=event, action_value=action_value, loop=self._loop
            )
    except Exception:
        _logger.warning("[fry-cards] clarify routing failed; falling through", exc_info=True)
    return self._hl_orig_card_action_trigger(data)


# ---------------------------------------------------------------------------
# Approval card gate fix + click feedback (Hermes core bug, patched at runtime)
# ---------------------------------------------------------------------------
#
# Hermes's ``_handle_approval_card_action`` gates button clicks with
# ``_allow_group_message`` — the group-message *admission* policy.  On
# deployments without per-chat rules (empty allowlist / admin_only default)
# it rejects every human click: the card never updates, nothing is
# resolved, and the user sees "click does nothing".  The async resolver
# ``_resolve_approval`` already re-gates with the correct
# ``_is_interactive_operator_authorized`` check, so the sync gate is both
# wrong AND redundant.  We bypass it only for operators who pass the
# correct gate (thread-local, no cross-thread races), and add toast
# feedback for resolved / expired / unauthorized clicks.

import threading as _threading

_APPROVAL_BYPASS = _threading.local()
_APPROVAL_TOASTS = {
    "once": ("success", "✅ 已允许本次执行，命令继续"),
    "session": ("success", "✅ 已允许（本会话内同类命令自动放行）"),
    "always": ("success", "✅ 已永久允许该类命令"),
    "deny": ("warning", "🚫 已拒绝该命令"),
}


def _approval_choice_from_value(action_value: Dict[str, Any]) -> str:
    action = str(action_value.get("hermes_action") or "")
    if action == "approve_once":
        return "once"
    if action == "approve_session":
        return "session"
    if action == "approve_always":
        return "always"
    return "deny"


def handle_approval_card_action_patched(
    self: Any, *, event: Any, action_value: Dict[str, Any], loop: Any
) -> Any:
    """Gate approval clicks with the interactive-operator check + toast feedback."""
    approval_id = action_value.get("approval_id")
    state = (
        getattr(self, "_approval_state", {}).get(approval_id)
        if approval_id is not None
        else None
    )
    if approval_id is not None and state is None:
        # Stale card: already resolved elsewhere or timed out. Give the
        # click a visible answer instead of silence (toast only — an empty
        # card payload would blank the original message on some clients).
        response = _empty_trigger_response(self)
        CallBackToast = _get_callback_toast(self)
        if response is not None and CallBackToast is not None:
            toast = CallBackToast()
            toast.type = "warning"
            toast.content = "⌛ 该审批已过期或已被处理，无需再点"
            response.toast = toast
        return response

    operator = getattr(event, "operator", None)
    open_id = str(getattr(operator, "open_id", "") or "")
    # Fail-closed: any error inside the gate must NOT grant the bypass.
    # (The gate itself returns True for an unconfigured deployment — that is
    # upstream's documented "no admins == unrestricted" semantics, not ours.)
    try:
        authorized = bool(self._is_interactive_operator_authorized(open_id))
    except Exception:
        _logger.warning(
            "[fry-cards] approval gate raised; denying click (fail-closed)",
            exc_info=True,
        )
        authorized = False

    if authorized:
        _APPROVAL_BYPASS.active = True
    try:
        response = self._hl_orig_approval_handler(
            event=event, action_value=action_value, loop=loop
        )
    finally:
        if authorized:
            _APPROVAL_BYPASS.active = False

    if not authorized:
        return _callback_card(
            self, {}, toast_type="error",
            toast_content="⛔ 你没有权限操作此审批",
        )

    # Original built a resolved-card response → attach completion toast.
    if response is not None and getattr(response, "card", None) is not None:
        choice = _approval_choice_from_value(action_value)
        toast_type, toast_content = _APPROVAL_TOASTS.get(
            choice, ("info", "审批已处理")
        )
        CallBackToast = _get_callback_toast(self)
        if CallBackToast is not None and getattr(response, "toast", None) is None:
            toast = CallBackToast()
            toast.type = toast_type
            toast.content = toast_content
            response.toast = toast
    return response


def _allow_group_message_patched(
    self: Any, sender_id: Any, chat_id: str = "", *, is_bot: bool = False
) -> bool:
    """Group-admission gate with a thread-local approval bypass."""
    if getattr(_APPROVAL_BYPASS, "active", False):
        return True
    return self._hl_orig_allow_group_message(
        sender_id, chat_id, is_bot=is_bot
    )


# ---------------------------------------------------------------------------
# Patch application
# ---------------------------------------------------------------------------

def apply_patch(
    cls: Any,
    *,
    SendResult: Any,
    CallBackCard: Any = None,
    P2CardActionTriggerResponse: Any = None,
    ValidateCardAction: Any = None,
) -> bool:
    """Monkey-patch clarify card support onto FeishuAdapter.

    Called from the marker block injected at the end of adapter.py with the
    class and its module-level SDK names (resolved at import time, no
    sys.modules assumptions).  ``ValidateCardAction`` is the plugin's own
    ``cards/authz.validate_card_action`` — present since Hermes 1.0.0's official
    feishu plugin, absent on older Hermes (which gates clicks with
    ``_is_interactive_operator_authorized`` instead).  Idempotent; returns True
    when applied.
    """
    if cls is None or getattr(cls, "_hl_clarify_patched", False):
        return cls is not None and bool(getattr(cls, "_hl_clarify_patched", False))

    cls._hl_clarify_patched = True
    cls._hl_SendResult = SendResult
    cls._hl_CallBackCard = CallBackCard
    cls._hl_P2CardActionTriggerResponse = P2CardActionTriggerResponse
    cls._hl_CallBackToast = _TOAST_UNLOADED
    # ``staticmethod`` keeps the plain function unbound: the plugin's helper takes
    # the adapter as its first argument, and an instance attribute lookup would
    # otherwise bind ``self`` to it.
    cls._hl_validate_card_action = (
        staticmethod(ValidateCardAction) if ValidateCardAction is not None else None
    )
    cls._hl_orig_card_action_trigger = cls._on_card_action_trigger
    # Approval gate fix: wrap the original handler + group-admission gate.
    # Both are instance methods on the real adapter; guard with getattr for
    # test stubs that only carry the clarify-side methods.
    #
    # Hermes 1.0.0 的官方 feishu 插件自己校验点击者（cards/authz.py 的
    # validate_card_action / is_operator_authorized），审批点击不再经过
    # _allow_group_message 群准入门，_is_interactive_operator_authorized 也随之消失。
    # 那时这个补丁的前提不成立：复核 helper 缺失会走 fail-closed，把每一次合法点击
    # 都拒掉。所以只在旧门还在时才接管审批处理器。
    if hasattr(cls, "_handle_approval_card_action") and hasattr(
        cls, "_is_interactive_operator_authorized"
    ):
        cls._hl_orig_approval_handler = cls._handle_approval_card_action
        cls._handle_approval_card_action = handle_approval_card_action_patched
        if hasattr(cls, "_allow_group_message"):
            cls._hl_orig_allow_group_message = cls._allow_group_message
            cls._allow_group_message = _allow_group_message_patched
    elif hasattr(cls, "_handle_approval_card_action"):
        _logger.info(
            "[fry-cards] upstream validates card operators itself; approval gate patch skipped"
        )
    # Hermes 1.0.0 retires a clarify card when the wait ends without a click.
    # The fry card replaces the upstream one, so it retires itself (the upstream
    # handler still runs, for its own state).
    if hasattr(cls, "retire_clarify_card"):
        cls._hl_orig_retire_clarify_card = cls.retire_clarify_card
        cls.retire_clarify_card = retire_clarify_card_patched
    cls.send_clarify = send_clarify
    cls._hl_handle_clarify = handle_clarify_card_action
    cls._on_card_action_trigger = _on_card_action_trigger_patched
    _logger.info("[fry-cards] clarify button patch applied to FeishuAdapter")
    return True
