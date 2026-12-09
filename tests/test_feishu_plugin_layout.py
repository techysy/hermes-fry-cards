"""Hermes 1.0.0 的飞书插件布局适配（clarify 补丁的落点与启用条件）。

Hermes 1.0.0 把飞书适配器从 core 挪进了独立官方插件仓 ``hermes-official-plugins``
的 ``feishu/`` 子目录（catalog 条目 ``plugin-catalog/feishu.yaml``：``subdir: feishu``），
插件装进 ``$HERMES_HOME/plugins/feishu/``；core 自此不再自带 ``plugins/platforms/feishu``。

该插件 2.x 同时自带两样东西，正好落在本插件补丁的两个前提上：

* ``adapter_choice_cards.py`` 的 ``FeishuChoiceCardsMixin.send_clarify`` —— 原生 clarify
  卡片（编号按钮 + 「其他」）。fry 版卡片（多选勾选 + 卡内输入框）仍然保留，在运行时
  把上游实现盖掉，所以补丁照旧要装在这一代适配器上。
* 审批点击不再走 ``_allow_group_message`` 群准入门，改由 ``validate_card_action`` /
  ``approval_refusal`` 判定；``_is_interactive_operator_authorized`` 这个 helper 随之消失。
  补丁若照旧接管，就会因为复核 helper 缺失而 fail-closed，把每一次合法点击都拒掉。

本文件用两套夹具复刻这两种适配器形态，锁住补丁的判定口径。
"""

from __future__ import annotations

from pathlib import Path

from hermes_fry_cards import clarify
from hermes_fry_cards.patcher import (
    ClarifyPatcher,
)

# ---------------------------------------------------------------------------
# 夹具：两种适配器形态
# ---------------------------------------------------------------------------

_LEGACY_ADAPTER = '''
"""旧版 core 内置的飞书适配器 (Hermes ≤ 0.23.x 形态)."""

from gateway.platforms.base import SendResult


class FeishuAdapter:
    async def _feishu_send_with_retry(self, **kwargs):  # pragma: no cover - 形态夹具
        ...

    def _send_result(self):  # pragma: no cover - 形态夹具
        return SendResult

    def _finalize_send_result(self, response, message):  # pragma: no cover - 形态夹具
        ...

    def _is_interactive_operator_authorized(self, open_id: str) -> bool:
        return True

    def _allow_group_message(self, sender_id, chat_id="", *, is_bot=False) -> bool:
        return True

    def _handle_approval_card_action(self, *, event, action_value, loop):
        if not self._allow_group_message(event.operator.open_id, action_value.get("chat_id", "")):
            return None
        return "approved"

    def _on_card_action_trigger(self, data):  # pragma: no cover - 形态夹具
        ...
'''

_PLUGIN_ADAPTER = '''
"""Hermes 1.0.0 官方 feishu 插件的适配器 (adapter.py 形态)."""

from gateway.platforms.base import SendResult

from .cards import validate_card_action


class FeishuAdapter:
    async def _feishu_send_with_retry(self, **kwargs):  # pragma: no cover - 形态夹具
        ...

    def _send_result(self):  # pragma: no cover - 形态夹具
        return SendResult

    def _finalize_send_result(self, response, message):  # pragma: no cover - 形态夹具
        ...

    def _handle_approval_card_action(self, *, event, action_value, loop):
        checked = validate_card_action(self, event=event, state=state, label="approval", ident=ident)
        if checked is None:
            return None
        return "approved"

    def _on_card_action_trigger(self, data):  # pragma: no cover - 形态夹具
        ...
'''

# 1.0.0 官方插件里 clarify 实现在同包的另一个模块（adapter_choice_cards.py）
_PLUGIN_CHOICE_CARDS = '''
"""Hermes 1.0.0 官方 feishu 插件的 clarify 卡片 mixin."""


class FeishuChoiceCardsMixin:
    async def send_clarify(self, chat_id, question, choices, clarify_id, session_key, metadata=None):
        return "clarify card"

    def _handle_clarify_card_action(self, *, event, action_value, loop):
        ...

    async def retire_clarify_card(self, clarify_id, notice):
        ...
'''


