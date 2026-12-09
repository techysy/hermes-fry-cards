"""CLI 入口: python -m hermes_fry_cards [install|uninstall|status|verify]。"""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .patcher import ClarifyPatcher, CronPatcher, Patcher

_logger = logging.getLogger("hermes_fry_cards")


def main() -> int:
    args = sys.argv[1:]
    if not args:
        _print_usage()
        return 0

    cmd = args[0]
    if cmd == "studio":
        return _cmd_studio(args[1:])
    commands = _commands()
    handler = commands.get(cmd)
    if handler is not None:
        return handler()

    print(f"Unknown command: {cmd}")
    _print_usage()
    return 1


def _cmd_studio(argv: list[str]) -> int:
    """启动可视化配置工作坊（stdlib HTTP，默认 0.0.0.0:8765，本机 http://127.0.0.1:8765）."""
    host = "0.0.0.0"
    port = 8765
    open_browser = True
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("-h", "--help"):
            print("Usage: python -m hermes_fry_cards studio [--host HOST] [--port PORT] [--no-browser]")
            return 0
        if arg == "--host" and i + 1 < len(argv):
            host = argv[i + 1]
            i += 2
            continue
        if arg == "--port" and i + 1 < len(argv):
            try:
                port = int(argv[i + 1])
            except ValueError:
                print(f"Invalid port: {argv[i + 1]}")
                return 1
            if not 0 <= port <= 65535:
                print(f"Port out of range: {port}")
                return 1
            i += 2
            continue
        if arg == "--no-browser":
            open_browser = False
            i += 1
            continue
        print(f"Unknown studio option: {arg}")
        print("Usage: python -m hermes_fry_cards studio [--host HOST] [--port PORT] [--no-browser]")
        return 1
    from .studio.server import run_studio_server

    return run_studio_server(host, port, open_browser=open_browser)


def _commands() -> dict[str, Callable[[], int]]:
    return {
        "install": _cmd_install,
        "uninstall": _cmd_uninstall,
        "restore": _cmd_restore,
        "status": _cmd_status,
        "verify": _cmd_verify,
    }


def _print_usage() -> None:
    print("Usage: python -m hermes_fry_cards <command>")
    print()
    print("Commands:")
    print("  install    Apply AST patch to gateway/run.py and cron/scheduler.py")
    print("  uninstall  Remove AST patch")
    print("  restore    Restore from backup")
    print("  status     Show current patch status")
    print("  verify     Verify compatibility without patching")
    print("  studio     Launch visual config studio (http://127.0.0.1:8765, binds 0.0.0.0)")


def _get_patcher() -> Patcher | None:
    from .patcher import Patcher, PatcherError

    try:
        return Patcher()
    except PatcherError as e:
        print(f"Error: {e}")
        return None


def _get_cron_patcher() -> CronPatcher | None:
    from .patcher import CronPatcher, PatcherError

    try:
        return CronPatcher()
    except PatcherError as e:
        _logger.debug("cron patcher unavailable: %s", e)
        return None


def _get_clarify_patcher() -> ClarifyPatcher | None:
    from .patcher import ClarifyPatcher, PatcherError

    try:
        return ClarifyPatcher()
    except PatcherError as e:
        _logger.debug("clarify patcher unavailable: %s", e)
        return None


def _cmd_install() -> int:
    patcher = _get_patcher()
    if patcher is None:
        return 1

    if patcher.is_fully_patched():
        print("Already patched.")
    else:
        print("Verifying target compatibility...")
        try:
            patcher.verify_target()
        except Exception as e:
            print(f"Verification failed: {e}")
            return 1
        print("Target compatible.")

        print("Applying patch...")
        try:
            patcher.apply()
        except Exception as e:
            print(f"Patch failed: {e}")
            return 1
        print("Patch applied successfully.")

    cron_patcher = _get_cron_patcher()
    if cron_patcher is not None and not cron_patcher.is_patched():
        try:
            cron_patcher.verify_target()
            cron_patcher.apply()
            print("Cron hook applied.")
        except Exception as e:
            print(f"Cron hook skipped: {e}")

    clarify_patcher = _get_clarify_patcher()
    if clarify_patcher is not None and not clarify_patcher.is_patched():
        try:
            clarify_patcher.verify_target()
            clarify_patcher.apply()
            print("Clarify button hook applied.")
        except Exception as e:
            print(f"Clarify button hook skipped: {e}")

    return 0


