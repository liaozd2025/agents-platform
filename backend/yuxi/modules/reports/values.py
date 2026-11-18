"""填充值的准入校验。

模板映射只回答「写到哪个位置」，不回答「这个值本身是不是一个单值」。
事实表常把一个药品的多档包装并列写在同一个字段里（"…、…、"），模型原样
塞给规格，引擎按 max_len 硬切，文档里就留下半截规格且工具报成功。
这里在写盘前拦下这类并列候选，交回模型向用户确认唯一值。
"""

from __future__ import annotations

import re

from .engine.fielddict import FieldDict

_CANDIDATE_SPLIT = re.compile(r"[、，,；;\n]+")
_MAX_SEGMENT_CHARS = 40


def parallel_candidates(fd: FieldDict, data: dict) -> dict[str, list[str]]:
    """找出一个字段里并列了多个候选值的入参，返回 {field_key: 候选列表}。

    只在值超过字段长度上限时判定：上限之内引擎原样写入，不构成静默损坏；
    超限才会被硬切，那正是必须拦下的场景。判定要求至少两段、每段都含数字
    且不超过 40 字，连续叙述的文字不会被误判成候选。
    """
    found: dict[str, list[str]] = {}
    for raw_key, raw_value in data.items():
        if not isinstance(raw_value, str):
            continue
        key = raw_key if raw_key in fd.fields else fd.match(raw_key)
        if not key:
            continue
        limit = fd.max_len(key)
        if not limit or len(raw_value) <= limit:
            continue
        parts = [part.strip() for part in _CANDIDATE_SPLIT.split(raw_value) if part.strip()]
        if len(parts) < 2:
            continue
        if all(len(part) <= _MAX_SEGMENT_CHARS and any(ch.isdigit() for ch in part) for part in parts):
            found[key] = parts
    return found
