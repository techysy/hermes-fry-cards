"""streaming.text 测试 — reasoning 标签解析."""

from __future__ import annotations

import pytest

from hermes_fry_cards.streaming.text import (
    extract_thinking_content,
    split_reasoning_text,
    strip_reasoning_tags,
    strip_trailing_self_correction,
)


class TestSplitReasoningText:
    @pytest.mark.parametrize("text", [None, "", "   \n  "], ids=["none", "empty", "whitespace"])
    def test_empty_input_returns_empty(self, text: str | None) -> None:
        assert split_reasoning_text(text) == {}

    def test_plain_text_no_tags(self) -> None:
        assert split_reasoning_text("Hello world") == {"answer_text": "Hello world"}

    def test_reasoning_prefix(self) -> None:
        result = split_reasoning_text("Reasoning:\nstep 1\nstep 2")
        assert result.keys() == {"reasoning_text"}
        assert "step 1" in result["reasoning_text"]

    def test_reasoning_prefix_strips_underscore_lines(self) -> None:
        result = split_reasoning_text("Reasoning:\n_thinking_\ndone")
        assert "_thinking_" not in (result.get("reasoning_text") or "")

    def test_reasoning_prefix_too_short_ignored(self) -> None:
        # "Reasoning:\n" 单独存在不比前缀长，应走普通文本逻辑
        assert split_reasoning_text("Reasoning:\n") == {"answer_text": "Reasoning:\n"}

    @pytest.mark.parametrize(
        ("tag", "reasoning", "answer"),
        [
            ("thinking", "deep thoughts", "answer here"),
            ("thought", "reasoning", "the answer"),
            ("antthinking", "model thoughts", "response"),
        ],
    )
    def test_supported_reasoning_tags(self, tag: str, reasoning: str, answer: str) -> None:
        text = f"<{tag}>{reasoning}</{tag}>{answer}"
        result = split_reasoning_text(text)
        assert result["reasoning_text"] == reasoning
        assert answer in result["answer_text"]

    def test_tags_with_whitespace(self) -> None:
        text = "< thinking >content< /thinking >rest"
        result = split_reasoning_text(text)
        assert result["reasoning_text"] == "content"

    def test_unclosed_tag(self) -> None:
        text = "<thinking>ongoing reasoning"
        result = split_reasoning_text(text)
        assert result["reasoning_text"] == "ongoing reasoning"
        # 未闭合标签的内容属于推理，answer 不应残留
        assert result["answer_text"] is None


class TestExtractThinkingContent:
    def test_empty_string(self) -> None:
        assert extract_thinking_content("") == ""

    def test_no_tags(self) -> None:
        assert extract_thinking_content("plain text") == ""

    def test_single_pair(self) -> None:
        assert extract_thinking_content("<thinking>hello</thinking>") == "hello"

    def test_multiple_pairs(self) -> None:
        text = "<thinking>part1</thinking>ignored<thinking>part2</thinking>"
        assert extract_thinking_content(text) == "part1part2"

    def test_unclosed_tag_extracts_till_end(self) -> None:
        assert extract_thinking_content("<thinking>rest of text") == "rest of text"

    def test_case_insensitive(self) -> None:
        assert extract_thinking_content("<THOUGHT>content</THOUGHT>") == "content"


