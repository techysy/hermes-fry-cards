"""读取 Hermes 配置，提供本插件所需的配置项."""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml

_logger = logging.getLogger("hermes_fry_cards")

DEFAULT_DOMAIN = "https://open.feishu.cn"  # SDK 根域名，Larksuite 用 https://open.larksuite.com
LARK_DOMAIN = "https://open.larksuite.com"


def hermes_home() -> Path:
    """Hermes 主目录，优先级 HERMES_HOME 环境变量 → ~/.hermes."""
    try:
        from hermes_constants import get_hermes_home  # type: ignore[import-not-found]
    except ImportError:
        return Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
    return Path(get_hermes_home())


def _get_secret(name: str) -> str:
    """Read a secret from Hermes's scoped secret store, falling back to the env.

    Hermes 1.0.0's ``agent.secret_scope.get_secret`` needs the ``hermes_scope``
    module, which only exists inside a running gateway process.  Outside it (the
    CLI: ``status`` / ``verify`` / studio) the call raises, so degrade to the
    environment variable instead of crashing the command.
    """
    try:
        from agent.secret_scope import get_secret  # type: ignore[import-not-found]
    except ImportError:
        return os.environ.get(name, "")
    try:
        return get_secret(name, "") or ""
    except Exception:
        return os.environ.get(name, "")


def _config_path(home: Path | None = None) -> Path:
    """Hermes 主配置路径，支持绑定到指定 profile home."""
    return (home or hermes_home()) / "config.yaml"


# ---------------------------------------------------------------------------
# 模型别名 · 时段人设解析（语义与 openclaw/claw-fry-cards 逐字对齐）
# ---------------------------------------------------------------------------

_CN_TZ = timezone(timedelta(hours=8))  # 固定北京时间（UTC+8），与宿主机时区无关


def _in_time_range(hhmm: str, start: str, end: str) -> bool:
    """HH:MM 是否在 [start, end) 内（支持跨午夜；缺省/相等 = 全天命中）."""
    if not start or not end:
        return True
    if start == end:
        return True
    if start < end:
        return start <= hhmm < end
    return hhmm >= start or hhmm < end


def _day_matches(day: int, spec: Any) -> bool:
    """星期是否命中：数组 [1,2,3]（0=周日）或字符串 "1-5"、"0,6"、"1-5,0"；省略 = 每天."""
    if spec is None:
        return True
    if isinstance(spec, (list, tuple)):
        return day in spec
    if not isinstance(spec, str):
        return False
    for part in spec.split(","):
        part = part.strip()
        if "-" in part:
            try:
                a_str, z_str = part.split("-", 1)
                a, z = int(a_str), int(z_str)
            except ValueError:
                continue
            if min(a, z) <= day <= max(a, z):
                return True
        else:
            try:
                if int(part) == day:
                    return True
            except ValueError:
                continue
    return False


def _resolve_model_alias(entry: Any, now: datetime | None = None) -> str | None:
    """解析单个别名条目为当前显示名（按北京时间 UTC+8 计算）.

    - 字符串条目：原样返回；
    - 对象条目 ``{name, timeAliases: [{days, start, end, name}]}``：按插入序取第一条
      （days + 时间窗）命中的规则名；都不命中回落 ``name``；无名可回落返回 None。
    """
    if isinstance(entry, str):
        return entry
    if not isinstance(entry, dict):
        return None
    shifted = (now or datetime.now(UTC)).astimezone(_CN_TZ)
    hhmm = shifted.strftime("%H:%M")
    js_day = (shifted.weekday() + 1) % 7  # Python Mon=0..Sun=6 → JS getDay Sun=0
    for rule in entry.get("timeAliases") or []:
        if not isinstance(rule, dict):
            continue
        rule_name = rule.get("name")
        if not rule_name:
            continue  # 无名规则跳过（与 claw resolveModelAlias 一致）
        if not _day_matches(js_day, rule.get("days")):
            continue
        if not _in_time_range(hhmm, str(rule.get("start") or "00:00"), str(rule.get("end") or "23:59")):
            continue
        return str(rule_name)
    fallback = entry.get("name")
    return str(fallback) if fallback else None


