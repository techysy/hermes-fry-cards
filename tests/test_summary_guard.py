"""完结卡 AI 摘要的「流口水」防线回归（纯文本，不发网络）。

锁三种真实形态（2026-12-10 用户截图「Hermes 1.0.0 卡片流口水」+ 复跑总结模型的
原始返回），与 feige-fry-cards 的 fix/summary-monologue-guard 同口径：
1. 英文独白：摘要用的推理模型把思考直接写进返回（We need … / Maybe: / 清点字数残句）；
2. 可见标签：标签以字面、HTML 实体、大小写/空白变体出现，或把独白包在标签里；
3. 残片：开标签丢尖括号（summary>）、闭标签被截断（</summary）。

任何一种都只许出标签里的摘要正文；认不出摘要时宁可不出摘要（``build_ai_summary_element``
返回只剩标签的空元素、``run_completion_summary`` 直接跳过），绝不把思考过程写进卡片。
同时锁住「不误伤」：正常中英文摘要与短摘要照常进卡。
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from hermes_fry_cards.cardkit.builder import build_ai_summary_element
from hermes_fry_cards.cardkit.summary_guard import (
    extract_summary_body,
    looks_like_monologue,
    sanitize_summary_text,
    strip_monologue_lines,
)
from hermes_fry_cards.streaming import summary
from hermes_fry_cards.streaming.summary import element_body

# ── 真实形状夹具（截图原文 / 复跑原始返回，节选）──────────────────────────────
MONOLOGUE = """We need answer Chinese summary <=500 Chinese chars likely. Need obey hierarchy,
first line conclusion bold, tags only. Need distill huge report. Need ensure structured sections, bullets.
Need perhaps count roughly under
500 Chinese characters. Need include core changes, validation, follow-up. We need not include all details.
Need prioritize. One-sentence conclusion at top.

Need within 500 Chinese chars. Need distinguish core code/config changes. We should capture:
- 10router local 1.8.7-test.43, 24h, 7 MiniMax etc maybe less critical.
- npm 403.
- Need retain pending priorities.
Let's draft maybe 470 Chinese chars. Need calculate approximate chars. Tags don't count likely maybe still under 500.

Potential:
"""

DRAFT1 = """
结论：12-10早八巡检完成，NAS与arch全线在线；10router发版审查"可以上"，CreditDaddy因2项阻塞"不能发"。

核心改动
- 10router：升至1.8.7-test.43，恢复24h登录，补7家MiniMax-M4。
- hermes-fry-cards：适配Hermes 1.0.0，发布v0.7.8并上线arch。
验证结果
- 10router CI全绿、10项审查通过；Hermes 24个hook真机通过。
"""

COUNTING = """b3 ~50.
b3 ~49.
Total 73+8+67+62+63+10+56+69+55+9+78+50+49=749 including markup and punctuation.
We should target ~400 literal including markdown.

Let's devise 350-430 total literal.

Maybe:
"""

DRAFT2 = """结论：12-10巡检完成，NAS与arch在线；10router可发，CreditDaddy因2项阻塞停发，修复中。

