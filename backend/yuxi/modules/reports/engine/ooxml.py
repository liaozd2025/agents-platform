# -*- coding: utf-8 -*-
"""OOXML 包读写：只解析需要改的 XML 部件，其余条目（图片等）原样透传。

设计要点：
- 注册期只读 XML 部件，不加载图片，几千份模板也能快速扫描
- 填充期写回时，未被修改的 zip 条目保留原始 compress_type，图片不重压缩
"""
from __future__ import annotations

import hashlib
import io
import os
import zipfile
from typing import Dict, Optional, Tuple

from lxml import etree

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
W = "{%s}" % W_NS
XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
# 内容控件的复选框与重复节挂在扩展命名空间上（Word 2010 / 2013），
# 只查 W_NS 就永远发现不了它们。
W14 = "{http://schemas.microsoft.com/office/word/2010/wordml}"
W15 = "{http://schemas.microsoft.com/office/word/2012/wordml}"
O_NS = "{urn:schemas-microsoft-com:office:office}"

# 需要参与解析/填充的部件
_TARGET_PARTS = ("document", "header", "footer", "footnotes", "endnotes")


def is_target_part(name: str) -> bool:
    if not (name.startswith("word/") and name.endswith(".xml")):
        return False
    base = os.path.basename(name)
    return any(base.startswith(k) for k in _TARGET_PARTS)


def read_parts(path: str) -> Dict[str, etree._Element]:
    """返回 {部件名: lxml Element}"""
    parts: Dict[str, etree._Element] = {}
    with zipfile.ZipFile(path) as z:
        for name in z.namelist():
            if is_target_part(name):
                try:
                    parts[name] = etree.fromstring(z.read(name))
                except etree.XMLSyntaxError:
                    continue
    return parts


def parts_to_bytes(root: etree._Element) -> bytes:
    return etree.tostring(
        root, xml_declaration=True, encoding="UTF-8", standalone=True
    )


def write_with_overrides(src: str, dst: str, overrides: Dict[str, bytes]) -> None:
    """把 src 复制成 dst，仅替换 overrides 里的条目，其余原样透传。"""
    os.makedirs(os.path.dirname(os.path.abspath(dst)), exist_ok=True)
    tmp = dst + ".tmp"
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(tmp, "w") as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename in overrides:
                info = zipfile.ZipInfo(item.filename, date_time=item.date_time)
                info.compress_type = zipfile.ZIP_DEFLATED
                zout.writestr(info, overrides[item.filename])
            else:
                info = zipfile.ZipInfo(item.filename, date_time=item.date_time)
                info.compress_type = item.compress_type  # 保留原始压缩方式
                zout.writestr(info, data)
    os.replace(tmp, dst)


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------- 文本工具

def norm(s: str) -> str:
    """标签归一化：去空白、去冒号、去书名号和星号，用于同义词匹配。"""
    if not s:
        return ""
    out = []
    for ch in s:
        if ch.isspace() or ch in "\u3000:：*＊_＿":
            continue
        out.append(ch)
    return "".join(out)


def tc_text(tc: etree._Element, join_para: bool = True) -> str:
    """单元格文本。段落之间用 \\n 连接（表格内换行常写成多段落或 w:br）。

    本格自带的文本框/图形框里的文字不算格内正文（见「叠加层」一节）。
    """
    chars = []
    for p in tc.iter(W + "p"):
        if join_para and chars:
            chars.append("\n")
        for node in p.iter():
            if node.tag == W + "t":
                if _is_overlay(node, tc):
                    continue
                chars.append(node.text or "")
            elif node.tag == W + "br":
                chars.append("\n")
    text = "".join(chars)
    return text.replace("\xa0", " ").strip()


def p_text(p: etree._Element) -> str:
    chars = []
    for node in p.iter():
        if node.tag == W + "t":
            if _is_overlay(node, p):
                continue
            chars.append(node.text or "")
        elif node.tag == W + "br":
            chars.append("\n")
    return "".join(chars).replace("\xa0", " ")