class Config:
    """插件配置，惰性读取 Hermes 主配置."""

    def __init__(self, home: Path | None = None) -> None:
        self._home = Path(home) if home is not None else None
        self._raw: dict[str, Any] | None = None
        self._raw_is_disk = False  # _raw 来自磁盘（_load），而非测试直接注入
        self._reload_key: tuple[int, int] | None = None
        self._reload_raw: dict[str, Any] | None = None
        self._reload_lock = threading.RLock()

    @property
    def enabled(self) -> bool:
        """是否启用流式卡片."""
        sec = self._streaming_sec()
        return bool(sec.get("enabled", True))

    @property
    def studio_allowed_hosts(self) -> list[str]:
        """Studio Host 门白名单附加项（``studio.allowed_hosts``）.

        除内置 loopback（``127.0.0.1`` / ``localhost`` / ``::1``）外额外放行的 Host
        或网段前缀（如 ``"192.168.31."`` 放行整个 C 段）。仅接受非空字符串，去重保序，
        默认 ``[]``（仅 loopback 可访问）。由 Studio 进程启动时读取（缓存至重启）。
        """
        raw = self._reload().get("studio")
        if not isinstance(raw, dict):
            return []
        hosts = raw.get("allowed_hosts")
        if not isinstance(hosts, list):
            return []
        out: list[str] = []
        for item in hosts:
            if not isinstance(item, str):
                continue
            item = item.strip()
            if item and item not in out:
                out.append(item)
        return out

    @property
    def chat_types(self) -> set[str] | None:
        """允许发流式卡片的聊天类型集合（source.chat_type 的取值，如 ``dm`` / ``group``）。

        读取 ``streaming.chat_types``：
        - 缺省（配置不存在/为空）→ 返回 ``None``，表示所有聊天类型都发卡片（保持向后兼容）；
        - 显式给出列表 → 仅列表内的聊天类型发卡片，其余回落纯文本。

        卡片创建策略开关（与 ``streaming.enabled`` 同级），改动需重启网关生效。
        """
        sec = self._streaming_sec()
        value = sec.get("chat_types")
        if value is None:
            return None
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, (list, tuple, set)):
            return None
        values = {str(v).strip().lower() for v in value if str(v).strip()}
        # 显式但为空列表 = 全类型都禁用
        return values if value else set()

    @property
    def panel_expanded(self) -> bool:
        """思考/工具面板是否默认展开（优先读 streaming.process_expanded，#71）."""
        sec = self._streaming_sec()
        if "process_expanded" in sec:
            return bool(sec["process_expanded"])
        return bool(sec.get("panel_expanded", False))

    @property
    def content_lang(self) -> str:
        """内容层提示语文案语言（markdown 正文内嵌的表格转换/截断提示）.

        读取 ``streaming.content_lang``，仅接受 ``zh`` / ``en``，非法值回落 ``zh``。
        正文元素只接受纯字符串 content，无法像 UI 词条那样走 ``i18n_content``
        双语 dict 由飞书客户端选择，故构建时按部署方偏好定死。
        """
        sec = self._streaming_sec()
        lang = str(sec.get("content_lang", "zh")).strip().lower()
        return lang if lang in ("zh", "en") else "zh"

    def show_reasoning_value(self) -> tuple[bool, str]:
        """卡片推理开关的 (生效值, 来源键) — 供门控早退日志说明是哪一级配置关掉的.

        来源键：``streaming.show_reasoning`` / ``display.platforms.feishu.show_reasoning``
        / ``display.show_reasoning`` / ``default``.
        """
        raw = self._reload()
        sec = raw.get("streaming")
        if isinstance(sec, dict) and "show_reasoning" in sec:
            return bool(sec["show_reasoning"]), "streaming.show_reasoning"
        display = raw.get("display")
        if isinstance(display, dict):
            platforms = display.get("platforms")
            if isinstance(platforms, dict):
                feishu = platforms.get("feishu")
                if isinstance(feishu, dict) and "show_reasoning" in feishu:
                    return bool(feishu["show_reasoning"]), "display.platforms.feishu.show_reasoning"
            if "show_reasoning" in display:
                return bool(display["show_reasoning"]), "display.show_reasoning"
        return True, "default"

    @property
    def show_reasoning(self) -> bool:
        """卡片是否展示推理过程（卡片级开关优先，外部反馈）.

        优先级：streaming.show_reasoning → display.platforms.feishu.show_reasoning
        → display.show_reasoning → 默认 True（与 streaming.process_expanded 覆盖
        panel_expanded 同一模式）。平台级链同时被 Hermes 核心 _reasoning_leads
        读取（💭 前置块 / 卡外 interim 门控）；本地模型（原生 reasoning_content）
        用户可平台级设 false 防卡外泄漏，再用卡片级 true 单独保留 💭 面板。

        经 ``_reload`` 按文件 mtime 读取，因为 /reasoning 命令会在运行时修改配置文件.
        """
        return self.show_reasoning_value()[0]

    @property
    def show_tool_use(self) -> bool:
        """是否在卡片中展示工具调用面板.

        优先级：display.platforms.feishu.show_tool_use → display.show_tool_use，
        默认 True（保持向后兼容）。每次从磁盘重读以支持运行时切换。
        """
        display = self._reload().get("display")
        if not isinstance(display, dict):
            return True
        platforms = display.get("platforms")
        if isinstance(platforms, dict):
            feishu = platforms.get("feishu")
            if isinstance(feishu, dict) and "show_tool_use" in feishu:
                return bool(feishu["show_tool_use"])
        return bool(display.get("show_tool_use", True))

    @property
    def show_context(self) -> bool:
        """是否在统一面板 header 中显示上下文窗口信息.

        优先级：display.platforms.feishu.show_context → display.show_context，
        默认 true.
        """
        display = self._reload().get("display")
        if not isinstance(display, dict):
            return True
        platforms = display.get("platforms")
        if isinstance(platforms, dict):
            feishu = platforms.get("feishu")
            if isinstance(feishu, dict) and "show_context" in feishu:
                return bool(feishu["show_context"])
        return bool(display.get("show_context", True))

    @property
    def max_reasoning_panels(self) -> int:
        """流式卡片最多保留的独立 reasoning 面板数.

        超过后后续 reasoning 片段合并进最后一个 reasoning 面板，避免
        「不支持分段思考」的模型频繁切换 thinking/tool 时产生海量面板
        导致卡片元素溢出（飞书硬上限 200）。

        优先级：display.platforms.feishu.max_reasoning_panels → display.max_reasoning_panels，
        默认 3.
        """
        display = self._reload().get("display")
        if not isinstance(display, dict):
            return 3
        platforms = display.get("platforms")
        if isinstance(platforms, dict):
            feishu = platforms.get("feishu")
            if isinstance(feishu, dict) and "max_reasoning_panels" in feishu:
                try:
                    return max(1, int(feishu["max_reasoning_panels"]))
                except (TypeError, ValueError):
                    pass
        try:
            return max(1, int(display.get("max_reasoning_panels", 3)))
        except (TypeError, ValueError):
            return 3

    @property
    def flush_interval_ms(self) -> int:
        """流式卡片刷新节流间隔（毫秒，``streaming.flush_interval_ms``）.

        每次 flush 推送整卡结构性变更，默认 500ms（2 Hz，兼顾打字机流畅度与移动端防卡死）。
        长任务轮次里卡片载荷随工具步数线性膨胀，实测高频重绘易导致安卓/鸿蒙端闪退，
        用户可根据需要在 50~2000 间微调（#46）。另有按载荷的自适应降频兜底（flush.py），
        本配置是基准窗口。

        允许 50~2000，越界值按边界处理；非法值回落默认 500。
        """
        sec = self._streaming_sec()
        value = sec.get("flush_interval_ms", 500)
        try:
            return max(50, min(2000, int(value)))
        except (TypeError, ValueError):
            return 500

    @property
    def unified_panel_min_duration(self) -> float:
        """统一面板最小展示耗时阈值（秒）.

        回复耗时 ≤ 该阈值，或没有工具调用时，不展示统一面板
        （模型名/推理数/工具数/上下文 header + 推理折叠面板），
        避免短回复的冗余头部。

        优先级：display.platforms.feishu.unified_panel_min_duration → display.unified_panel_min_duration，
        默认 5.
        """
        display = self._reload().get("display")
        if not isinstance(display, dict):
            return 5.0
        platforms = display.get("platforms")
        if isinstance(platforms, dict):
            feishu = platforms.get("feishu")
            if isinstance(feishu, dict) and "unified_panel_min_duration" in feishu:
                try:
                    return max(0.0, float(feishu["unified_panel_min_duration"]))
                except (TypeError, ValueError):
                    pass
        try:
            return max(0.0, float(display.get("unified_panel_min_duration", 5)))
        except (TypeError, ValueError):
            return 5.0

    @property
    def vendor_logo(self) -> bool:
        """厂商路由 logo 条开关（默认开启）.

        开启时统一面板展开区顶部显示「厂商 PNG logo + 本轮路由模型」；
        关闭或未命中厂商时不显示 logo 条，模型字段回落 🦐 品牌图标。

        优先级：display.platforms.feishu.vendor_logo → display.vendor_logo，默认 True.
        """
        display = self._reload().get("display")
        if not isinstance(display, dict):
            return True
        platforms = display.get("platforms")
        if isinstance(platforms, dict):
            feishu = platforms.get("feishu")
            if isinstance(feishu, dict) and "vendor_logo" in feishu:
                return bool(feishu["vendor_logo"])
        return bool(display.get("vendor_logo", True))

    @property
    def truncate_model_name(self) -> bool:
        """是否截断模型名（nvidia/moonshotai/kimi-k3 → ⇲kimi-k3）.

        优先级：display.platforms.feishu.truncate_model_name → display.truncate_model_name，
        默认 True.
        """
        display = self._reload().get("display")
        if not isinstance(display, dict):
            return True
        platforms = display.get("platforms")
        if isinstance(platforms, dict):
            feishu = platforms.get("feishu")
            if isinstance(feishu, dict) and "truncate_model_name" in feishu:
                return bool(feishu["truncate_model_name"])
        return bool(display.get("truncate_model_name", True))

    def _aliases_path(self, home: Path | None = None) -> Path:
        """模型别名文件路径：~/.hermes/model_aliases.json."""
        base = home if home is not None else (self._home or hermes_home())
        return base / "model_aliases.json"

    @property
    def group_security_boundary(self) -> dict[str, Any]:
        """群聊安全边界配置（gateway.group_security_boundary）.

        与 patch.apply_group_security_boundary / apply_group_tool_gating 的读取口径
        一致：enabled 默认 False；allow_chats 容错清洗（仅保留非空字符串）；
        non_admin_allowed_toolsets / non_admin_disabled_toolsets（#55 工具隔离，
        任一非空即对非管理员群聊轮次生效）同样容错清洗。自定义 ``text`` 键不在此
        暴露——Studio 白名单只写 enabled/allow_chats/两个工具集名单，手写的 text
        原样保留。每次从磁盘重读（随每轮 ephemeral prompt / 工具集解析生效）。
        """
        gw = self._reload().get("gateway")
        empty = {
            "enabled": False,
            "allow_chats": [],
            "non_admin_allowed_toolsets": [],
            "non_admin_disabled_toolsets": [],
        }
        if not isinstance(gw, dict):
            return dict(empty)
        gsb = gw.get("group_security_boundary")
        if not isinstance(gsb, dict):
            return dict(empty)
        allow = gsb.get("allow_chats")
        chats = (
            [str(c).strip() for c in allow if isinstance(c, str) and str(c).strip()]
            if isinstance(allow, list)
            else []
        )

        def _toolsets(key: str) -> list[str]:
            raw = gsb.get(key)
            if not isinstance(raw, list):
                return []
            out: list[str] = []
            for item in raw:
                name = str(item).strip() if isinstance(item, str) else ""
                if name and name not in out:
                    out.append(name)
            return out

        return {
            "enabled": bool(gsb.get("enabled")),
            "allow_chats": chats,
            "non_admin_allowed_toolsets": _toolsets("non_admin_allowed_toolsets"),
            "non_admin_disabled_toolsets": _toolsets("non_admin_disabled_toolsets"),
        }

    @property
    def model_aliases_enabled(self) -> bool:
        """模型别名总开关（display.platforms.feishu.model_aliases_enabled，默认 True）.

        关闭时整体忽略别名、回落 ⇲ 截断（配置本身保留）。每次从磁盘重读（热更新）。
        """
        display = self._reload().get("display")
        if not isinstance(display, dict):
            return True
        platforms = display.get("platforms")
        if isinstance(platforms, dict):
            feishu = platforms.get("feishu")
            if isinstance(feishu, dict) and "model_aliases_enabled" in feishu:
                return bool(feishu["model_aliases_enabled"])
        return bool(display.get("model_aliases_enabled", True))

    def model_aliases(self) -> dict[str, str]:
        """模型别名映射，从 ~/.hermes/model_aliases.json 惰性读取（每次渲染重读，热更新）.

        JSON 值支持两种形态（与 openclaw/claw-fry-cards 的 modelAliases 配置格式兼容）：
        - 字符串: ``{"longcat": "哈基米", "mimo": "小虾米"}``
        - 时段人设对象（北京时间 UTC+8 自动切换，如 DeepSeek 峰谷价）::

            {"deepseek": {
                "name": "梁文谷⚡️",
                "timeAliases": [
                    {"days": [1,2,3,4,5], "start": "09:00", "end": "12:00", "name": "梁文锋⚡️"},
                    {"days": [1,2,3,4,5], "start": "14:00", "end": "18:00", "name": "梁文锋⚡️"}]}}

        匹配规则不变：key 大小写不敏感子串、插入序首中即生效；对象条目读取时解析为
        当前时段显示名；规则都不命中回落 name；无别名命中回落 ⇲ 截断。
        """
        path = self._aliases_path()
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        out: dict[str, str] = {}
        for k, v in data.items():
            resolved = _resolve_model_alias(v)
            if resolved:
                out[str(k).lower()] = resolved
        return out

    @property
    def context_display_mode(self) -> str:
        """上下文显示模式.

        优先级：display.platforms.feishu.context_display_mode → display.context_display_mode，
        默认 text.
        - text: 纯文本 55.6k/1.0m (5%)
        - bar: 纯进度条 ██░░░░░░
        - text_bar: 文本+进度条 20k/1.0m [██░░░░░░] 21%
        - block: 纯进度条 ▪▪▪▫▫▫▫▫▫▫
        - block_text: 文本+进度条 20k/1.0m [▪▪▪▫▫▫▫▫▫▫] 21%
        """
        _VALID_MODES = ("text", "bar", "text_bar", "block", "block_text")
        display = self._reload().get("display")
        if not isinstance(display, dict):
            return "text"
        platforms = display.get("platforms")
        if isinstance(platforms, dict):
            feishu = platforms.get("feishu")
            if isinstance(feishu, dict) and "context_display_mode" in feishu:
                mode = feishu["context_display_mode"]
                if mode in ("text", "bar", "block", "block_text", "text_bar"):
                    return mode
        mode = display.get("context_display_mode")
        if mode in ("text", "bar", "block", "block_text", "text_bar"):
            return mode
        return "text"

    @property
    def panel_fields(self) -> list[str]:
        """统一面板 header 字段组合（有序一维列表）.

        与 footer 共用字段池：status/elapsed/speed/cache/tokens/context/model，
        另有面板专属计数 reasoning（💭 推理轮数）/ tools（🔧 工具步数）。
        context 受 show_context 总闸与 context_display_mode 样式控制。

        优先级：display.platforms.feishu.panel_fields → display.panel_fields，
        默认 ["model", "reasoning", "tools", "context", "elapsed"]（历史默认布局）。
        非法或为空回落默认。
        """
        default = ["model", "reasoning", "tools", "context", "elapsed"]
        display = self._reload().get("display")
        if not isinstance(display, dict):
            return default
        raw: Any = None
        platforms = display.get("platforms")
        if isinstance(platforms, dict):
            feishu = platforms.get("feishu")
            if isinstance(feishu, dict) and "panel_fields" in feishu:
                raw = feishu["panel_fields"]
        if raw is None and "panel_fields" in display:
            raw = display["panel_fields"]
        if isinstance(raw, list) and raw and all(isinstance(x, str) and x for x in raw):
            return list(raw)
        return default

    @property
    def panel_text_size(self) -> str:
        """统一面板 header 标题的字号（此前在 builder 写死 notation）.

        优先级：display.platforms.feishu.panel_text_size → display.panel_text_size，
        默认 ``notation``（小字，与旧版行为一致）。非法值回落默认。
        """
        valid = ("normal_v2", "normal", "heading", "notation")
        display = self._reload().get("display")
        if not isinstance(display, dict):
            return "notation"
        platforms = display.get("platforms")
        if isinstance(platforms, dict):
            feishu = platforms.get("feishu")
            if isinstance(feishu, dict) and "panel_text_size" in feishu:
                value = str(feishu["panel_text_size"])
                if value in valid:
                    return value
        value = display.get("panel_text_size")
        if isinstance(value, str) and value in valid:
            return value
        return "notation"

    @property
    def feishu_app_id(self) -> str:
        return str(self._platform_cfg().get("app_id", ""))

    @property
    def feishu_app_secret(self) -> str:
        return str(self._platform_cfg().get("app_secret", ""))

    @property
    def feishu_base_url(self) -> str:
        return str(self._platform_cfg().get("base_url", DEFAULT_DOMAIN))

    @property
    def card_duration_sec(self) -> int:
        """卡片存活检测超时."""
        return int(self._streaming_sec().get("card_ttl_sec", 600))

    @property
    def header_enabled(self) -> bool:
        """流式卡片和完成态卡片是否显示 header."""
        sec = self._streaming_sec()
        header = sec.get("header", {})
        if not isinstance(header, dict):
            return True
        return bool(header.get("enabled", True))

    @property
    def header_template(self) -> str | None:
        """Header 模板颜色（如 blue / green / default 等，设为 default 关掉彩色标题栏，#71）."""
        sec = self._streaming_sec()
        header = sec.get("header", {})
        if not isinstance(header, dict):
            return None
        val = header.get("template")
        return str(val).strip().lower() if val is not None else None

    @property
    def header_min_duration(self) -> float:
        """快捷回复去 header 阈值(秒). 完成态卡片耗时 < 此值且无工具调用时不显示顶部状态栏.
        默认 0 = 不启用(始终显示 header)."""
        sec = self._streaming_sec()
        header = sec.get("header", {})
        if not isinstance(header, dict):
            return 0.0
        try:
            val = float(header.get("min_duration", 0))
        except (TypeError, ValueError):
            return 0.0
        return val if val >= 0 else 0.0


    @property
    def footer_enabled(self) -> bool:
        """完成态卡片是否显示 footer."""
        sec = self._streaming_sec()
        footer = sec.get("footer", {})
        if not isinstance(footer, dict):
            return False
        return bool(footer.get("enabled", False))

    @property
    def body_text_size(self) -> str:
        """Body answer markdown 的文字大小."""
        sec = self._streaming_sec()
        body = sec.get("body", {})
        if not isinstance(body, dict):
            return "normal_v2"
        return str(body.get("text_size", "normal_v2")) or "normal_v2"

    @property
    def completion_notice(self) -> bool:
        """Whether to send a short message after a card finishes successfully."""
        return bool(self._streaming_sec().get("completion_notice", False))

    @property
    def completion_notice_text(self) -> str:
        """Configured prefix for successful/error completion notices."""
        value = str(self._streaming_sec().get("completion_notice_text", "回答结束")).strip()
        return value or "回答结束"

    @property
    def ai_summary_enabled(self) -> bool:
        """完结卡自动摘要总开关（``streaming.ai_summary.enabled``，默认关）.

        开启后：正常完成的卡片封口成功之余，用配置端点里的小模型补一段
        「🔍 AI 摘要」进同一张卡。任何失败（无凭据/超时/端点报错/落卡失败）
        都只是「没有摘要」——卡片本体不受影响。每次从磁盘重读（热更新）。
        """
        sec = self._streaming_sec().get("ai_summary")
        if not isinstance(sec, dict):
            return False
        return bool(sec.get("enabled", False))

    @property
    def ai_summary_min_chars(self) -> int:
        """触发摘要的正文最小字符数（``streaming.ai_summary.min_chars``，默认 800）.

        短回复不打扰：最终答案（各 answer 段合计）不足该长度就不调模型。
        0 = 任何回复都摘要。非法值回落 800。
        """
        sec = self._streaming_sec().get("ai_summary")
        value = sec.get("min_chars", 800) if isinstance(sec, dict) else 800
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            return 800

    @property
    def ai_summary_model(self) -> str:
        """摘要指定模型（``streaming.ai_summary.model``，留空 = 自动挑 flash 小模型）."""
        sec = self._streaming_sec().get("ai_summary")
        value = sec.get("model") if isinstance(sec, dict) else ""
        return value.strip() if isinstance(value, str) else ""

    @property
    def ai_summary_timeout_sec(self) -> float:
        """摘要调用的硬超时秒数（``streaming.ai_summary.timeout_sec``，默认 20，1~120）.

        摘要永远排在卡片收尾之后异步进行，超时只影响摘要本身迟到与否，
        不阻塞卡片与网关文本投递。
        """
        sec = self._streaming_sec().get("ai_summary")
        value = sec.get("timeout_sec", 20) if isinstance(sec, dict) else 20
        try:
            return max(1.0, min(120.0, float(value)))
        except (TypeError, ValueError):
            return 20.0

    @property
    def ai_summary_max_output_chars(self) -> int:
        """摘要要求的目标长度上限（字，``streaming.ai_summary.max_output_chars``，默认 160，40~600）."""
        sec = self._streaming_sec().get("ai_summary")
        value = sec.get("max_output_chars", 160) if isinstance(sec, dict) else 160
        try:
            return max(40, min(600, int(value)))
        except (TypeError, ValueError):
            return 160

    @property
    def width_mode(self) -> str:
        """Card 宽度模式: default / compact / fill."""
        raw = str(self._streaming_sec().get("width_mode", "default") or "default").strip().lower()
        if raw in {"default", "compact", "fill"}:
            return raw
        return "default"

    @property
    def footer_text_size(self) -> str:
        """Footer markdown 的文字大小."""
        sec = self._streaming_sec()
        footer = sec.get("footer", {})
        if not isinstance(footer, dict):
            return "notation"
        return str(footer.get("text_size", "notation")) or "notation"

    @property
    def footer_fields(self) -> list[list[str]]:
        """Footer 字段布局（二维数组）."""
        sec = self._streaming_sec()
        footer = sec.get("footer", {})
        if not isinstance(footer, dict):
            return self._default_footer_fields()
        fields = footer.get("fields")
        if not fields:
            return self._default_footer_fields()
        if not isinstance(fields, list):
            return self._default_footer_fields()
        # 一维数组自动包装为二维
        if fields and isinstance(fields[0], str):
            return [fields]
        return fields

    @property
    def footer_show_label(self) -> bool:
        """Footer 是否显示字段标签."""
        sec = self._streaming_sec()
        footer = sec.get("footer", {})
        return bool(footer.get("show_label", False))

    @staticmethod
    def _default_footer_fields() -> list[list[str]]:
        return [["status", "elapsed", "speed", "cache", "context", "model"]]

    @property
    def env_app_id(self) -> str:
        return _get_secret("FEISHU_APP_ID") or _get_secret("LARK_APP_ID")

    @property
    def env_app_secret(self) -> str:
        return _get_secret("FEISHU_APP_SECRET") or _get_secret("LARK_APP_SECRET")

    def _streaming_sec(self) -> dict[str, Any]:
        raw = self._reload()
        sec = raw.get("streaming") or {}
        if isinstance(sec, dict):
            return sec
        return {}

    def _platform_cfg(self) -> dict[str, Any]:
        """从环境变量或平台配置找飞书凭据."""
        if self.env_app_id and self.env_app_secret:
            return {
                "app_id": self.env_app_id,
                "app_secret": self.env_app_secret,
                "base_url": _get_secret("FEISHU_BASE_URL") or _get_secret("LARK_BASE_URL") or DEFAULT_DOMAIN,
            }
        raw = self._load()
        for key in ("feishu", "lark"):
            pf = raw.get(key)
            if isinstance(pf, dict) and pf.get("app_id"):
                return pf
        gateway = raw.get("gateway")
        candidate_parents: list[dict[str, Any]] = []
        if isinstance(gateway, dict) and isinstance(gateway.get("platforms"), dict):
            candidate_parents.append(gateway["platforms"])
        platforms = raw.get("platforms")
        if isinstance(platforms, dict):
            candidate_parents.append(platforms)
        for parent in candidate_parents:
            for key in ("feishu", "lark"):
                platform = parent.get(key)
                if not isinstance(platform, dict):
                    continue
                extra = platform.get("extra")
                if not isinstance(extra, dict) or not extra.get("app_id"):
                    continue
                result = dict(extra)
                if "base_url" in platform and "base_url" not in result:
                    result["base_url"] = platform["base_url"]
                if (
                    "base_url" not in result
                    and str(extra.get("domain", platform.get("domain", ""))).lower() == "lark"
                ):
                    result["base_url"] = LARK_DOMAIN
                return result
        return {}

    def raw_section(self, key: str) -> Any:
        """顶层原始段（只读，热重载口径同 ``_reload``）— 供 Studio 预览等旁路读取.

        插件不解释这些段（如 Hermes 自己的 ``model`` / ``custom_providers``），
        形态一律由调用方按「尽力而为」处理；结构异常时返回原值或 None，不抛错。
        """
        return self._reload().get(key)

    def _load(self) -> dict[str, Any]:
        if self._raw is not None:
            return self._raw
        path = _config_path(self._home)
        if path.exists():
            text = path.read_text(encoding="utf-8")
            self._raw = yaml.safe_load(text) or {}
        else:
            self._raw = {}
        self._raw_is_disk = True
        return self._raw

    def _reload(self) -> dict[str, Any]:
        """从磁盘重新读取配置，供运行时可变的配置项使用.

        以 ``(mtime_ns, size)`` 为键缓存解析结果：配置真被改（如 /reasoning
        运行时改写）才重解析，稳态下每个流式 delta 不再重复 ``yaml.safe_load``.
        持有 RLock 防并发乱序提交；解析失败时保留上一次有效配置并告警（#66）。

        ``_raw`` 仅在测试直接注入（未经 ``_load`` 落盘）时短路返回；生产路径
        ``_load`` 会置 ``_raw_is_disk``，此后一律走磁盘 mtime 热重载，否则
        ``_platform_cfg`` 读过一次凭据就会把 ``_raw`` 固化、热重载永久失效。
        """
        if self._raw is not None and not self._raw_is_disk:
            return self._raw
        path = _config_path(self._home)
        with self._reload_lock:
            try:
                st = path.stat()
            except OSError:
                # 文件暂时不可见（编辑器原子替换窗口）：保留上次有效配置
                return self._reload_raw if isinstance(self._reload_raw, dict) else {}
            key = (st.st_mtime_ns, st.st_size)
            if self._reload_key == key and self._reload_raw is not None:
                return self._reload_raw
            try:
                text = path.read_text(encoding="utf-8")
                parsed = yaml.safe_load(text)
                self._reload_raw = parsed if isinstance(parsed, dict) else {}
            except Exception as e:
                _logger.warning("Failed to reload config from %s: %s (keeping previous config)", path, e)
                if self._reload_raw is None:
                    self._reload_raw = {}
            # 无论解析成败都记下 key：坏 YAML 不反复重解析刷日志；用户保存完成后
            # mtime/size 变化自然触发重读。
            self._reload_key = key
            return self._reload_raw
