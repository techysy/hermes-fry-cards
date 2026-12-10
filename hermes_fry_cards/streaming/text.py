"""流式文本解析 — reasoning 标签提取与最终回答清理."""

from __future__ import annotations

import re

REASONING_PREFIX = "Reasoning:\n"

_REASONING_TAG = r"(?:think(?:ing)?|thought|antthinking)"
_REASONING_TAG_RE = re.compile(r"<\s*(/?)\s*" + _REASONING_TAG + r"\s*>", re.IGNORECASE)
_REASONING_OPEN_RE = re.compile(r"<\s*" + _REASONING_TAG + r"\s*>", re.IGNORECASE)
_REASONING_CLOSE_RE = re.compile(r"<\s*/\s*" + _REASONING_TAG + r"\s*>", re.IGNORECASE)
_REASONING_BLOCK_RE = re.compile(
    r"<\s*" + _REASONING_TAG + r"\s*>[\s\S]*?<\s*/\s*" + _REASONING_TAG + r"\s*>",
    re.IGNORECASE,
)
_REASONING_TAIL_RE = re.compile(r"<\s*" + _REASONING_TAG + r"\s*>[\s\S]*$", re.IGNORECASE)
# Hermes 在 show_reasoning 开启时会把推理以该格式前置拼进最终 response：
# 英文环境：💭 **Reasoning:**\n```\n{reasoning}\n```\n\n{response}
# 中文环境：💭 **推理：**\n```\n{reasoning}\n```\n\n{response}
# 卡片的推理已由 💭 面板单独渲染，正文里的这一份必须剥掉，否则完成卡片前后重复。
_HERMES_REASONING_HEADER_RE = re.compile(
    r"^\s*💭\s*\*\*\s*(?:Reasoning|推理)[：:]?\s*\*\*[ \t]*\n```[^\n]*\n",
    re.IGNORECASE,
)


def _strip_hermes_reasoning_prepend(text: str) -> str:
    """剥掉 Hermes 前置拼接的推理围栏块.

    推理内容里可能还有代码围栏（写代码的思考模型很常见），非贪婪正则会在
    内层 ``` 处提前截断导致泄漏，这里按围栏深度逐行扫描：带信息串的围栏
    行开一层，裸围栏行关一层。外层闭合的判定要求其后是空行或串尾（模板
    保证 "```\\n\\n" + 答案）。深度未归零（推理被截断/围栏不配对）时保底
    不剥——宁可重复渲染也不吞掉答案正文。
    """
    match = _HERMES_REASONING_HEADER_RE.match(text)
    if not match:
        return text
    lines = text[match.end():].split("\n")
    depth = 1
    consumed = 0
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped.startswith("```"):
            continue
        if re.fullmatch(r"`{3,}", stripped):
            depth -= 1
            if depth == 0:
                consumed = index + 1
                rest = "\n".join(lines[consumed:])
                if not rest or rest.startswith("\n"):
                    return rest.lstrip("\n")
                depth = 1  # 其后不是空行 → 是内层围栏，继续扫描
        else:
            depth += 1
    return text


def split_reasoning_text(text: str | None) -> dict[str, str | None]:
    if not isinstance(text, str) or not text.strip():
        return {}
    trimmed = text.strip()
    if trimmed.startswith(REASONING_PREFIX) and len(trimmed) > len(REASONING_PREFIX):
        return {"reasoning_text": _clean_reasoning_prefix(trimmed)}
    tagged = extract_thinking_content(text)
    stripped = strip_reasoning_tags(text)
    if not tagged and stripped == text:
        return {"answer_text": text}
    return {
        "reasoning_text": tagged or None,
        "answer_text": stripped or None,
    }


def extract_thinking_content(text: str) -> str:
    if not text:
        return ""
    result = ""
    last_index = 0
    in_thinking = False
    for match in _REASONING_TAG_RE.finditer(text):
        idx = match.start()
        if in_thinking:
            result += text[last_index:idx]
        in_thinking = match.group(1) != "/"
        last_index = match.end()
    if in_thinking:
        result += text[last_index:]
    return result.strip()