def t_nodes(el: etree._Element):
    """el 子树里可读写的 w:t 节点（排除叠加层里的，见下方说明）。"""
    return [t for t in el.iter(W + "t") if not _is_overlay(t, el)]


def raw_text(el: etree._Element) -> str:
    """t 节点的原始字符流（不做段落拼接、不做 strip），供偏移量计算使用。"""
    return "".join((t.text or "") for t in t_nodes(el))


# ---------------------------------------------------------------- 叠加层
# 文本框（w:txbxContent）、浮动图形框（w:framePr/VML）里的段落不属于本格正文：
# 一份 .docx 里同一段文字常在 mc:AlternateContent 的 Choice/Fallback 里存两遍，
# 直接当格内文本读会读成双份标签，写进去还可能只改到看不见的那一份。
# 读端（tc_text/p_text/flow/raw_text）与写端（t_nodes/replace_range）必须共用
# 这一个判定，否则 flow 下标与 w:t 下标会错位。

_VML_NS = "{urn:schemas-microsoft-com:vml}"
_OVERLAY_TAGS = {W + "txbxContent", _VML_NS + "textbox", _VML_NS + "shape",
                 W + "pict", W + "drawing", W + "object"}


def _is_overlay(node: etree._Element, stop: Optional[etree._Element] = None) -> bool:
    """该节点是否活在文本框/图形框这类叠加层里（只向上查到 stop 为止）。"""
    a = node.getparent()
    while a is not None and a is not stop:
        if a.tag in _OVERLAY_TAGS:
            return True
        a = a.getparent()
    return False


def in_overlay(el: etree._Element) -> bool:
    """整段/整格本身是不是叠加层里的内容。"""
    return _is_overlay(el)


# ---------------------------------------------------------------- 域代码
# PAGE / NUMPAGES / DATE / REF / ADDIN 这类域：字面值由 Word 每次打开时重算，
# 程序往它上面写字面量等于永久破坏自动更新；指令文本（w:instrText）本身不可见，
# 但域结果（fldChar begin~separate 之间的 w:t）是可见的，仍按原文读。


def field_instr(el: etree._Element) -> list:
    """el 内的域指令列表（去空白、大写关键字），空列表表示没有域。"""
    out = []
    for n in el.iter(W + "instrText"):
        s = (n.text or "").strip()
        if s:
            out.append(s)
    return out


def has_field_code(el: etree._Element) -> bool:
    return bool(field_instr(el))


# 内容控件（w:sdt）里值长什么样，由 sdtPr 挂的那个子元素决定。统称「内容控件」不够：
# 往日期控件塞字符串、往图片控件塞文本、把分组容器当落点写字，都是破坏性写入。
_SDT_PR_KIND = {
    "text": "content_control_text",
    "rich": "content_control_rich",
    "date": "content_control_date",
    "dropList": "content_control_choice",
    "comboBox": "content_control_choice",
    "picture": "content_control_picture",
    "group": "content_control_group",
    "grouping": "content_control_group",
    "citation": "content_control_auto",
    "docPartObj": "content_control_auto",
    "equation": "content_control_auto",
    "figureCaption": "content_control_auto",
    "tableOfContents": "content_control_auto",
    "bibliography": "content_control_auto",
    "users": "content_control_auto",
    "contentBlockList": "content_control_auto",
}


def _inside_sdt(node: etree._Element) -> bool:
    a = node.getparent()
    while a is not None:
        if a.tag == W + "sdt":
            return True
        a = a.getparent()
    return False


def _on_true(val: Optional[str]) -> bool:
    return (val or "").strip().lower() in ("1", "true", "on", "y", "yes")


