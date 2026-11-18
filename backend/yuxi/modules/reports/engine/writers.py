# -*- coding: utf-8 -*-
"""写入引擎：所有写入都必须保留原格式。

三条铁律：
1. 禁止 `cell.text = value`（会清空段落重建，字体字号全丢）
2. 空值格里没有 run，也就没有 rPr 可继承 —— 要从段落标记 pPr/rPr 或同行标签格借
3. 只改 w:t 的字符内容，不动 pPr/rPr/边框/底纹/合并属性
"""
from __future__ import annotations

import re
from copy import deepcopy
from typing import Optional, Tuple

from lxml import etree

from .ooxml import (W, XML_SPACE, flow_text, flow_to_w, raw_text, replace_range,
                    t_nodes)
from .anchors import BOX_CHARS, cell_options, paren_options

_CHAR_MARK = "☑"
# 标签后「本来就是填空位」的占位符：空格、全角空格、下划线、斜杠
_PLACEHOLDER = " \u3000_＿/／\\"


def default_rpr() -> etree._Element:
    rpr = etree.Element(W + "rPr")
    fonts = etree.SubElement(rpr, W + "rFonts")
    fonts.set(W + "hint", "eastAsia")
    for a in ("ascii", "hAnsi", "eastAsia", "cs"):
        fonts.set(W + a, "宋体")
    sz = etree.SubElement(rpr, W + "sz")
    sz.set(W + "val", "22")
    szcs = etree.SubElement(rpr, W + "szCs")
    szcs.set(W + "val", "22")
    return rpr


def _first_para(tc: etree._Element) -> etree._Element:
    p = tc.find(W + "p")
    if p is None:
        p = etree.SubElement(tc, W + "p")
    return p


def resolve_rpr(tc: etree._Element, label_tc: Optional[etree._Element] = None) -> etree._Element:
    """按优先级取一套字符格式：段落标记 rPr -> 本格首个 run -> 标签格 run -> 默认。"""
    p = tc.find(W + "p")
    if p is not None:
        ppr = p.find(W + "pPr")
        if ppr is not None:
            rpr = ppr.find(W + "rPr")
            if rpr is not None:
                return deepcopy(rpr)
    for r in tc.iter(W + "r"):
        rpr = r.find(W + "rPr")
        if rpr is not None:
            return deepcopy(rpr)
    if label_tc is not None:
        for r in label_tc.iter(W + "r"):
            rpr = r.find(W + "rPr")
            if rpr is not None:
                return deepcopy(rpr)
    return default_rpr()


def apply_style(rpr: etree._Element, style: Optional[dict]) -> etree._Element:
    """按映射表里的 style 覆盖字号/加粗（人工确认时可指定，避免沿用说明文字的小字号）。"""
    if not style:
        return rpr
    if style.get("sz"):
        val = str(int(round(float(style["sz"]) * 2)))  # 磅 -> 半磅
        for tag in ("sz", "szCs"):
            el = rpr.find(W + tag)
            if el is None:
                el = etree.SubElement(rpr, W + tag)
            el.set(W + "val", val)
    if style.get("bold") and rpr.find(W + "b") is None:
        etree.SubElement(rpr, W + "b")
    if style.get("underline"):
        u = rpr.find(W + "u")
        if u is None:
            u = etree.SubElement(rpr, W + "u")
        u.set(W + "val", "single")
    return rpr


def _add_run(paragraph: etree._Element, text: str, rpr: etree._Element) -> etree._Element:
    r = etree.SubElement(paragraph, W + "r")
    if rpr is not None:
        r.append(deepcopy(rpr))
    t = etree.SubElement(r, W + "t")
    t.text = text
    t.set(XML_SPACE, "preserve")
    return r


