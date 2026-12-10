"""AI 摘要正文的独白守卫 — 推理模型把思考过程写进返回时的最后防线.

平移自 feige-fry-cards 的 ``fix/summary-monologue-guard``（f3dce94，12-10 修飞鸽
「任务完成」卡流口水）：给摘要用的廉价推理模型（hy4 / GLM / MiniMax 一档）常无视
「只要要点」的指令，把显式思考标签、中英文过程独白、多稿草稿、复述系统要求、清点
字数的残句直接写进返回内容。原样进卡就是「流口水」。

判据是结构性的，不是逐词黑名单：规划句（「We need …」）开头、英文行占一定比例、
清点残句/排版术语成规模 → 判为独白，**不出摘要**。宁可误判——误判只是少一行摘要
（正文本来就在卡上，内容不丢），漏判是把思考过程发进卡片。

本模块是纯文本工具：无 I/O、不依赖项目其他部分，``cardkit/builder.py``（元素构造
的最后一道闸）与 ``streaming/summary.py``（生成后的判定）共用同一份口径。
"""

from __future__ import annotations

import re

# 标签容错：上游/模型给出的标签不总是字面的 ``<summary>``——大小写、标签内空白、
# HTML 实体（``&lt;summary&gt;``）、开标签丢一个尖括号（行首的 ``summary>``）都出现过。
# 认不出标签就会走「整段镜像」兜底，把思考过程一起发进卡片。
_TAG_PAD = r"[\s​-‏﻿]*"
_TAG_PAD_INLINE = r"[ \t​-‏﻿]*"
_SUMMARY_OPEN_RE = re.compile(
    rf"(?:(?:<|&lt;){_TAG_PAD}summary{_TAG_PAD}(?:>|&gt;)"
    rf"|^[ \t]*summary{_TAG_PAD_INLINE}>)",
    re.IGNORECASE | re.MULTILINE,
)
_SUMMARY_CLOSE_RE = re.compile(
    rf"(?:(?:<|&lt;){_TAG_PAD}/{_TAG_PAD}summary{_TAG_PAD}(?:>|&gt;)"
    rf"|^[ \t]*/{_TAG_PAD_INLINE}summary{_TAG_PAD_INLINE}>)",
    re.IGNORECASE | re.MULTILINE,
)
# 任何残留的标签/残片都不许进卡片（含截断的 ``<summary``、``summary>``）
_SUMMARY_FRAGMENT_RE = re.compile(
    rf"(?:(?:<|&lt;){_TAG_PAD_INLINE}/?{_TAG_PAD_INLINE}summary\b{_TAG_PAD_INLINE}(?:>|&gt;)?"
    rf"|(?<![\w<>&/])/?summary{_TAG_PAD_INLINE}(?:>|&gt;))",
    re.IGNORECASE,
)

# 推理模型的显式思考标签（CoT）
_THINK_TAGS = r"think|thought|reasoning|thinking"
_THINK_BLOCK_RE = re.compile(
    rf"<\s*(?:{_THINK_TAGS})\s*>.*?<\s*/\s*(?:{_THINK_TAGS})\s*>", re.S | re.I
)
_THINK_OPEN_RE = re.compile(rf"<\s*(?:{_THINK_TAGS})\s*>", re.I)
_THINK_CLOSE_RE = re.compile(rf"<\s*/\s*(?:{_THINK_TAGS})\s*>", re.I)

# 复述系统要求或思考约束的行指纹词
_ECHO_MARKERS = (
    "用户要求", "压缩成", "只输出", "摘要本身", "寒暄", "过程性叙述",
    "标签之外", "不得输出", "分析过程", "字数检查", "放进 <summary>",
    "标签之间", "不复述", "不写分析", "字数估算", "需保留",
)
# 过程独白行：「我需要把上面的汇报精简」「让我组织一下」「检查字数，应该在400字以内」
_META_LINE_RE = re.compile(
    r"^(?:"
    r"让我们?|我们|"
    r"我(?:需要|来|会|将|先|准备|数一下|也?要|应该|想|得|看|整理|提炼|总结|保留|把|认为|估计)|"
    r"好的[，,！!。.\s]|明白了[，,！!]|收到[，,！!]|当然[，,！!]|好滴[，,！!]|OK[，,！!:\s]|Ok[，,！!:\s]|"
    r"标签内[。：:.\s]?|在标签内|标签中|标签之外|"
    r"注意(?:到|事项)?|需要注意|需注意|也要注意|"
    r"考虑(?:到|是否)?|"
    r"不要(?:写|输出|包含|有)|不能(?:写|输出|包含|有)|严禁|"
    r"要保证|确保|尽量|需保留|需要保留|"
    r"字数.{0,6}(?:估算|预估|统计|要求|控制|约|大约|以内|左右|符合)|"
    r"(?:检查|数一下|核对).{0,2}字数|"
    r"这个内容|这篇|本篇|助手汇报|收尾汇报|战报摘要|战报内容|"
    r"根据(?:要求|提示|上下文|汇报)|按照(?:要求|指示|规范)|"
    r"以下是|下面是|输出如下|结果如下|整理如下|总结如下|摘要如下|"
    r"(?:摘要|战报|内容)?(?:草稿|初稿|底稿|正文|总结)[：:]?$|"
    r"(?:思考过程|思考|分析过程|分析|推理过程|思路)[：:]?$"
    r")"
)