核心改动
- 10router：升至1.8.7-test.43，恢复24h登录，补7家MiniMax-M4。
- CreditDaddy：运行1.8.7-test.25，修复扫码/自动登录，启动发版修补。
验证结果
- 10router CI全绿、10项审查通过；Hermes 24个hook真机通过。
"""

# 任何思考痕迹都不许出现在卡片里
THINKING_MARKS = (
    "We need", "Need obey", "Need within", "Need calculate", "Potential:", "Maybe:",
    "Let's devise", "b3 ~50", "=>17", "Total 73+", "<summary", "</summary", "summary>",
    "&lt;", "&gt;",
)


def assert_no_thinking(out: str) -> None:
    leaks = [m for m in THINKING_MARKS if m in out]
    assert not leaks, f"思考痕迹进了卡片：{leaks}"


def _cfg(raw: dict[str, Any]):
    from hermes_fry_cards.config import Config

    cfg = Config()
    cfg._raw = raw
    return cfg


# ---------------------------------------------------------------------------
# 形态一：英文独白
# ---------------------------------------------------------------------------

def test_english_monologue_with_unclosed_drafts_yields_last_draft_only():
    raw = MONOLOGUE + "\n<summary>" + DRAFT1 + COUNTING + "\n<summary>" + DRAFT2
    out = sanitize_summary_text(raw)
    assert out == DRAFT2.strip()
    assert_no_thinking(out)


def test_english_monologue_with_tag_mentions_in_counting():
    """复跑原始返回的形状：三稿都闭合，清点字数时把标签本身也写了进去。

    旧口径「闭标签前最后一个开标签」会选中清点残句，剥完不足字数就整段去独白兜底，
    英文独白原样进卡片；现在往前退到最后一个像摘要的标签对。
    """
    raw = (
        MONOLOGUE + "\n<summary>" + DRAFT1 + "\n</summary>\n" + COUNTING
        + "\n<summary>" + DRAFT1 + "\n</summary>\n" + COUNTING
        + "\n<summary>" + DRAFT2 + "\n</summary>\n"
        + "tags 17 (summary 8? <summary> =8, </summary>=9 total17)\n"
        + "<summary> 8\n</summary> 9 =>17.\n"
        + "**15个修复文件** inner2+5? 15 two + 个1+修复2+文件2=7+4=11 =>36\n"
        + "Bullet 3:\nTodo header 9.\nBullet"
    )
    out = sanitize_summary_text(raw)
    assert out == DRAFT2.strip()
    assert_no_thinking(out)


def test_pure_english_monologue_without_tags_is_rejected():
    assert sanitize_summary_text(MONOLOGUE + COUNTING) == ""
    assert looks_like_monologue(MONOLOGUE + COUNTING) is True


def test_monologue_written_inside_the_tags_is_rejected():
    assert sanitize_summary_text("<summary>\n" + MONOLOGUE + "\n</summary>") == ""


def test_thinking_notes_before_untagged_draft_are_rejected():
    """独白不以规划句开头、只有一行「Maybe:」，但前面全是英文笔记行——仍判为独白。"""
    raw = (
        "The user wants a concise battle report.\n"
        "- 10router local 1.8.7-test.43, 24h login restored.\n"
        "- hermes v0.7.8 active on arch; 24 hooks validated.\n"
        "- npm channel still frozen.\n"
        "Maybe:\n" + DRAFT2
    )
    assert sanitize_summary_text(raw) == ""


def test_thinking_block_then_tagged_summary():
    raw = "<think>We need answer Chinese summary. Need obey hierarchy.</think>\n<summary>" + DRAFT2 + "</summary>"
    out = sanitize_summary_text(raw)
    assert out == DRAFT2.strip()
    assert_no_thinking(out)


# ---------------------------------------------------------------------------
# 形态二：可见标签
# ---------------------------------------------------------------------------

def test_html_entity_tags_are_recognized():
    raw = (MONOLOGUE + "\n&lt;summary&gt;" + DRAFT1 + COUNTING
           + "\n&lt;summary&gt;" + DRAFT2)
    out = sanitize_summary_text(raw)
    assert out == DRAFT2.strip()
    assert_no_thinking(out)


def test_monologue_wrapped_in_tags_never_leaks():
    """旧口径会返回「独白 + 嵌套标签 + 草稿」整段（标签可见），现在只取最后一个标签对。"""
    raw = "<summary>\n" + MONOLOGUE + "\n<summary>" + DRAFT1 + "\n<summary>" + DRAFT2 + "\n</summary>"
    out = sanitize_summary_text(raw)
    assert out == DRAFT2.strip()
    assert_no_thinking(out)


@pytest.mark.parametrize(
    "open_tag,close_tag",
    (
        ("<SUMMARY>", "</SUMMARY>"),
        ("<summary >", "</summary >"),
        ("< summary >", "< / summary >"),
        ("<SUMMARY>", "< /SUMMARY >"),
    ),
)
def test_tag_case_and_whitespace_variants(open_tag, close_tag):
    raw = MONOLOGUE + "\n" + open_tag + DRAFT2 + close_tag
    out = sanitize_summary_text(raw)
    assert out == DRAFT2.strip()
    assert_no_thinking(out)


def test_counting_only_tag_body_falls_back_to_previous_draft():
    raw = (MONOLOGUE + "\n<summary>" + DRAFT1 + "\n</summary>\n" + COUNTING
           + "\n<summary> 8\n</summary> 9 =>17.")
    out = sanitize_summary_text(raw)
    assert out == DRAFT1.strip()
    assert_no_thinking(out)


# ---------------------------------------------------------------------------
# 形态三：残片
# ---------------------------------------------------------------------------

def test_open_tag_missing_angle_bracket():
    """截图一：`summary>` 残片 + 正常摘要。旧口径认不出开标签，取闭标签前全文，残片进卡片。"""
    out = sanitize_summary_text("summary>\n" + DRAFT2 + "\n</summary>")
    assert out == DRAFT2.strip()
    assert_no_thinking(out)


def test_open_tag_fragment_without_close_tag():
    out = sanitize_summary_text("summary>\n" + DRAFT2)
    assert out == DRAFT2.strip()
    assert_no_thinking(out)


def test_truncated_close_tag():
    out = sanitize_summary_text("<summary>\n" + DRAFT2 + "\n</summary")
    assert out == DRAFT2.strip()
    assert_no_thinking(out)


def test_bare_close_tag_fragment_only():
    out = sanitize_summary_text(DRAFT2 + "\n/summary>")
    assert out == DRAFT2.strip()
    assert_no_thinking(out)


def test_three_reported_shapes_never_reach_the_card():
    """用户报的三种形态一把梭：英文独白 / 可见标签 / 残片，都只出 DRAFT2 且无思考痕迹。"""
    shapes = {
        "英文独白": MONOLOGUE + "\n<summary>" + DRAFT1 + COUNTING + "\n<summary>" + DRAFT2,
        "可见标签": MONOLOGUE + "\n&lt;summary&gt;" + DRAFT1 + COUNTING + "\n&lt;summary&gt;" + DRAFT2,
        "残片": "summary>\n" + DRAFT2 + "\n</summary>",
    }
    for raw in shapes.values():
        out = sanitize_summary_text(raw)
        assert out == DRAFT2.strip()
        assert_no_thinking(out)


# ---------------------------------------------------------------------------
# 不能误伤正常摘要
# ---------------------------------------------------------------------------

def test_untagged_chinese_summary_still_returned():
    assert sanitize_summary_text(DRAFT2) == DRAFT2.strip()


def test_tagged_chinese_summary_still_returned():
    assert sanitize_summary_text("<summary>" + DRAFT2 + "</summary>") == DRAFT2.strip()


def test_untagged_english_summary_not_over_blocked():
    raw = "Fixed the login refresh bug.\n- Token refresh now retries once.\n- Tests pass (513/513)."
    assert sanitize_summary_text(raw) == raw


def test_chinese_monologue_without_tags_still_stripped():
    raw = (
        "用户要求把汇报压缩成摘要，只输出摘要本身。\n"
        "我需要把汇报精简，抓住核心信息：\n"
        "- **协议**：Qoder 双 provider\n"
        "- **验证**：513/513 通过\n"
        "检查字数，应该在400字以内。让我数一下大概。\n"
        "这个内容比较"
    )
    out = sanitize_summary_text(raw)
    assert out == "- **协议**：Qoder 双 provider\n- **验证**：513/513 通过"


def test_short_untagged_summary_still_returned():
    """短摘要是合法摘要（正文本来就在卡上），不该被字数门误杀。"""
    assert sanitize_summary_text(" 摘要结果 ") == "摘要结果"


def test_strip_monologue_drops_counting_and_fragments():
    text = "summary>\n**结论**：完成。\nb3 ~50.\n9 =>17.\nTotal 73+8+67+62=210.\n</summary>"
    assert strip_monologue_lines(text) == "**结论**：完成。"


def test_extract_summary_body_reports_had_tag():
    assert extract_summary_body(DRAFT2) == ("", False)
    body, had_tag = extract_summary_body("<summary>" + DRAFT2 + "</summary>")
    assert (body, had_tag) == (DRAFT2.strip(), True)


# ---------------------------------------------------------------------------
# 元素构造与整链路：认不出摘要时不出摘要
# ---------------------------------------------------------------------------

def test_element_keeps_legit_summary():
    el = build_ai_summary_element(DRAFT2)
    assert element_body(el) == DRAFT2.strip()
    assert "🔍 **AI summary**" in el["content"]


def test_element_label_only_when_model_return_is_monologue():
    """独白返回 → 元素只剩标签，正文为空，一个字都不进卡片。"""
    for raw in (MONOLOGUE + COUNTING, "<summary>\n" + MONOLOGUE + "\n</summary>"):
        el = build_ai_summary_element(raw)
        assert element_body(el) == ""
        assert "🔍 **AI summary**" in el["content"]
        assert_no_thinking(json.dumps(el, ensure_ascii=False))


def test_element_strips_thinking_before_a_clean_draft():
    el = build_ai_summary_element("<think>We need obey hierarchy.</think>\n" + DRAFT2)
    assert element_body(el) == DRAFT2.strip()
    assert_no_thinking(json.dumps(el, ensure_ascii=False))


@pytest.mark.asyncio
async def test_run_completion_summary_skips_monologue_without_card_update(tmp_path):
    """模型返回整段独白 → 不补元素、不发 CardKit 请求（省一次调用也不留空壳）。"""
    client = MagicMock()
    client.cardkit_batch_update = AsyncMock()
    cfg = _cfg({"streaming": {"enabled": True, "ai_summary": {"enabled": True}}})
    original = summary.generate_summary
    summary.generate_summary = AsyncMock(side_effect=lambda _cfg, _text: MONOLOGUE + COUNTING)
    try:
        ok = await summary.run_completion_summary(
            client,
            cfg,
            tmp_path,
            "card_mono",
            sequence=5,
            answer_text="x" * 900,
            has_unified_panel=True,
        )
    finally:
        summary.generate_summary = original
    assert ok is False
    assert client.cardkit_batch_update.await_count == 0
    assert summary.read_pending(tmp_path) == {}


@pytest.mark.asyncio
async def test_run_completion_summary_still_appends_clean_draft(tmp_path):
    client = MagicMock()
    client.cardkit_batch_update = AsyncMock(return_value=None)
    cfg = _cfg({"streaming": {"enabled": True, "ai_summary": {"enabled": True}}})
    original = summary.generate_summary
    summary.generate_summary = AsyncMock(side_effect=lambda _cfg, _text: DRAFT2)
    try:
        ok = await summary.run_completion_summary(
            client,
            cfg,
            tmp_path,
            "card_ok",
            sequence=5,
            answer_text="x" * 900,
            has_unified_panel=True,
        )
    finally:
        summary.generate_summary = original
    assert ok is True
    assert client.cardkit_batch_update.await_count == 1
    payload = client.cardkit_batch_update.await_args
    action = payload.args[1][0]
    element = action["params"]["elements"][0]
    assert element_body(element) == DRAFT2.strip()
    assert summary.read_pending(tmp_path) == {}
