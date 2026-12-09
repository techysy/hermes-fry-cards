"""Injector compatibility against the real Hermes v1.0.0 sources.

Hermes 1.0.0 keeps the modular gateway layout (``gateway/run_turn.py`` +
``gateway/run_turn_runner.py`` + …) but moved several things the patcher keys on:

* the queued-follow-up branch no longer binds a ``was_interrupted`` variable — it reads
  ``result.get("interrupted")`` inline — so the interrupt hook must fall back to the
  result dict instead of the (now missing) local;
* the Feishu platform adapter left core entirely and became the official
  ``hermes-official-plugins`` ``feishu`` plugin (see ``test_feishu_plugin_layout.py``),
  which is what the clarify patcher has to find.

These tests run the real patcher over the actual ``gateway/*.py`` and
``cron/scheduler_delivery.py`` files from the ``v1.0.0`` release, so a Hermes bump that
moves an injection anchor fails here rather than at runtime on a live gateway.

Source resolution follows the same convention as ``test_patcher_real_v023.py``: prefer the
local install, else fetch a **pinned tag** (never a moving branch), else skip.
"""

from __future__ import annotations

import ast
import shutil
import urllib.request
from pathlib import Path

import pytest

from hermes_fry_cards.patcher import (
    MARKERS,
    MK_CRON_DELIVER,
    MK_INTERRUPT,
    OPTIONAL_HOOKS,
    CronPatcher,
    Patcher,
)

_HERMES_TAG = "v1.0.0"
_RAW_ROOT = f"https://raw.githubusercontent.com/NousResearch/hermes-agent/{_HERMES_TAG}"

_HERMES_HOME = Path.home() / ".hermes" / "hermes-agent"
SAMPLES_DIR = Path(__file__).parent / "samples" / f"modular_{_HERMES_TAG}"

# 每模块里必须存在的符号（用来确认下载到的是未打补丁的对应版本源码）
_REQUIRED_SYMBOL = {
    "run_inbound.py": "async def _handle_message",
    "run_turn.py": "_run_agent_queued_followup",
    "run_turn_runner.py": "_run_agent",
    "run_busy.py": "_handle_active_session_busy_message",
    "run_background.py": "_run_background_task",
    "run_turn_progress.py": "progress_callback",
    "run_turn_persistence.py": "hooks.emit",
    "run_notifications.py": "_inject_watch_notification",
}


def _marker_name(begin: str) -> str:
    """``# HERMES_LARK_BUSY_ACK_BEGIN`` → ``busy_ack``（与 OPTIONAL_HOOKS 同键）."""
    return begin.removeprefix("# HERMES_LARK_").removesuffix("_BEGIN").lower()


def _is_pristine(path: Path) -> bool:
    if not path.exists() or path.stat().st_size == 0:
        return False
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    required = _REQUIRED_SYMBOL.get(path.name)
    if required is None:
        return "HERMES_LARK" not in source
    return "HERMES_LARK" not in source and required in source


def _ensure_sample(rel: str) -> Path:
    """取一份未打补丁的 v1.0.0 源码（本地安装优先，否则按固定 tag 下载）."""
    local = _HERMES_HOME / rel
    if _is_pristine(local):
        return local

    SAMPLES_DIR.mkdir(parents=True, exist_ok=True)
    dest = SAMPLES_DIR / Path(rel).name
    if _is_pristine(dest):
        return dest
    dest.unlink(missing_ok=True)
    dest.with_name(dest.name + ".hermes_lark.bak").unlink(missing_ok=True)

    try:
        urllib.request.urlretrieve(f"{_RAW_ROOT}/{rel}", dest)
    except Exception as exc:
        pytest.skip(f"{rel} not available locally and download failed: {exc}")
    if not _is_pristine(dest):
        dest.unlink(missing_ok=True)
        pytest.skip(f"{rel} download returned empty or already-patched file")
    return dest