# 一个位置可以同时命中几种机制（既是控件又带域，控件里还预先勾了）。
# 返回顺序按“哪条最该当结论”排：已勾必须比“它是个控件”优先，
# 否则调用方取首个 kind 时会把已定结论的勾选位当成空位去填。
_KIND_RANK = {
    "control_checked": 0,
    "form_field_checkbox": 10, "form_field_dropdown": 11, "form_field_image": 12,
    "form_field_text": 13,
    "auto_formula": 20,
    "content_control_picture": 30, "content_control_check": 31, "content_control_date": 32,
    "content_control_choice": 33, "content_control_auto": 34, "content_control_group": 35,
    "content_control_repeat": 36, "content_control_rich": 37, "content_control_text": 38,
    "content_control": 39,
    "field_code": 40,
    "activex_control": 50, "ole_object": 51,
    "bookmark": 90,
}


def control_kinds(el: etree._Element) -> list:
    """el 里出现的「非纯文本」填写机制名。

    窗体域（Legacy Form Fields）、内容控件（SDT）、ActiveX/OLE 的值不在 w:t 里，而在
    ffData / sdtPr / 对象属性里，文本层完全看不见它们。本函数只负责“发现”，
    写入器尚不支持的一律先发现再登记，所以宁可多报一类，不能静默丢掉。
    """
    kinds = []
    # 1) 旧式窗体域：ffData 下的子元素。落在 sdt 里的那些归内容控件，别重复计。
    for tag, name in (("checkBox", "form_field_checkbox"), ("textForm", "form_field_text"),
                      ("ddList", "form_field_dropdown"), ("calc", "auto_formula"),
                      ("image", "form_field_image"), ("textInput", "form_field_text")):
        if any(True for n in el.iter(W + tag) if not _inside_sdt(n)):
            kinds.append(name)
    # 2) 内容控件按子型报：一份模板里可能同时有日期控件和下拉控件。
    sdt_names = set()
    for sdt in el.iter(W + "sdt"):
        pr = sdt.find(W + "sdtPr")
        one = set()
        if pr is not None:
            for ch in pr:
                name = _SDT_PR_KIND.get(etree.QName(ch).localname)
                if name:
                    one.add(name)
            for ch in pr.iter():
                local = etree.QName(ch).localname
                if local == "checkbox" or (local == "contentControl"
                                           and (ch.get(W15 + "appearance") or "") == "checkbox"):
                    one.add("content_control_check")
                elif local in ("repeatingSection", "repeatingSectionItem"):
                    one.add("content_control_repeat")
                elif local == "group":
                    one.add("content_control_group")
                elif local == "datePicker":
                    one.add("content_control_date")
        sdt_names.update(one or {"content_control"})
    kinds.extend(sorted(sdt_names))
    # 3) 控件「已经勾上了」：勾选态是属性不是字符，读不回来就会把已定结论当空位去填
    #    （与 <w:sym> 是同一类事故，只是换了一个载体）。
    for n in el.iter(W + "default"):
        p = n.getparent()
        if p is not None and p.tag == W + "checkBox" and _on_true(n.get(W + "val")):
            kinds.append("control_checked")
            break
    else:
        for n in el.iter(W14 + "checked"):
            if _on_true(n.get(W14 + "val")):
                kinds.append("control_checked")
                break
    if any(True for _ in el.iter(W + "fldChar")):
        kinds.append("field_code")
    if any(True for _ in el.iter(W + "bookmarkStart")):
        kinds.append("bookmark")
    # 4) ActiveX / OLE 对象：值在控件属性或子文档部件里，文本层什么都读不到。
    ole = set()
    for n in el.iter(O_NS + "OLEObject"):
        prog = (n.get("ProgID") or n.get(O_NS + "ProgID") or "").lower()
        ole.add("activex_control" if prog.startswith("forms.") else "ole_object")
    kinds.extend(sorted(ole))
    seen: list = []
    for k in kinds:
        if k not in seen:
            seen.append(k)
    seen.sort(key=lambda k: _KIND_RANK.get(k, 80))
    return seen