def set_cell_text(tc: etree._Element, value: str, label_tc: Optional[etree._Element] = None,
                  style: Optional[dict] = None) -> str:
    """往空值格写入。若格内已有内容则改为追加，绝不覆盖已有文字。"""
    existing = "".join((t.text or "") for t in t_nodes(tc)).strip()
    p = _first_para(tc)
    rpr = apply_style(resolve_rpr(tc, label_tc), style)
    if existing:
        _add_run(p, " " + value, rpr)
        return "appended"
    _add_run(p, value, rpr)
    return "set"


def append_cell_text(tc: etree._Element, value: str, label_tc: Optional[etree._Element] = None,
                     style: Optional[dict] = None) -> str:
    """在填表说明末尾追加一段，保留原说明。"""
    paras = tc.findall(W + "p")
    p = paras[-1] if paras else _first_para(tc)
    rpr = apply_style(resolve_rpr(tc, label_tc), style)
    _add_run(p, value, rpr)
    return "appended"


def insert_inline(tc: etree._Element, pre: str, post: str, value: str) -> str:
    """替换格内 'pre 空白 post' 的空白段为 value。"""
    text = flow_text(tc)
    if pre and post:
        pat = re.escape(pre) + r"([ \u3000\n]{1,})" + re.escape(post)
        m = re.search(pat, text)
        if m:
            replace_range(tc, m.start(1), m.end(1), " " + value + " ")
            return "inline"
        # pre 不存在时退化为插入 pre 之后
        idx = text.find(pre)
        if idx >= 0:
            replace_range(tc, idx + len(pre), idx + len(pre), " " + value)
            return "inline_after_pre"
        return "not_found"
    if post:
        idx = text.find(post)
        if idx >= 0:
            replace_range(tc, idx, idx, value)
            return "inline_before_post"
    return "not_found"


def set_checkbox(tc: etree._Element, option: str, mark: str = _CHAR_MARK) -> str:
    """勾选 tc 内指定选项。先精确匹配，再前缀匹配。

    下标统一基于 flow_text，与注册期（anchors）看到的字符流一致。
    """
    text = flow_text(tc)
    opts = cell_options(text)
    if not opts:
        return "no_box"
    target = _squash(option)
    if not target:
        return "empty_option"

    hit = None
    for lab, idx in opts:
        if _squash(lab) == target:
            hit = idx
            break
    if hit is None:
        # 前缀匹配可能同时命中多个（'乙类' vs '乙类且没有支付限定条件'/'乙类但有支付限定条件'），
        # 取公共前缀最长、额外文字最少的那个，不要抓到第一个就勾
        best = None
        for lab, idx in opts:
            sq = _squash(lab)
            if not sq:          # 空前缀会匹配任何目标，必须跳过
                continue
            if sq.startswith(target) or target.startswith(sq):
                lcp = len(_common_prefix(sq, target))
                rank = (lcp, -len(sq))
                if best is None or rank > best[0]:
                    best = (rank, idx)
        hit = best[1] if best else None
    if hit is None:
        return "option_not_found"
    if text[hit] not in BOX_CHARS:
        return "option_not_found"
    s, e = flow_to_w(tc, hit, hit + 1)
    replace_range(tc, s, e, mark)
    return "checked"


def set_paren_mark(tc: etree._Element, option: str, mark: str = "√") -> str:
    """往 '是（   ）' 的括号里打勾。选项名比对容忍 '（  ）' 尾巴。"""
    text = flow_text(tc)
    opts = paren_options(text)
    if not opts:
        return "no_paren"
    target = _squash(option)
    if not target:
        return "empty_option"
    hit = None
    for lab, s, n, inner in opts:
        if _squash(lab) == target:
            hit = (s, n)
            break
    if hit is None:
        best = None
        for lab, s, n, inner in opts:
            sq = _squash(lab)
            if sq and (sq.startswith(target) or target.startswith(sq)):
                rank = (len(_common_prefix(sq, target)), -len(sq))
                if best is None or rank > best[0]:
                    best = (rank, (s, n))
        hit = best[1] if best else None
    if hit is None:
        return "option_not_found"
    ws, we = flow_to_w(tc, hit[0], hit[0] + max(1, hit[1]))
    replace_range(tc, ws, we, mark)
    return "marked"