def strip_reasoning_tags(text: str) -> str:
    # 顺序关键：先删完整块和未闭合尾（连带内容），再清残留记号。
    # 反过来先删记号会让内容失去标签边界，块/尾两条规则永远匹配不上，
    # reasoning 内容就会漏进 answer —— 完成卡片上与 💭 面板重复。
    result = _strip_hermes_reasoning_prepend(text)
    result = _REASONING_BLOCK_RE.sub("", result)
    result = _REASONING_TAIL_RE.sub("", result)
    result = _REASONING_CLOSE_RE.sub("", result)
    result = _REASONING_OPEN_RE.sub("", result)
    if result.strip().startswith(REASONING_PREFIX):
        result = ""
    return result


def _clean_reasoning_prefix(text: str) -> str:
    cleaned = re.sub(r"^Reasoning:\s*", "", text, flags=re.IGNORECASE)
    cleaned = "\n".join(
        line.replace("_", "") if line.startswith("_") and line.endswith("_") else line for line in cleaned.split("\n")
    )
    return cleaned.strip()


# ── 回答尾部的「自我修正 / 道歉」独白 ────────────────────────────────────────
# MiniMax 一档模型有时把对上一轮自己的纠错写进当轮最终回答：
#
#   结论：不是 Web app 的问题，是 fnOS 的 FN Connect 隧道没给这个服务授权。
#   ……（有效正文）……
#   另外，前面我说"hermesagent.techysy.fnOS.net 解析 NXDOMAIN"是我域名拼错了
#   （techysy vs techsysy），已更正，抱歉。
#
# 这段不是当轮结论，是模型在向用户认错。冻结在卡片上就成了「流口水」。判据刻意收窄：
# 只在**最后一段**同时出现「自指前面/刚才/上一条我说」+「更正/拼错/抱歉」时才删整段，
# 正常客户服务式回答里的「另外，…抱歉」（没有自指上一轮）不受影响。
_SELF_CORRECTION_LEAD_RE = re.compile(
    r"^\s*(?:另外|补充|更正|说明|ps\.?|p\.s\.?|顺便)\s*[,，。:：]?\s*",
    re.IGNORECASE,
)
_SELF_REFERENCE_RE = re.compile(
    r"(?:前面|上文|刚才|上一条|我之前|我前面|上面)\s*(?:我\s*)?(?:说|写|讲|提|回复|答)"
)
_CORRECTION_MARK_RE = re.compile(
    r"(?:拼错|写错|说错|搞错|更正|订正|改正|修正|记错|弄错|看错|理解错|口误|误写|误判|"
    r"抱歉|不好意思|对不起|sorry)"
    r"|NXDOMAIN",
    re.IGNORECASE,
)


def is_self_correction_paragraph(text: str) -> bool:
    """单段文本本身是不是「对上一轮的自我修正/道歉」独白.

    流式批处理可能把独白作为独立 answer 段推上来，段内没有前导空行；这时按同样
    三条判据识别整段。任何一条不满足就不动，宁可留着也不误删正文。
    """
    stripped = (text or "").strip()
    if not stripped:
        return False
    return bool(
        _SELF_CORRECTION_LEAD_RE.match(stripped)
        and _SELF_REFERENCE_RE.search(stripped)
        and _CORRECTION_MARK_RE.search(stripped)
    )


def strip_trailing_self_correction(text: str) -> str:
    """剥掉回答末尾的模型自我修正/道歉独白段，保留其上的有效正文.

    只看最后一段（空行分隔），判据是段落起始的元话语标记 + 段内自指上一轮
    「我说」+ 更正/道歉标记。任何一条不满足就不动，宁可留着也不误删正文。
    """
    if not text or not text.strip():
        return text
    # rstrip 去掉末尾空白后再切段，避免最后的空行产生一个空段
    chunks = re.split(r"\n\s*\n", text.rstrip())
    if len(chunks) < 2:
        return text
    last = chunks[-1]
    if not is_self_correction_paragraph(last):
        return text
    kept = "\n\n".join(chunks[:-1]).rstrip()
    return kept