@pytest.fixture()
def real_v100(tmp_path: Path) -> dict[str, Path]:
    paths = {
        "inbound": tmp_path / "run_inbound.py",
        "turn": tmp_path / "run_turn.py",
        "runner": tmp_path / "run_turn_runner.py",
        "busy": tmp_path / "run_busy.py",
        "background": tmp_path / "run_background.py",
        "progress": tmp_path / "run_turn_progress.py",
        "persistence": tmp_path / "run_turn_persistence.py",
        "notifications": tmp_path / "run_notifications.py",
    }
    for key, rel in (
        ("inbound", "gateway/run_inbound.py"),
        ("turn", "gateway/run_turn.py"),
        ("runner", "gateway/run_turn_runner.py"),
        ("busy", "gateway/run_busy.py"),
        ("background", "gateway/run_background.py"),
        ("progress", "gateway/run_turn_progress.py"),
        ("persistence", "gateway/run_turn_persistence.py"),
        ("notifications", "gateway/run_notifications.py"),
    ):
        shutil.copy2(_ensure_sample(rel), paths[key])
    return paths


@pytest.fixture()
def cron_v100(tmp_path: Path) -> Path:
    dest = tmp_path / "scheduler_delivery.py"
    shutil.copy2(_ensure_sample("cron/scheduler_delivery.py"), dest)
    return dest


def test_every_injection_anchor_exists_in_v100(real_v100: dict[str, Path]) -> None:
    """All injection targets must be discovered and verified in Hermes v1.0.0."""
    Patcher(modular_paths=real_v100).verify_target()


def test_apply_is_valid_python_and_installs_each_marker_once_in_v100(
    real_v100: dict[str, Path],
) -> None:
    patcher = Patcher(modular_paths=real_v100)
    patcher.apply()

    assert patcher.is_fully_patched()
    for path in real_v100.values():
        ast.parse(path.read_text(encoding="utf-8"))

    combined = "\n".join(p.read_text(encoding="utf-8") for p in real_v100.values())
    for begin, end in MARKERS:
        if _marker_name(begin) in OPTIONAL_HOOKS and combined.count(begin) == 0:
            continue
        assert combined.count(begin) == 1, f"{begin} installed {combined.count(begin)}x"
        assert combined.count(end) == 1, f"{end} installed {combined.count(end)}x"


def test_interrupt_hook_falls_back_to_result_when_was_interrupted_is_gone(
    real_v100: dict[str, Path],
) -> None:
    """v1.0.0 dropped the ``was_interrupted`` local — the hook must read ``result`` instead.

    The upstream branch now checks ``result.get("interrupted")`` inline, so the injected
    hook's ``locals().get('was_interrupted')`` is always ``None`` there; without the
    result fallback the interrupt redirect would never fire.
    """
    source = real_v100["turn"].read_text(encoding="utf-8")
    assert "was_interrupted = " not in source, (
        "Hermes v1.0.0 still binds was_interrupted — the fallback is no longer needed "
        "(re-check the interrupt hook before removing it)"
    )

    patcher = Patcher(modular_paths=real_v100)
    patcher.apply()
    patched = real_v100["turn"].read_text(encoding="utf-8")
    assert MK_INTERRUPT in patched
    assert "_lark_result = locals().get('result')" in patched
    assert "_lark_result.get('interrupted')" in patched


def test_apply_is_idempotent_and_remove_restores_in_v100(real_v100: dict[str, Path]) -> None:
    originals = {k: p.read_text(encoding="utf-8") for k, p in real_v100.items()}
    patcher = Patcher(modular_paths=real_v100)

    patcher.apply()
    installed = {k: p.read_text(encoding="utf-8") for k, p in real_v100.items()}
    patcher.apply()
    assert installed == {k: p.read_text(encoding="utf-8") for k, p in real_v100.items()}

    patcher.remove()
    assert originals == {k: p.read_text(encoding="utf-8") for k, p in real_v100.items()}


def test_cron_hook_applies_in_v100(cron_v100: Path) -> None:
    """The cron delivery hook must still land in v1.0.0's modular cron module."""
    patcher = CronPatcher(cron_path=cron_v100)
    patcher.verify_target()
    patcher.apply()

    assert patcher.is_patched()
    assert MK_CRON_DELIVER in cron_v100.read_text(encoding="utf-8")
    ast.parse(cron_v100.read_text(encoding="utf-8"))