# ── 英文过程独白识别 ───────────────────────────────────────────────────────────
# 推理模型会把思考直接写进 content：整段是「We need …」「Need obey …」「Maybe:」这类
# 规划短句，外加清点字数/字符的残句（``b3 ~50.``、``Total 73+8+…=749``）。
_LIST_MARK = r"(?:[-*•>]\s*)?"
_THINK_STRONG_RE = re.compile(
    r"^" + _LIST_MARK + r"(?:"
    r"(?:we|i)\s+(?:need|should|must|have\s+to|want|will|would|could|can|may|might)\b"
    r"|(?:need|must|should)\s+\w"
    r"|let(?:'s|\s+me|\s+us)\b"
    r"|(?:maybe|potential|draft|final|revised|alternative|option)\s*[:：]?\s*$"
    r"|(?:the\s+)?(?:user|developer|system)\s+(?:expects|says|asks|wants|requires|said)\b"
    r")",
    re.IGNORECASE,
)
_THINK_WEAK_RE = re.compile(
    r"^" + _LIST_MARK + r"(?:"
    r"first|then|next|also|but|yet|so|now|wait|hmm|ok|okay|alright|important|key|main|critical"
    r"|maybe|perhaps|likely|tags?|total|count|we|i|need|must|should|let"
    r"|(?:the\s+)?(?:user|developer|system)\b"
    r")\b",
    re.IGNORECASE,
)
# 只在「摘要排版」语境里出现的词：整行英文又带这些词，基本是模型在复述提示词
_THINK_JARGON_RE = re.compile(
    r"\b(?:bold|bullets?|markdown|literal|chars|characters|tags\s+only|summary\s+tags)\b",
    re.IGNORECASE,
)
# 清点字数/字符的残句：永远不进卡片
_COUNTING_LINE_RE = re.compile(
    r"(?:=>\s*\d+)"
    r"|(?:\d+(?:\+\d+){2,})"
    r"|^" + _LIST_MARK + r"(?:b\d+|i\d+|bullet\s*\d+|todo\s+header\s*\d+|tags?\s+\d+)\b",
    re.IGNORECASE,
)
_LATIN_WORD_RE = re.compile(r"[A-Za-z]{2,}")
_CJK_RE = re.compile(r"[㐀-鿿]")

# 剥完独白行后剩下的正文短于这个字数，说明整段本来就不是摘要 → 不出摘要
_MIN_SUMMARY_CHARS = 8


def _is_english_line(line: str) -> bool:
    """整行没有一个汉字、且至少 3 个英文单词."""
    return not _CJK_RE.search(line) and len(_LATIN_WORD_RE.findall(line)) >= 3


def looks_like_monologue(text: str) -> bool:
    """这段文字是不是模型的过程独白（而不是摘要正文）。

    判据是结构性的：规划句（或英文行）开头且英文行占一定比例，或规划句/清点残句/
    排版术语行成规模。宁可误判成独白——误判的后果是不出摘要（正文已在卡上，内容
    不丢），漏判的后果是把思考过程发进卡片。
    """
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return False
    strong = weak = 0
    first_strong = first_weak = False
    for idx, ln in enumerate(lines):
        is_strong = bool(
            _COUNTING_LINE_RE.search(ln)
            or _THINK_STRONG_RE.match(ln)
            or (_is_english_line(ln) and _THINK_JARGON_RE.search(ln))
        )
        is_weak = is_strong or bool(_THINK_WEAK_RE.match(ln)) or _is_english_line(ln)
        if is_strong:
            strong += 1
            first_strong = first_strong or idx == 0
        if is_weak:
            weak += 1
            first_weak = first_weak or idx == 0
    total = len(lines)
    if total == 1:
        return strong == 1
    if strong >= 3:
        return True
    if first_strong and weak / total >= 0.3:
        return True
    if first_weak and strong >= 1 and weak / total >= 0.3:
        return True
    return strong >= 1 and weak / total >= 0.5