class TestStripReasoningTags:
    def test_removes_complete_block_with_content(self) -> None:
        # 完整块连同内容一起移除，否则 reasoning 泄漏进 answer，
        # 完成卡片上与 💭 面板前后重复
        assert strip_reasoning_tags("<thinking>content</thinking>") == ""

    def test_mixed_text_keeps_surrounding(self) -> None:
        text = "before<thinking>inner</thinking>after"
        result = strip_reasoning_tags(text)
        assert result == "beforeafter"

    def test_removes_multiple_blocks(self) -> None:
        text = "a<thinking>x</thinking>b<thought>y</thought>c"
        assert strip_reasoning_tags(text) == "abc"

    def test_unclosed_tail_removed(self) -> None:
        assert strip_reasoning_tags("answer<thinking>tail to end") == "answer"

    def test_stray_close_tag_removed(self) -> None:
        # 跨 delta 拆分的残留闭合记号（无内容可删）只清记号
        assert strip_reasoning_tags("hello </thinking>world") == "hello world"

    def test_no_tags_unchanged(self) -> None:
        assert strip_reasoning_tags("no tags here") == "no tags here"

    def test_reasoning_prefix_clears_all(self) -> None:
        result = strip_reasoning_tags("Reasoning:\nsome content")
        assert result.strip() == ""

    def test_hermes_reasoning_prepend_stripped(self) -> None:
        # Hermes show_reasoning 开启时最终 response 前置的推理块，
        # 完成卡片正文不应再渲染（💭 面板已有）
        text = "💭 **Reasoning:**\n```\nstep 1\nstep 2\n```\n\nHello world"
        assert strip_reasoning_tags(text) == "Hello world"

    def test_hermes_reasoning_prepend_zh_stripped(self) -> None:
        # 中文环境下的 💭 **推理：** 同样必须被剥掉，防止与流式正文产生双份答案
        text = "💭 **推理：**\n```\n1 step\n2 step\n```\n\n收到，这是答案"
        assert strip_reasoning_tags(text) == "收到，这是答案"

    def test_hermes_reasoning_prepend_only(self) -> None:
        text = "💭 **Reasoning:**\n```\nonly reasoning\n```\n\n"
        assert strip_reasoning_tags(text).strip() == ""

    def test_hermes_prepend_with_inner_code_fence(self) -> None:
        # 推理内容含带语言标签的内层围栏：非贪婪正则会在内层 ``` 提前截断，
        # 必须按围栏深度扫描剥到模板自己的闭合围栏
        text = (
            "💭 **Reasoning:**\n```\n先看结构如下\n```python\nx = 1\n```\n然后实现\n```\n\n"
            "最终答案在这里"
        )
        assert strip_reasoning_tags(text) == "最终答案在这里"

    def test_hermes_prepend_with_inner_bare_fence(self) -> None:
        # 内层无语言标签的裸围栏（开后未关）：裸围栏先在内层处 depth 归零，
        # 但其后不是空行 → 继续扫描到模板闭合围栏
        text = "💭 **Reasoning:**\n```\n看:\n```\nx\n继续\n```\n\n答案"
        assert strip_reasoning_tags(text) == "答案"

    def test_hermes_prepend_unbalanced_fence_falls_back(self) -> None:
        # 推理被截断导致围栏不配对：保底不剥，宁可重复也不吞掉答案正文
        text = "💭 **Reasoning:**\n```\na\n```python\nb\n```\n\n答案"
        assert strip_reasoning_tags(text) == text


class TestStripTrailingSelfCorrection:
    """截图里「另外，前面我说…抱歉」这类尾巴的收尾守卫（不动正文主干）。"""

    def test_screenshot_shape_removed(self) -> None:
        body = (
            "结论：不是 Web app 的问题，是 fnOS 的 FN Connect 隧道没给这个服务授权。\n\n"
            "链路全通，唯一卡点是 FN Connect 这一层的访问授权：\n"
            "- DNS ✅ hermesagent.techsy.fnOS.net → 110.185.110.251\n"
            "- TLS ✅ 握手正常，返回 HTTP/2\n\n"
            "另外，前面我说\"hermesagent.techysy.fnOS.net 解析 NXDOMAIN\"是我域名拼错了"
            "（techysy vs techsysy），已更正，抱歉。"
        )
        out = strip_trailing_self_correction(body)
        assert out.startswith("结论：不是 Web app 的问题")
        assert out.endswith("- TLS ✅ 握手正常，返回 HTTP/2")
        assert "抱歉" not in out
        assert "techysy" not in out

    @pytest.mark.parametrize(
        "tail",
        [
            "另外，刚才我说端口是 8080 记错了，实际是 9090，抱歉。",
            "补充一下：上一条我写的命令有笔误，改正为 npm login。",
            "更正：前面我说的版本号写错了，应该是 1.8.7。",
            "PS. 上一条我回复里的链接弄错了，已更正，不好意思。",
        ],
    )
    def test_common_self_correction_markers(self, tail: str) -> None:
        body = "这是有效结论，保留。\n\n" + tail
        assert strip_trailing_self_correction(body) == "这是有效结论，保留。"

    @pytest.mark.parametrize(
        "body",
        [
            "另外，用户反馈登录失败，抱歉影响体验。",  # 没有自指「我说」
            "结论：任务完成。",  # 单段
            "结论：任务完成。\n\n另外，下面这些是待办：\n- 清磁盘\n- 解冻 npm",  # 无更正/道歉标记
            "结论：任务完成。\n\n补充说明：此处也是有效的正文，不应被删。",
        ],
    )
    def test_legit_text_untouched(self, body: str) -> None:
        assert strip_trailing_self_correction(body) == body

    def test_correction_in_middle_not_removed(self) -> None:
        body = (
            "另外，前面我说端口是 8080 记错了，实际是 9090，抱歉。\n\n"
            "结论：这是真正要给用户的答案。"
        )
        assert strip_trailing_self_correction(body) == body