def label_core(label: str) -> str:
    """标签主体：去空白、去尾部冒号与斜杠占位。"""
    core = "".join(ch for ch in (label or "") if not ch.isspace())
    return core.rstrip("：:").rstrip(_PLACEHOLDER)


def label_pattern(label: str) -> str:
    """逐字容忍空格/换行的标签定位正则（末尾可选冒号）。

    模板里把一个词拆成 '零 售' / '医保\n类别' 这种排版很常见，只能按字符序列匹配。
    空标签返回空串，调用方当"无法定位"处理，避免误插到文本开头。

    冒号后面不能再接空白容忍：否则 '联系人：      ' 的空白会被算进匹配，
    写入退化成"在空白后面插入"，留下 '联系人：      蒋泽华' 这种大空洞。
    """
    core = label_core(label)
    if not core:
        return ""
    body = r"[ \u3000\n]*".join(re.escape(ch) for ch in core)
    return body + r"[ \u3000\n]*(?:[：:])?"


def write_after_label(el: etree._Element, label: str, value: str) -> str:
    """在 '标签：' 后的填空位写值（同格多位 / 标签格自身追加）。

    策略：标签后假设有一段占位符（空格/下划线/斜杠），有则覆写它，没有则插入。
    标签本身不带冒号时自动补一个全角冒号，否则值会紧贴在标签字上。
    """
    text = flow_text(el)
    if not text.strip():
        return "empty_target"
    pat = label_pattern(label)
    if not pat:
        return "pattern_not_found"
    m = re.search(pat, text)
    if not m:
        return "pattern_not_found"
    end = m.end()
    j = end
    while j < len(text) and text[j] in _PLACEHOLDER:
        j += 1
    had_colon = bool(re.search(r"[：:]", m.group(0)))
    head = "" if had_colon else "："
    if j > end:
        s, e = flow_to_w(el, end, j)
        replace_range(el, s, e, head + value + " ")
        return "after_label_blank"
    s, e = flow_to_w(el, end, end)
    replace_range(el, s, e, head + value)
    return "after_label"


def write_date_ymd(el: etree._Element, label: str, value: str) -> str:
    """把 '申请日期：      年     月     日' 整段骨架覆写为 '标签：YYYY年M月D日'。"""
    m = re.fullmatch(r"(\d{4})[年\-/.](\d{1,2})[月\-/.](\d{1,2})日?", (value or "").strip())
    if not m:
        return "bad_date"
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    pat_src = label_pattern(label)
    if not pat_src:
        return "pattern_not_found"
    pat = re.compile(pat_src +
                     r"[ \u3000_]*(?:[0-9０-９]+)?[ \u3000_]*年"
                     r"[ \u3000_0-9０-９]*月[ \u3000_0-9０-９]*日")
    text = flow_text(el)
    mm = pat.search(text)
    if not mm:
        return "pattern_not_found"
    s, e = flow_to_w(el, mm.start(), mm.end())
    replace_range(el, s, e, f"{label_core(label)}：{y}年{mo}月{d}日")
    return "date_ymd"


def insert_para_inline(p: etree._Element, label: str, value: str, keep_gap: int = 2) -> str:
    """段落内填空：把 '标签：   ' 的空白段换成 '标签：值  '，保留后续标签不被顶掉太多。"""
    text = raw_text(p)
    pat = re.escape(label) + r"[：:]+([ \u3000]{2,})"
    m = re.search(pat, text)
    if not m:
        return "pattern_not_found"
    tail = " " * keep_gap
    replace_range(p, m.start(1), m.end(1), value + tail)
    return "para_inline"


def _squash(s: str) -> str:
    return re.sub(r"[ \u3000\n、,，;；:：]", "", s or "")


def _common_prefix(a: str, b: str) -> str:
    i = 0
    while i < len(a) and i < len(b) and a[i] == b[i]:
        i += 1
    return a[:i]