def control_aliases(el: etree._Element) -> list:
    """控件自带的「这儿该填什么」提示：内容控件的 w:alias、窗体域的 w:name。

    这些文本不在 w:t 里，靠正文匹配永远得不到；先把它随位置登记进映射表，
    才谈得上以后拿它当标签用。注意只取 ffData 下的 w:name——w:name 在样式、
    书签等各处都在用，整篇扫会把样式名当成填写位标签。
    """
    out: list = []
    for n in el.iter(W + "alias"):
        v = (n.get(W + "val") or "").strip()
        if v and v not in out:
            out.append(v)
    for ff in el.iter(W + "ffData"):
        for n in ff.findall(W + "name"):
            v = (n.get(W + "val") or "").strip()
            if v and v not in out:
                out.append(v)
    return out[:6]


# ---------------------------------------------------------------- 符号字体
# 选项框/勾常见的不只是字面 □☑，还有 <w:sym w:font="Wingdings 2" w:char="0052"/> 这种
# 符号字体引用：它没有 w:t，raw_text/tc_text/flow_text 全都读不到。实测一份 .doc 里有
# 115 个这样的节点——“模板已经打好的勾”就匿在此类，读不到就会把已定结论的选项
# 当成空位自动填。这些函数只供**识别与分类**使用，绝不能混进 flow 下标基准，
# 否则写入端的偏移量会错位。

_SYM_FONTS = ("wingdings", "wingdings 2", "wingdings 3", "symbol", "webdings", "marlett")

# (字体, 码位) -> 归一化字符。只收录实测与常见写法确定无误的部分，
# 其余符号字体码位一律当“未勾的框”（保守方向：不会把空位误判成已有结论）。
_SYM_MARK = {
    ("wingdings 2", 0x52): "\u2611",      # R  -> ☑
    ("wingdings 2", 0x53): "\u2612",      # S  -> ☒
    ("wingdings 2", 0x33): "\u2611",      # 3  -> ☑
    ("marlett", 0x75): "\u2611",          # u  -> ☑（Windows 复选框字体）
    ("marlett", 0x66): "\u25c9",          # f  -> ◉（单选已选）
    ("webdings", 0x32): "\u2714",         # 2  -> ✔
}
_SYM_BOX = {
    ("wingdings 2", 0x50): "\u25a1",      # P  -> □
    ("wingdings 2", 0x51): "\u25a1",
    ("wingdings 2", 0xA3): "\u2751",      # £  -> ❑
    ("wingdings 2", 0xA4): "\u2750",      # ¤  -> ❒
    ("marlett", 0x64): "\u25a1",          # d  -> □
    ("marlett", 0x6F): "\u25cb",          # o  -> ○（单选未选）
}


def _sym_font(name: str) -> str:
    return (name or "").strip().lower()


def _sym_code(raw: str) -> Optional[int]:
    """'0052' / 'F052' / '52' 都换成码位 0x52（F0xx 是私有区的 Bmp 偏移写法）。"""
    try:
        v = int(raw or "0", 16)
    except ValueError:
        return None
    if v > 0xFF:
        v &= 0xFF
    return v


def sym_glyphs(el: etree._Element) -> list:
    """el 内每个 <w:sym> 的归一化字符；未知码位按未勾框 '□' 处理。"""
    out = []
    for s in el.iter(W + "sym"):
        if _is_overlay(s, el):
            continue
        font = _sym_font(s.get(W + "font") or "")
        code = _sym_code(s.get(W + "char") or "")
        if code is None:
            continue
        key = (font, code)
        if key in _SYM_MARK:
            out.append(_SYM_MARK[key])
        elif key in _SYM_BOX:
            out.append(_SYM_BOX[key])
        elif any(font.startswith(f) for f in _SYM_FONTS):
            out.append("□")
    return out