def _write_package(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        (root / name).write_text(text, encoding="utf-8")
    return root / "adapter.py"


# ---------------------------------------------------------------------------
# 落点：路径解析
# ---------------------------------------------------------------------------


def test_adapter_candidates_cover_core_and_official_plugin_layouts(tmp_path: Path, monkeypatch) -> None:
    """1.0.0 的官方插件落在 ``$HERMES_HOME/plugins/feishu/``，旧 core 布局仍要认."""
    import hermes_fry_cards.patcher as patcher

    home = tmp_path / "home"
    (home / "plugins" / "feishu").mkdir(parents=True)
    (home / "plugins" / "feishu" / "adapter.py").write_text("", encoding="utf-8")
    code_root = tmp_path / "hermes-agent"
    (code_root / "plugins" / "platforms" / "feishu").mkdir(parents=True)
    (code_root / "plugins" / "platforms" / "feishu" / "adapter.py").write_text("", encoding="utf-8")
    monkeypatch.setattr(patcher, "hermes_home", lambda: home)
    monkeypatch.setattr(patcher, "_code_roots", lambda: [code_root])

    candidates = patcher._feishu_adapter_candidates()
    assert home / "plugins" / "feishu" / "adapter.py" in candidates
    assert code_root / "plugins" / "platforms" / "feishu" / "adapter.py" in candidates


def test_default_adapter_path_prefers_core_layout_then_official_plugin(tmp_path: Path, monkeypatch) -> None:
    import hermes_fry_cards.patcher as patcher

    home = tmp_path / "home"
    plugin_dir = home / "plugins" / "feishu"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "adapter.py").write_text("", encoding="utf-8")
    monkeypatch.setattr(patcher, "hermes_home", lambda: home)
    monkeypatch.setattr(patcher, "_code_roots", lambda: [])

    assert patcher._default_feishu_adapter_path() == plugin_dir / "adapter.py"


# ---------------------------------------------------------------------------
# 启用条件：上游原生实现 vs 旧门
# ---------------------------------------------------------------------------


def test_legacy_adapter_still_needs_the_approval_helper(tmp_path: Path) -> None:
    """旧版 Hermes 的审批点击仍走群准入门 —— 补丁继续接管，复核 helper 仍是硬要求."""
    adapter = _write_package(tmp_path / "legacy", {"adapter.py": _LEGACY_ADAPTER})
    patcher = ClarifyPatcher(adapter_path=adapter)

    assert patcher.approval_gate_needs_helper() is True
    assert patcher.native_clarify_modules() == []
    patcher.verify_target()  # 不抛异常：旧布局下补丁照常安装


def test_plugin_adapter_drops_the_approval_helper_requirement(tmp_path: Path) -> None:
    """1.0.0 官方插件自己校验操作者 —— 复核 helper 没了，补丁不能再按旧门接管."""
    adapter = _write_package(
        tmp_path / "plugin",
        {"adapter.py": _PLUGIN_ADAPTER, "adapter_choice_cards.py": _PLUGIN_CHOICE_CARDS},
    )
    patcher = ClarifyPatcher(adapter_path=adapter)

    assert patcher.approval_gate_needs_helper() is False


def test_plugin_adapter_with_native_clarify_is_still_patched(tmp_path: Path) -> None:
    """上游自带 clarify 实现 → fry 版仍然保留（运行时盖掉上游实现），补丁照装."""
    adapter = _write_package(
        tmp_path / "plugin",
        {"adapter.py": _PLUGIN_ADAPTER, "adapter_choice_cards.py": _PLUGIN_CHOICE_CARDS},
    )
    patcher = ClarifyPatcher(adapter_path=adapter)

    assert patcher.native_clarify_modules() == ["adapter_choice_cards.py"]
    patcher.verify_target()  # 不抛异常：fry 版卡片要接管 1.0.0 的 clarify


