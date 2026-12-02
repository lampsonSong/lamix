"""敏感信息脱敏：写盘/打日志前把密钥形态替换成掩码。

威胁模型
--------
工具参数、LLM 报错快照、session trace、skill 审计这几处都会把「模型自己
看到的字符串」原样写进 ~/.lamix 下的日志与 jsonl。用户在对话里粘贴过一枚
API key（例如 ``lamix vault set minimax_api_key`` 的明文、或
``curl -H 'Authorization: Bearer xxx'``），它就会以明文落盘；而日志目录
默认 0644，同机其他账号可读。

掩码只针对「密钥形态」，其余参数原样保留 —— 不影响 trace 的复现价值。

覆盖形态
--------
- 键值对：``api_key=xxx`` / ``"token": "xxx"`` / ``password: xxx``
- Bearer：``Authorization: Bearer xxx``
- 前缀式：``sk-...`` / ``sk-cp-...``
- BigModel 风格：32 位 hex + ``.`` + base62

占位符（``$VAR`` / ``<hidden>`` / ``xxx`` / ``***`` 等）不掩码，避免把
「引用 vault 键名」的正常写法也糊掉。
"""

from __future__ import annotations

import re
from typing import Any

MASK = "***REDACTED***"

# 明显是占位符而非真密钥的值
_PLACEHOLDER_RE = re.compile(
    r"^(?:\$\{?\w+\}?|\$\w+|<\w+>|\*+|x+|X+|n/?a|None|null|已存vault|见vault)$"
)

# (正则, 替换模板)；第 2 组是待判定的值
_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    # 键值对：api_key / token / secret / password ...
    (
        re.compile(
            r"(?i)([\"']?(?:api[_-]?key|apikey|access[_-]?token|auth[_-]?token"
            r"|token|secret|password|passwd|pwd)[\"']?\s*[:=]\s*[\"']?)"
            r"([^\s\"',;}{]{8,})"
        ),
        r"\1" + MASK,
    ),
    # Authorization: Bearer xxx
    (
        re.compile(r"(?i)(bearer\s+)([A-Za-z0-9_\-.]{8,})"),
        r"\1" + MASK,
    ),
    # sk- / sk-cp- 等前缀式
    (
        re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}"),
        MASK,
    ),
    # BigModel：32hex.base62
    (
        re.compile(r"\b[0-9a-f]{32}\.[A-Za-z0-9]{12,}\b"),
        MASK,
    ),
)


def _mask_value(value: str) -> str:
    """判断单个值是否需要掩码（占位符放行）。"""
    if _PLACEHOLDER_RE.match(value):
        return value
    return MASK


def redact_text(text: str) -> str:
    """把字符串中的密钥形态替换为掩码。

    纯字符串处理，不抛异常；非字符串原样返回。
    """
    if not isinstance(text, str) or not text:
        return text
    result = text
    for pattern, repl in _RULES:
        def _sub(match: re.Match[str]) -> str:
            # 键值对规则：只替换值部分（group 2），其余保持原样
            if match.re.groups >= 2 and match.group(2) is not None:
                return match.group(1) + _mask_value(match.group(2))
            return repl

        result = pattern.sub(_sub, result)
    return result


def redact_obj(obj: Any) -> Any:
    """递归脱敏 dict / list / tuple / str，其余类型原样返回。"""
    if isinstance(obj, str):
        return redact_text(obj)
    if isinstance(obj, dict):
        return {k: redact_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact_obj(v) for v in obj]
    if isinstance(obj, tuple):
        return tuple(redact_obj(v) for v in obj)
    return obj