def sym_text(el: etree._Element) -> str:
    """符号字体读回来的可见字符（仅供分析，不计入写入下标）。"""
    return "".join(sym_glyphs(el))


def has_sym_mark(el: etree._Element) -> bool:
    """该位置是不是用符号字体打好了勾（模板已有结论）。"""
    return any(ch in "☑☒✔✓√" for ch in sym_glyphs(el))


# ---------------------------------------------------------------- 流文本
# 复选框/括号选项的下标必须「读」和「写」用同一套字符流，否则多段落格子会错位：
#   raw_text  —— 没有段落分隔，'□新药' 和下一段的 '挂网ID号：' 会粘成一个标签
#   tc_text   —— 段落间补了 \n，但这些 \n 不存在于 w:t 里，下标对不上 replace_range
# flow 保留段落换行（虚拟字符，无所属节点），并给出「流下标 -> w:t 下标」的映射。

def _flow_items(el: etree._Element):
    """[(字符, 所属 w:t 节点 or None)]，段落之间插入虚拟换行。"""
    items = []
    paras = [el] if el.tag == W + "p" else list(el.iter(W + "p"))
    for pi, p in enumerate(paras):
        if pi:
            items.append(("\n", None))
        for node in p.iter():
            if node.tag == W + "t":
                if _is_overlay(node, el):
                    continue
                for ch in (node.text or ""):
                    items.append((ch, node))
            elif node.tag == W + "br":
                items.append(("\n", node))
    return items


def flow_text(el: etree._Element) -> str:
    """带段落换行的字符流，供选项解析与标签定位（不 strip）。"""
    return "".join(ch for ch, _ in _flow_items(el))


def flow_to_w(el: etree._Element, start: int, end: Optional[int] = None) -> Tuple[int, int]:
    """把 flow 下标区间换算成 w:t 字符流下标区间。

    虚拟换行（段落分隔）没有所属节点，跳过它们；末尾插入时 start=end=总长，
    此时循环内不会命中，必须落到 wi 上，否则会插到最后一个字符之前。
    """
    if end is None or end < start:
        end = start
    s = e = None
    wi = 0
    for i, (ch, node) in enumerate(_flow_items(el)):
        if node is None:
            continue
        if s is None and i >= start:
            s = wi
        if e is None and i >= end:
            e = wi
            break
        wi += 1
    if s is None:
        s = wi
    if e is None:
        e = wi
    return s, e


def replace_range(el: etree._Element, start: int, end: int, new_text: str) -> bool:
    """在 el 的所有 w:t 节点拼成的字符流里，把 [start, end) 替换成 new_text。

    保留每个节点的既有 rPr（即保留格式）。返回是否成功。
    """
    nodes = t_nodes(el)
    if not nodes:
        return False
    texts = [n.text or "" for n in nodes]
    ranges = []
    pos = 0
    for x in texts:
        ranges.append((pos, pos + len(x)))
        pos += len(x)
    total = pos
    if not (0 <= start <= end <= total):
        return False

    if start == end:  # 纯插入
        for i, (s, e) in enumerate(ranges):
            if s <= start <= e:
                off = start - s
                texts[i] = texts[i][:off] + new_text + texts[i][off:]
                _flush(nodes, texts)
                return True
        texts[-1] = texts[-1] + new_text
        _flush(nodes, texts)
        return True

    covered = False
    for i, (s, e) in enumerate(ranges):
        if e <= start or s >= end:
            continue
        ls = max(start - s, 0)
        le = min(end - s, len(texts[i]))
        if not covered:
            texts[i] = texts[i][:ls] + new_text + texts[i][le:]
            covered = True
        else:
            texts[i] = texts[i][:ls] + texts[i][le:]
    _flush(nodes, texts)
    return covered


def _flush(nodes, texts) -> None:
    for n, txt in zip(nodes, texts):
        n.text = txt
        if txt and (txt[0].isspace() or txt[-1].isspace()):
            n.set(XML_SPACE, "preserve")