def _cmd_uninstall() -> int:
    patcher = _get_patcher()
    if patcher is None:
        return 1

    clarify_patcher = _get_clarify_patcher()
    if clarify_patcher is not None and clarify_patcher.is_patched():
        try:
            clarify_patcher.remove()
            print("Clarify button hook removed.")
        except Exception as e:
            print(f"Clarify button hook remove failed: {e}")

    cron_patcher = _get_cron_patcher()
    if cron_patcher is not None and cron_patcher.is_patched():
        try:
            cron_patcher.remove()
            print("Cron hook removed.")
        except Exception as e:
            print(f"Cron hook remove failed: {e}")

    if not patcher.is_patched():
        print("Not patched.")
        return 0

    print("Removing patch...")
    try:
        patcher.remove()
    except Exception as e:
        print(f"Remove failed: {e}")
        return 1
    print("Patch removed.")
    return 0


def _cmd_restore() -> int:
    patcher = _get_patcher()
    if patcher is None:
        return 1

    cron_patcher = _get_cron_patcher()
    if cron_patcher is not None:
        try:
            cron_patcher.restore()
            print("Cron hook restored.")
        except Exception:
            pass

    clarify_patcher = _get_clarify_patcher()
    if clarify_patcher is not None:
        try:
            clarify_patcher.restore()
            print("Clarify button hook restored.")
        except Exception:
            pass

    print("Restoring from backup...")
    try:
        patcher.restore()
    except Exception as e:
        print(f"Restore failed: {e}")
        return 1
    print("Restored.")
    return 0


def _cmd_status() -> int:
    patcher = _get_patcher()
    if patcher is None:
        return 1

    patched = patcher.is_patched()
    print(f"Patched: {'yes' if patched else 'no'}")
    print(f"Target:  {patcher.run_path}")

    if patched:
        for begin, found in patcher.marker_status().items():
            label = begin.replace("# HERMES_LARK_", "").replace("_BEGIN", "").lower()
            print(f"  {label}: {'installed' if found else 'missing'}")

    cron_patcher = _get_cron_patcher()
    if cron_patcher is not None:
        print(f"Cron hook: {'installed' if cron_patcher.is_patched() else 'not installed'}")

    clarify_patcher = _get_clarify_patcher()
    if clarify_patcher is not None:
        patched = clarify_patcher.is_patched()
        print(f"Clarify button hook: {'installed' if patched else 'not installed'}")
        native = clarify_patcher.native_clarify_modules()
        if native:
            print(
                f"  (Hermes ships its own clarify implementation: {', '.join(native)}"
                " — the fry card overrides it at runtime)"
            )

    # Match the Hermes gateway launcher, which loads profile credentials from
    # ``$HERMES_HOME/.env`` before constructing adapters.  A bare plugin CLI
    # process otherwise reports valid persisted credentials as missing.
    from dotenv import load_dotenv  # type: ignore[import-not-found]

    from .config import Config, hermes_home

    load_dotenv(hermes_home() / ".env", override=False)

    cfg = Config()
    print(f"Config streaming.enabled: {cfg.enabled}")
    print(f"Feishu credentials: {'configured' if (cfg.env_app_id or cfg.feishu_app_id) else 'MISSING'}")

    # Python interpreter check
    from .patcher import hermes_install_dir, hermes_python

    expected_py = hermes_python()
    if expected_py is not None:
        print(f"Hermes Python: {expected_py}")
        current = Path(sys.executable).resolve()
        if current != expected_py.resolve():
            print(f"  warning: running under {current}, but Hermes uses {expected_py}")
            print(f"  rerun commands with: {expected_py} -m hermes_fry_cards ...")

    install_dir = hermes_install_dir()
    if install_dir is not None:
        print(f"Hermes install dir: {install_dir}")
    return 0


def _cmd_verify() -> int:
    patcher = _get_patcher()
    if patcher is None:
        return 1

    print(f"Target: {patcher.run_path}")
    print("Checking compatibility...")
    try:
        patcher.verify_target()
    except Exception as e:
        print(f"Incompatible: {e}")
        return 1
    print("Compatible.")

    cron_patcher = _get_cron_patcher()
    if cron_patcher is not None:
        print(f"Cron target: {cron_patcher.cron_path}")
        try:
            cron_patcher.verify_target()
        except Exception as e:
            print(f"Cron incompatible: {e}")
            return 1
        print("Cron target compatible.")

    clarify_patcher = _get_clarify_patcher()
    if clarify_patcher is not None:
        print(f"Clarify target: {clarify_patcher.adapter_path}")
        try:
            clarify_patcher.verify_target()
        except Exception as e:
            print(f"Clarify target incompatible: {e}")
            return 1
        print("Clarify target compatible.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