def test_native_clarify_is_detected_in_the_adapter_module_itself(tmp_path: Path) -> None:
    """旧 core 布局里 send_clarify 直接写在 adapter.py 上时也要认出来."""
    adapter = _write_package(
        tmp_path / "inline",
        {"adapter.py": _LEGACY_ADAPTER + "\n\nasync def send_clarify(self, **kwargs):\n    ...\n"},
    )
    patcher = ClarifyPatcher(adapter_path=adapter)

    assert patcher.native_clarify_modules() == ["adapter.py"]
    patcher.verify_target()


def test_injected_block_hands_the_plugin_gate_to_the_patch() -> None:
    """注入块必须把插件自己的 validate_card_action 交给补丁（1.0.0 的点击者校验）."""
    from hermes_fry_cards.patcher import _CLARIFY_BLOCK

    assert 'ValidateCardAction=globals().get("validate_card_action")' in _CLARIFY_BLOCK


def test_apply_patch_wires_the_plugin_gate_and_the_retire() -> None:
    """补丁要接上上游的点击校验，并接管 1.0.0 的退卡钩子."""
    calls: list = []

    def validate_card_action(adapter, *, event, state, label, ident):
        calls.append((adapter, label, ident))
        return ("ou_boss", "oc_test", "tester", "u_boss", "on_boss")

    class Target:
        def _on_card_action_trigger(self, data):  # pragma: no cover - 形态夹具
            return "orig"

        async def retire_clarify_card(self, clarify_id, notice):
            calls.append(("upstream-retire", clarify_id, notice))

    assert clarify.apply_patch(
        Target,
        SendResult=object,
        ValidateCardAction=validate_card_action,
    )
    # 取到的必须是未绑定的原函数（插件的 helper 第一个参数是 adapter）
    gate = Target._hl_validate_card_action
    assert gate(Target(), event=None, state={}, label="clarify", ident="c1") is not None
    assert calls and calls[0][1] == "clarify"
    # 退卡钩子被接管（先退 fry 卡片，再让上游退它自己的状态）
    assert Target.retire_clarify_card is clarify.retire_clarify_card_patched


# ---------------------------------------------------------------------------
# 运行时：审批补丁在缺 helper 时不得接管（否则 fail-closed 拒掉所有点击）
# ---------------------------------------------------------------------------


def test_apply_patch_leaves_approval_handler_alone_without_helper() -> None:
    """1.0.0 形态的适配器上，审批处理器保持上游实现，不被插件接管."""

    class Target:
        def _on_card_action_trigger(self, data):  # pragma: no cover - 形态夹具
            return "orig"

        def _handle_approval_card_action(self, *, event, action_value, loop):
            return "upstream"

    assert clarify.apply_patch(Target, SendResult=object)
    assert Target._handle_approval_card_action.__name__ == "_handle_approval_card_action"
    assert Target()._handle_approval_card_action(event=None, action_value={}, loop=None) == "upstream"


def test_apply_patch_still_wires_the_approval_gate_when_helper_exists() -> None:
    """旧版 Hermes 形态：补丁继续接管审批处理器（复核 + 放行 + toast）."""

    class Target:
        def _on_card_action_trigger(self, data):  # pragma: no cover - 形态夹具
            return "orig"

        def _handle_approval_card_action(self, *, event, action_value, loop):
            return "upstream"

        def _is_interactive_operator_authorized(self, open_id: str) -> bool:
            return True

        def _allow_group_message(self, sender_id, chat_id="", *, is_bot=False) -> bool:
            return False

    assert clarify.apply_patch(Target, SendResult=object)
    assert Target._handle_approval_card_action is clarify.handle_approval_card_action_patched
    assert Target._allow_group_message is clarify._allow_group_message_patched
