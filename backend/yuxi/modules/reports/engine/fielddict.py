# -*- coding: utf-8 -*-
"""标准字段字典：业务数据与模板之间的解耦层。

不做这一层，N 个数据源 × M 个模板 = N×M 份映射，规模一上来就维护不动。
这里只解决一件事：任意字段名 -> 标准 field_key。
"""
from __future__ import annotations

import json
import os
import re
from typing import Dict, List, Optional

from .ooxml import norm

DEFAULT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "field_dict.json")


class FieldDict:
    def __init__(self, path: str = DEFAULT_PATH):
        self.path = path
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        self.version = raw.get("version", 1)
        self.fields: Dict[str, dict] = raw["fields"]
        self._exact: Dict[str, str] = {}
        self._alias: Dict[str, str] = {}
        for key, spec in self.fields.items():
            names = [spec.get("name", "")] + list(spec.get("synonyms", []))
            for n in names:
                if not n:
                    continue
                self._exact[norm(n)] = key
                k = self._compact(n)
                if k:
                    self._alias.setdefault(k, key)

    @staticmethod
    def _compact(s: str) -> str:
        """去括号内容、去首尾分隔符、去常见后缀词，用于宽松匹配。"""
        s = norm(s)
        s = re.sub(r"[（(][^）)]*[）)]", "", s)
        s = s.strip("/／-－_\u3000·.、，, ")
        for suffix in ("号码", "编号", "名称", "情况", "信息", "内容", "目录", "类别"):
            if s.endswith(suffix) and len(s) > len(suffix) + 1:
                s = s[: -len(suffix)]
        return s

    def match(self, label: str, allow_contains: bool = True) -> Optional[str]:
        """三级匹配：精确 -> 紧凑 -> 最长包含。命中返回 field_key。

        allow_contains=False 时只认前两级，用于「一格拆成几行的标签」拼接判断。
        包含匹配要求标签本身至少 3 字：'名称'、'价格' 这类 2 字词太泛，
        反向包含会把表头列名误认成字段。
        """
        if not label:
            return None
        n = norm(label)
        if n in self._exact:
            return self._exact[n]
        c = self._compact(label)
        if c in self._alias:
            return self._alias[c]
        if not allow_contains or len(n) < 3:
            return None
        # 包含匹配：模板标签往往是「多个字段名拼在一起」或「前缀 + 字段名」，
        # 取最长命中的那个才是真字段（'是否考虑同类产品代替' 而不是 '同类产品'）。
        hits = []
        for name, key in self._exact.items():
            if len(name) >= 3 and (name in n or n in name) and n:
                hits.append((len(name), key))
        if not hits:
            return None
        hits.sort(reverse=True)
        best_len, best_key = hits[0]
        # 同长度出现另一个键 = 真的有歧义，不猜
        if any(l == best_len and k != best_key for l, k in hits[1:]):
            return None
        return best_key

    def spec(self, key: str) -> dict:
        return self.fields.get(key, {})

    def is_required(self, key: str) -> bool:
        return bool(self.fields.get(key, {}).get("required"))

    def type_of(self, key: str) -> str:
        return self.fields.get(key, {}).get("type", "text")

    def max_len(self, key: str) -> Optional[int]:
        return self.fields.get(key, {}).get("max_len")


def adapt_data(fd: FieldDict, raw: Dict, extra_keys=None) -> Dict[str, object]:
    """把任意业务数据的键归一到 field_key。未识别的键原样保留在 __unmatched__。

    extra_keys 是给「模板级新字段」留的口子：AI 精修可以登记字典之外的键
    （只在本模板映射里生效），不认它们的话这份数据会被当成噪声丢掉。
    """
    out: Dict[str, object] = {}
    unmatched: Dict[str, object] = {}
    extra = set(extra_keys or ())
    for k, v in raw.items():
        # 调用方直接用了标准 field_key 时必须原样落地：
        # 'drug_name_cn' 走包含匹配会被 'drug_name' 抢走，数据就悄悄丢了
        if k in fd.fields or k in extra:
            out[k] = v
            continue
        key = fd.match(k)
        if key:
            out[key] = v
        else:
            unmatched[k] = v
    if unmatched:
        out["__unmatched__"] = unmatched
    return out