def strip_monologue_lines(text: str) -> str:
    """逐行剔掉复述要求的行、独白行、清点残句与标签残片。

    保留段落间的单空行；剔完为空返回空串——调用方据此判定「不是摘要」。
    """
    kept: list[str] = []
    for line in (text or "").splitlines():
        s = _SUMMARY_FRAGMENT_RE.sub("", line).strip()
        if not s:
            if kept and kept[-1] != "":
                kept.append("")
            continue
        if sum(marker in s for marker in _ECHO_MARKERS) >= 2:
            continue  # 复述要求
        if _META_LINE_RE.match(s):
            continue  # 中文过程独白
        if _COUNTING_LINE_RE.search(s):
            continue  # 清点字数/字符的残句
        if _is_english_line(s) and _THINK_JARGON_RE.search(s):
            continue  # 复述排版要求的英文行
        kept.append(s)
    while kept and kept[-1] == "":
        kept.pop()
    return "\n".join(kept).strip()


_FENCE_RE = re.compile(r"```[^\n]*\n(.*?)(?:\n```)?\s*", re.S)


def _strip_fence(body: str) -> str:
    """剥掉模型自加的 ``` 代码块包裹（标签内正文可能被整段裹住）."""
    if not body.startswith("```"):
        return body
    fence = _FENCE_RE.fullmatch(body)
    return fence.group(1).strip() if fence else body


def strip_thinking_tags(text: str) -> str:
    """剥掉推理模型的显式思考标签：成对的思考块整段删，未闭合/残留的只保留开标签之前."""
    text = _THINK_BLOCK_RE.sub("", text or "")
    if _THINK_CLOSE_RE.search(text):
        text = _THINK_CLOSE_RE.split(text)[-1]
    if _THINK_OPEN_RE.search(text) and not _SUMMARY_OPEN_RE.search(text):
        text = _THINK_OPEN_RE.split(text)[0]
    return text.strip()


def extract_summary_body(text: str) -> tuple[str, bool]:
    """剥显式思考标签，并在模型自作主张加了摘要标签时**只取标签内的正文**.

    标签外的一个字都不要；从最后一个开标签往前逐个试，取「其后第一个闭标签」与
    「下一个开标签」中先到的那个。返回 ``(body, had_tag)``：有标签时要求正文够长
    且不是独白才算命中，否则 ``body`` 为空串；``had_tag`` 供调用方区分两条路径。
    """
    text = strip_thinking_tags(text)
    if not text:
        return "", False

    opens = [(m.start(), m.end()) for m in _SUMMARY_OPEN_RE.finditer(text)]
    if not opens:
        return "", False
    closes = [m.start() for m in _SUMMARY_CLOSE_RE.finditer(text)]
    for i in range(len(opens) - 1, -1, -1):
        start = opens[i][1]
        end = len(text)
        after_close = [c for c in closes if c >= start]
        if after_close:
            end = min(end, after_close[0])
        if i + 1 < len(opens):
            end = min(end, opens[i + 1][0])
        body = _strip_fence(text[start:end].strip())
        if not body or looks_like_monologue(body):
            continue
        cleaned = strip_monologue_lines(body)
        if len(cleaned) >= _MIN_SUMMARY_CHARS and not looks_like_monologue(cleaned):
            return cleaned, True
    return "", True


def sanitize_summary_text(text: str) -> str:
    """摘要正文的入口守卫：返回可以进卡片的正文，认不出是摘要时返回空串.

    两条路径（对齐 feige 的 ``_extract_summary`` 口径）：
    * 模型自加了摘要标签 → **只取标签内正文**，够长且不是独白才要；标签外的一个字
      都不要，标签自身与残片一律剥净。
    * 没有标签（模型不配合标签的老口径）→ 整段像过程独白就宁可不要（返回空串），
      否则逐行去独白后原样返回——**不设最短长度**，短摘要（如「摘要」两字）是合法
      摘要，不该被长度门误杀。

    两条路径都在**剥掉思考标签之后**的文本上判定，避免 ``<think>`` 块原样漏进卡片。
    空串的语义是「不出摘要」，由调用方决定跳过还是回退，绝不把独白写进卡片。
    """
    stripped = strip_thinking_tags(text or "")
    if not stripped:
        return ""
    body, had_tag = extract_summary_body(stripped)
    if had_tag:
        return body
    if looks_like_monologue(stripped):
        return ""
    return strip_monologue_lines(stripped)
