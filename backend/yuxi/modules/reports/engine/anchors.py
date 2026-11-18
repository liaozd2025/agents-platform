# -*- coding: utf-8 -*-
"""候选锚点提取 + 置信度打分。

产出的是"候选"，不是"结论"：高置信度自动进映射表，低置信度进 unresolved 交人工确认。
这是几千份模板能自动化的前提——机器做 80%，人只审 20%。

七种锚点形态（真实医院模板里都出现了）：
  cell_blank        标签格 + 右邻空格            -> set
  cell_append       标签格 + 右邻说明长文          -> append
  cell_inline       格内 '一次__次/日' 占位        -> insert_inline
  checkbox          '是□ 否□' / '□甲类 □乙类'     -> checkbox
  paren_group       '是（   ）  否（   ）'         -> paren_mark（往括号里打 √）
  cell_label        一个格里挤了多个 '剂型： 规格：' -> insert_after_label
  cell_own          标签格右侧没有空格（排版歧义）    -> insert_after_label（写在标签自己后面）
  para_label/para_date 段落里的 '接收编号：' / '填表日期 年 月 日'
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass, field
from typing import Dict, List, Optional, Tuple

from lxml import etree

from . import slots
from .ooxml import (W, control_aliases, control_kinds, field_instr, flow_text, has_sym_mark,
                    in_overlay, norm,
                    p_text, tc_text, raw_text, sym_text)
from .grid import Cell, build_grid, grid_index, iter_tables

BOX_CHARS = "□■☑▢◻○●"
MARK_CHARS = "☑√■"
CJK = "\u4e00-\u9fa5"

_CHAR_RE = re.compile(rf"[{CJK}A-Za-z0-9]")

# 格内/段内 "标签：xxx" 的标签部分（不含冒号）
# 注意：量化区间必须写成 {{2,16}}，否则 f-string 会把 {2,16} 当成元组表达式插值进去
_INNER_LABEL_RE = re.compile(rf"([{CJK}A-Za-z0-9（）()·/]{{2,16}})[ \u3000]*[：:]")
# 括号填空：'是（   ）'、'否(  )'；括号内只允许空白/下划线才算填空位
# 注意：括号后的空白必须归入捕获组，否则组起点会落到右括号上，写入时会把右括号本身替掉
_PAREN_OPT_RE = re.compile(
    rf"([^{CJK}\s（()）\[\]□■☑▢◻○●：:,.;、]{{1,10}})"
    r"[ \u3000]*[（(]([^）)]{0,20})[）)]"
)
_PAREN_CJK_OPT_RE = re.compile(
    rf"([{CJK}]{{1,6}})[ \u3000]*[（(]([^）)]{{0,20}})[）)]"
)
# 年月日骨架：'申请日期：      年     月     日' / '填表日期    年   月日'
_DATE_SKELETON_RE = re.compile(
    rf"([{CJK}A-Za-z]{{2,14}})[：:]?[ \u3000_]*[0-9０-９]*[ \u3000_]*年"
    r"[ \u3000_0-9０-９]*月[ \u3000_0-9０-９]*日"
)
# 这些词太泛，只允许在"标签格 + 空右邻"的经典形态下认领，不允许自我追加
_GENERIC_LABELS = {"其他", "备注", "说明", "附件", "内容", "要求", "注"}
# 签字/审核/讨论区：这些位置的值是流程里人工填的，一经自动写入就是业务事故
_BLOCK_WORDS = ("签名", "签字", "盖章", "审核", "审查", "审批", "意见", "讨论",
                "记录", "表决", "投票", "承诺", "否决", "复评", "评分", "得分")
_SENTENCE_PUNCT = "。？！?!；;，,"
_OPT_PUNCT = "。？！?!；;，,：:《》"
_HAS_SENT_PUNCT = re.compile(rf"[{_SENTENCE_PUNCT}]")
_HAS_OPT_PUNCT = re.compile(rf"[{_OPT_PUNCT}]")
_LABEL_CHARS_RE = re.compile(rf"[^{CJK}A-Za-z0-9（）()·]")
# 量化评分表：整张表是评审专家打分用的，申请人不填，逐格识别之前先整表跳过
_SCORE_TABLE_RE = re.compile(r"分值|得分|评分|复评|打分")
# 章节标题（'一、药学特性(28分)'）不是字段标签；整串必须是标题或 'N分' 才算，
# 不能不加锚点地找子串，否则 '2026年2月3日' 之外的正常标签也会被误屏蔽
_HEADING_RE = re.compile(rf"^[一二三四五六七八九十]+、|^(?:\d+(?:\.\d+)?\s*[分人])$|[（(]\d+(?:\.\d+)?\s*分[）)]$")


@dataclass
class Candidate:
    kind: str            # cell_blank / cell_inline / cell_append / checkbox / paren_group /
                         # cell_label / cell_own / para_label / para_date / para_inline
    part: str
    label: str
    field_key: Optional[str]
    confidence: float
    mode: str            # set / append / insert_inline / checkbox / paren_mark /
                        # insert_after_label / date_ymd
    loc: dict = field(default_factory=dict)
    options: List[str] = field(default_factory=list)
    inline: Optional[dict] = None      # {"pre":..,"post":..}
    para_hint: Optional[str] = None
    text_len: int = 0
    note: str = ""
    # 四轴类型（slots 分类器打的标，不参与也不改动置信度判定）
    carrier: str = ""      # 值落在什么版面上
    slot: str = ""         # 要写进去的是什么形态的值
    structure: str = ""    # 一问 / 一格多问 / 逐行矩阵
    policy: str = ""       # auto / review / never / locked / structural
    why: str = ""          # 归类依据，供人工与模型回看

    def to_dict(self):
        d = asdict(self)
        d["confidence"] = round(self.confidence, 3)
        return d


# ------------------------------------------------------------------ 小工具
def _segments_with_ws(text: str):
    """找 'pre <空格串> post' 结构，返回 (pre, ws, post) 或 None。"""
    m = re.search(rf"([^ \u3000\n]+)([ \u3000\n]{{1,}})([^ \u3000\n]+)", text)
    if m:
        return m.group(1), m.group(2), m.group(3)
    return None


def cell_options(text: str):
    """切出复选框选项，返回 [(label, box_index)]，下标基于传入的同一文本。

    表格里三种写法都存在，必须都支持：
      后缀式：'是□ 否□'                -> 标签在方框前
      前缀式：'□是      □否'            -> 标签在方框后
      自带组标签的前缀式：'医保类别：□甲类 □乙类'  -> 组标签在第一个方框之前
    样式用「方框摆哪一侧能读到标签」投票判定，而不是只看文本开头，
    否则带组标签的一行会被误读成'医保类别：'是一个选项。
    """
    boxes = [i for i, ch in enumerate(text) if ch in BOX_CHARS]
    if not boxes:
        return []
    segs, prev = [], 0
    for i in boxes:
        segs.append(text[prev:i])
        prev = i + 1
    segs.append(text[prev:])
    head, tail = segs[0].strip(), segs[-1].strip()

    pre_votes = post_votes = 0
    for i in boxes:
        if _CHAR_RE.match(text[i - 1] if i > 0 else ""):
            pre_votes += 1
        if _CHAR_RE.match(text[i + 1] if i + 1 < len(text) else ""):
            post_votes += 1
    if post_votes > pre_votes:
        prefix = True
    elif pre_votes > post_votes:
        prefix = False
    elif head.endswith(("：", ":")) or not head or tail:
        prefix = True
    else:
        prefix = False

    out = []
    if prefix:
        for k, i in enumerate(boxes):
            end = boxes[k + 1] if k + 1 < len(boxes) else len(text)
            seg = text[i + 1:end].split("\n")[0].strip(" \u3000,、;；/|")
            out.append((seg, i))
    else:
        p0 = 0
        for i in boxes:
            seg = text[p0:i].strip(" \u3000,、;；/|")
            seg = seg.split("\n")[-1].strip()
            out.append((seg, i))
            p0 = i + 1
    return out


def checkbox_head(text: str) -> str:
    """选项组自带的组标签：'医保类别：□甲类 □乙类' -> '医保类别'。无则返回空。"""
    boxes = [i for i, ch in enumerate(text) if ch in BOX_CHARS]
    if not boxes:
        return ""
    head = text[:boxes[0]].strip()
    return head.rstrip("：:").strip() if head.endswith(("：", ":")) else ""


def valid_options(labels: List[str]) -> List[str]:
    """选项名过滤：带标点或过长的是「下一行的标签」，不是选项。"""
    return [l for l in labels
            if l and len(l) <= 24 and not _HAS_OPT_PUNCT.search(l)]


def _match_strong(fd, label: str) -> Optional[str]:
    """只接受精确/紧凑命中（用于拆行标签的拼接判断，避免 2 字标签乱认）。"""
    if not label or _blocked(label):
        return None
    return fd.match(label, allow_contains=False)


def _match(fd, label: str) -> Optional[str]:
    """带黑名单的字典匹配：签字/审核/讨论区一律不允许自动认领。"""
    if not label or _blocked(label):
        return None
    return fd.match(label)


def _blocked(label: str) -> bool:
    n = norm(label)
    return any(b in n for b in _BLOCK_WORDS) or bool(_HEADING_RE.search(n))


def _is_score_table(cells) -> bool:
    """评分表：独立的短格子里出现「分值/得分/复评」这类列标题，且至少两处。

    只看"表里提没提评分"会误杀整张申请表：22号把「新药评估量化评分」写在一个
    跨满整行的大格子里，那张表主体仍是申请人要填的药品信息。
    """
    hits = 0
    for c in cells:
        t = _compact(c.text or "")
        if 2 <= len(t) <= 14 and _SCORE_TABLE_RE.search(t):
            hits += 1
    return hits >= 2


def _compact(s: str) -> str:
    s = norm(s or "")
    return re.sub(r"[（(][^）)]*[）)]", "", s)


def _is_generic(label: str) -> bool:
    return _compact(label) in _GENERIC_LABELS


def _has_options(c: Optional[Cell]) -> bool:
    """右侧那格是不是选项格（由 ①/② 分支负责，⑤⑥ 不抢）。

    选项框除了字面 □，还有符号字体形态（<w:sym>），后者不进气流文本，
    必须单独看一跟，否则整组选项会被当成普通文字格。
    """
    if c is None:
        return False
    return bool(raw_box(c.text) or sym_text(c.tc)
                or paren_options(flow_text(c.tc)))


def raw_box(text: str) -> List[str]:
    return [ch for ch in text or "" if ch in BOX_CHARS]


def _is_col_header(cells, idx, c: Cell) -> bool:
    """列标题：下、下下两行同列都是空格子 -> 这是待填子表格的表头，不是可填位。

    只看下一行会误伤'商品名'这类下面接着奇偶交替排版的标签，所以要求连续两行。
    """
    b1 = idx.get((c.row + 1, c.col))
    if b1 is None or b1.text:
        return False
    b2 = idx.get((c.row + 2, c.col))
    return b2 is not None and not b2.text


def _blank_inner(s: str) -> bool:
    return not re.sub(r"[ \u3000_\uFF3F]", "", s or "")


def paren_options(text: str) -> List[Tuple[str, int, int, str]]:
    """'是（   ）  否（   ）' -> [(选项, 括号内起点, 括号内长度, 括号内原文)]。

    括号里是空白才算填空位，'目录(含国家集采)' 这类补充说明不算。
    """
    found = []
    for rx in (_PAREN_CJK_OPT_RE, _PAREN_OPT_RE):
        for m in rx.finditer(text):
            lab, inner = m.group(1).strip(), m.group(2)
            if not lab or not _blank_inner(inner):
                continue
            found.append((lab, m.start(2), len(m.group(2)), inner))
    # 两种正则可能重叠命中，按起点去重
    uniq: Dict[int, Tuple[str, int, int, str]] = {}
    for lab, s, n, inner in found:
        uniq.setdefault(s, (lab, s, n, inner))
    return [uniq[k] for k in sorted(uniq)]


def marked_options(text: str, mode: str) -> List[str]:
    """已经勾上的选项标签（用于校验：勾的是不是那一个）。

    括号分支不能复用 paren_options：写完后括号里有了 '√' 就不再是空白位，
    用空白位过滤会把刚打上去的勾漏掉，看起来像"一个都没勾"。
    """
    if mode == "checkbox":
        return [lab for lab, i in cell_options(text)
                if i < len(text) and text[i] == "☑"]
    if mode == "paren_mark":
        out: List[str] = []
        for m in re.finditer(r"[（(]([^（）()]{0,14})[）)]", text or ""):
            if not any(ch in MARK_CHARS for ch in m.group(1)):
                continue
            lm = re.search(rf"([{CJK}A-Za-z0-9]{{1,10}})[ \u3000]*$", (text or "")[:m.start()])
            out.append(lm.group(1) if lm else "")
        return out
    return []


def _cjk_len(s: str) -> int:
    return len(re.findall(rf"[{CJK}]", s or ""))


def _clean_label(txt: str) -> str:
    t = txt.replace("\n", "").strip()
    t = t.strip("*＊# ＃").strip()
    # 尾部常见 '：'、'：/'（'商品名：/'）、'  /'（'商品名  /'）这类排版残留
    t = re.sub(r"[：:/／\\\s]+$", "", t)
    return t.strip()


def _looks_like_label(txt: str) -> bool:
    t = txt.strip()
    if not t or len(t) > 30:
        return False
    if any(ch in t for ch in BOX_CHARS):
        return False
    if re.search(rf"[{_SENTENCE_PUNCT}]", t):
        return False
    if t.endswith(("：", ":")):
        return True
    # 短标签 + 无标点（表格里常见省略冒号），但必须像"标签"而不是单位后缀
    if _cjk_len(t) >= 2 and len(_LABEL_CHARS_RE.sub("", t)) <= 12:
        return True
    return False


def _label_lines(txt: str, blank_right: bool) -> List[str]:
    """格内文本 -> 候选标签（表格标签常换行，也可能带括号说明）。

    右邻是空格时放宽长度：像「创新性 + 一行括号说明」这种一格两行的标签，
    说明段只用来兜住排版，真正的标签是短的那一行。
    泛词（其他/备注）不从这里剔除：'其他' 在「一格两列」的综合评价表里是真标签。
    """
    lines = [l.strip() for l in (txt or "").split("\n") if l.strip()]
    if not lines:
        return []
    limit = 26 if blank_right else 14
    out: List[str] = []
    for l in lines:
        t = re.sub(r"^[（(][^）)]*[）)]$", "", l).strip()   # 整行是括号的说明行
        if not t or any(ch in t for ch in BOX_CHARS):
            continue
        if _HAS_SENT_PUNCT.search(t):
            continue
        t = _clean_label(t)
        core = _LABEL_CHARS_RE.sub("", t)
        if not t or len(core) > limit:
            continue
        if _cjk_len(t) >= 2 or re.match(r"^[A-Za-z]{2,}", t):
            if t not in out:
                out.append(t)
    return out


def _score(label: str, fd, kind: str, ctx: dict) -> float:
    s = 0.55
    if _match(fd, label):
        s += 0.30
    if norm(label).endswith(("：", ":")):
        s += 0.05
    if ctx.get("blank_target"):
        s += 0.05
    if ctx.get("vmerge"):
        s -= 0.15
    if ctx.get("long_text"):
        s -= 0.30
    if ctx.get("pre_marked"):
        s -= 0.25          # 模板里已经勾好了，自动改勾会破坏原结论
    if kind == "checkbox" or kind == "paren_group":
        s += 0.03
    if kind in ("para_inline", "para_label", "para_date"):
        s -= 0.03
    if kind in ("cell_label", "cell_own"):
        s -= 0.02          # 自我追加比"标签 + 空格"少一分结构证据
    if ctx.get("vertical"):
        s -= 0.10
    return max(0.0, min(0.99, s))


def _dedupe(cands: List[Candidate]) -> List[Candidate]:
    """同一 field_key + 同一落点只保留一条（复选框优先于自我追加）。"""
    seen: Dict[tuple, int] = {}
    out: List[Candidate] = []
    rank = {"checkbox": 0, "paren_mark": 0, "set": 1, "append": 2,
            "insert_inline": 3, "date_ymd": 4, "insert_after_label": 5}
    for c in cands:
        loc = c.loc or {}
        sig = (c.field_key, loc.get("part"), loc.get("table"), loc.get("row"),
               loc.get("col"), loc.get("para_text", "")[:40])
        if sig in seen:
            i = seen[sig]
            if rank.get(c.mode, 9) < rank.get(out[i].mode, 9):
                out[i] = c
            continue
        seen[sig] = len(out)
        out.append(c)
    return out


# ------------------------------------------------------------------ 主入口
def extract(parts: Dict[str, etree._Element], fd) -> List[Candidate]:
    cands: List[Candidate] = []

    for part, root in parts.items():
        # ---------- 表格内 ----------
        for ti, tbl in iter_tables(root, part):
            cells, ncols = build_grid(tbl, part, ti)
            if _is_score_table(cells):
                continue                       # 评分表里的 '有效性(17分)' 这类不是填空位
            idx: Dict[tuple, Cell] = grid_index(cells)
            for c in cells:
                txt = c.text
                if not txt:
                    continue
                ftxt = flow_text(c.tc)          # 与写入端同一套下标基准
                claimed: List[str] = []         # 本格已被认领的 field_key
                right = idx.get((c.row, c.col + c.span))
                blank_right = right is not None and not right.text

                # ① 方框选项组（含 '医保类别：□甲类 □乙类' 自带组标签式）
                grp = _checkbox_candidate(fd, cells, idx, c, ftxt, part)
                # ② 括号填空选项组 是（  ） 否（  ）
                if grp is None:
                    grp = _paren_candidate(fd, cells, idx, c, ftxt, part)
                if grp is not None:
                    cands.append(grp)
                    if grp.field_key:
                        claimed.append(grp.field_key)
                    # 选项格里可能还埋着其它标签（'…□新药⏎挂网ID号：'）
                    for lab in _inner_labels(txt, fd):
                        key = _match(fd, lab)
                        if not key or key in claimed or _is_generic(lab):
                            continue
                        claimed.append(key)
                        cands.append(Candidate(
                            kind="cell_label", part=part, label=lab, field_key=key,
                            confidence=_score(lab, fd, "cell_label", {}),
                            mode="insert_after_label", loc=c.loc, text_len=len(txt),
                            note="选项格里另带一个标签",
                        ))
                    continue

                # ③ 年月日骨架 '申请日期：      年     月     日'
                dy = _date_candidate(fd, txt, c.loc, part, "cell_date", -0.02)
                if dy:
                    cands.append(dy)
                    claimed.append(dy.field_key)

                # ④ 一格内挤了多个 '标签：___'（'剂型：  规格：     单位：盒'）
                lab = _pick_label(fd, txt, blank_right)
                lab_c = _compact(lab) if lab else ""
                for l2 in _inner_labels(txt, fd):
                    key = _match(fd, l2)
                    if not key or key in claimed or _is_generic(l2):
                        continue
                    if blank_right and lab_c and _compact(l2) == lab_c:
                        continue      # 右邻就是空格，交给经典的「标签+空格」写右邻
                    claimed.append(key)
                    cands.append(Candidate(
                        kind="cell_label", part=part, label=l2, field_key=key,
                        confidence=_score(l2, fd, "cell_label", {}),
                        mode="insert_after_label", loc=c.loc, text_len=len(txt),
                        note="标签与填空在同一格，值写在冒号后",
                    ))

                # ⑤ 经典形态：标签格 + 右邻
                if lab and _emit_neighbor(cands, fd, c, right, lab, claimed, part, ncols):
                    continue

                # ⑤b 右邻明明是空格、但标签太长被 _looks_like_label 的长度闸门拒了的：
                #     其中“审批/签字/讨论记录”这一类是**类型上就不该程序填**的位，
                #     不提出来就永远静默丢掉——“表格里东西没提全”有一半是它。
                #     只在分类器判为 never 时补提，其余一律不提，避免把表头/说明
                #     当字段提出一堆噪声候选。
                if lab is None and blank_right and not any(ch in txt for ch in BOX_CHARS):
                    own0 = _clean_label(txt)
                    probe = slots.annotate(kind="cell_blank", label=own0, text=txt)
                    if probe["policy"] == slots.POLICY_NEVER:
                        cands.append(Candidate(
                            kind="cell_blank", part=part, label=own0, field_key=None,
                            confidence=0.0, mode="set", loc=right.loc,
                            text_len=len(txt),
                            note="审批/签字类流程位：只登记类型，程序不代填",
                        ))
                        continue

                # ⑥ 标签右侧根本没有空格 -> 只能写在标签自己后面
                #     只接受精确/紧凑命中：包含匹配在自我追加形态下太容易误伤
                #     （'附件：…阐述通用名称药品优势…' 会被认成通用名）
                own = _clean_label(txt)
                key = _match_strong(fd, own)
                if (key and key not in claimed and not _is_generic(own)
                        and ("：" in txt or ":" in txt or not c.vmerge)
                        and not _is_col_header(cells, idx, c)
                        and not (("：" not in txt and ":" not in txt)
                                 and _has_options(right))):
                    claimed.append(key)
                    cands.append(Candidate(
                        kind="cell_own", part=part, label=own, field_key=key,
                        confidence=_score(own, fd, "cell_own", {"vmerge": c.vmerge}),
                        mode="insert_after_label", loc=c.loc, text_len=len(txt),
                        note="模板未给空格，值追加在标签同格内（需确认排版是否放得下）",
                    ))

        # ---------- 表格外段落 ----------
        for p in _body_paragraphs(root):
            txt = p_text(p)
            if not txt or not txt.strip():
                continue
            dy = _date_candidate(fd, txt, {"para_text": txt[:120]}, part, "para_date", -0.05,
                                 para=True)
            if dy:
                dy.loc = {"para_text": txt[:120]}
                dy.para_hint = txt[:120]
                cands.append(dy)
            for lab in _inner_labels(txt, fd):
                key = _match(fd, lab)
                if not key or _is_generic(lab):
                    continue
                cands.append(Candidate(
                    kind="para_label", part=part, label=lab, field_key=key,
                    confidence=_score(lab, fd, "para_label", {}),
                    mode="insert_after_label",
                    loc={"para_text": txt[:120]}, para_hint=txt[:120],
                    text_len=len(txt),
                    note="段落内填空，原文靠空格实现，值过长会挤动后续标签",
                ))
            # 只有标签没有冒号后的空格、且整段就是一个标签（如 '签名：'）不认领，交人工

    if cands:
        cands = _dedupe(cands)
        _tag_types(cands, parts)
    return cands


def _tag_types(cands: List[Candidate], parts: Dict[str, etree._Element]) -> None:
    """给每个候选打四轴类型（载体/答案/结构/策略）。

    只读已解析的格文本与符号形态，不改置信度也不改 mode：“多记一个类型”
    与“改变认领结论”必须是两件事，不然旧语料的落库结果会被分类器间接改掉。
    落点文本靠 (part, table) 级缓存取，一张表只重建一次网格。
    """
    grids: Dict[tuple, Dict[tuple, Cell]] = {}

    def cell_of(loc: dict) -> Optional[Cell]:
        part, ti = loc.get("part"), loc.get("table", 0)
        key = (part, ti)
        if key not in grids:
            g: Dict[tuple, Cell] = {}
            root = parts.get(part)
            if root is not None:
                tables = list(root.iter(W + "tbl"))
                if ti is not None and ti < len(tables):
                    cs, _n = build_grid(tables[ti], part, ti)
                    g = {(x.row, x.col): x for x in cs}
            grids[key] = g
        return grids[key].get((loc.get("row"), loc.get("col")))

    for c in cands:
        loc = c.loc or {}
        cell = cell_of(loc) if "row" in loc else None
        text = (cell.text if cell is not None
                else (c.para_hint or loc.get("para_text") or c.label or ""))
        text = text or ""
        marks = 1 if (cell is not None and has_sym_mark(cell.tc)) else None
        # 机制型事实：只有拿到真实元素才读得到（书签不算填写位，它是 Word 自己插的 _GoBack）
        fc = 0
        ctl = ""
        if cell is not None:
            fc = len(field_instr(cell.tc))
            ks = [k for k in control_kinds(cell.tc) if k != "bookmark"]
            ctl = ks[0] if ks else ""
        info = slots.annotate(
            kind=c.kind, label=c.label, text=text,
            options=len(c.options or []),
            paren_blanks=len(c.options or []) if c.kind == "paren_group" else 0,
            blank_target=(c.mode == "set"),
            long_text=bool("填表说明" in (c.note or "")),
            rows=text.count("\n") + 1,
            marks=marks, field_codes=fc, control=ctl,
        )
        c.carrier = info["carrier"]
        c.slot = info["slot"]
        c.structure = info["structure"]
        c.policy = info["policy"]
        c.why = info["why"]


def tag_candidate(c: Candidate, parts: Dict[str, etree._Element]) -> Candidate:
    """给单个候选打四轴类型（就地改并返回）。

    AI 新增的落点也必须带类型，不然闸门无从判断“那儿是不是禁区”，
    映射表里也会出现“引擎提的有类型、模型提的没类型”两套口径。
    """
    _tag_types([c], parts)
    return c


# ------------------------------------------------------------------ 不可见形态普查
FORM_SPOT_LIMIT = 60          # 逐位清单只列前这么多，计数仍是全量


def survey_forms(parts: Dict[str, etree._Element]) -> dict:
    """普查「文本层看不见」的填写机制：窗体域、内容控件、域代码、叠加层。

    现有写入器只能改 w:t，这些位置既读不全也写不了。与其静默跳过，不如逐格登记：
    几千份没见过的模板一来，映射表里的计数与清单就是“这份用了控件”的雷达，
    而不是等用户发现“怎么表里东西没提全”。
    """
    counts: Dict[str, int] = {}
    instrs: Dict[str, int] = {}
    aliases: List[str] = []
    overlays = 0
    spots: List[dict] = []

    def bump(name: str) -> None:
        counts[name] = counts.get(name, 0) + 1

    for part, root in parts.items():
        if root is None:
            continue
        for ti, tbl in iter_tables(root, part):
            cells, _n = build_grid(tbl, part, ti)
            for c in cells:
                ks = control_kinds(c.tc)
                fi = field_instr(c.tc)
                al = control_aliases(c.tc)
                if not ks and not fi:
                    continue
                for k in ks:
                    bump(k)
                for s in fi:
                    key = s.split(" ")[0].upper()
                    instrs[key] = instrs.get(key, 0) + 1
                for a in al:
                    if a not in aliases:
                        aliases.append(a)
                if len(spots) < FORM_SPOT_LIMIT:
                    spots.append({"kinds": ks, "instrs": fi, "alias": al,
                                  "loc": c.loc, "part": part,
                                  "text": (c.text or "")[:60]})
        for p in _body_paragraphs(root):
            ks = control_kinds(p)
            fi = field_instr(p)
            al = control_aliases(p)
            if not ks and not fi:
                continue
            for k in ks:
                bump(k)
            for s in fi:
                key = s.split(" ")[0].upper()
                instrs[key] = instrs.get(key, 0) + 1
            for a in al:
                if a not in aliases:
                    aliases.append(a)
            if len(spots) < FORM_SPOT_LIMIT:
                spots.append({"kinds": ks, "instrs": fi, "alias": al,
                              "loc": {"part": part, "para": True}, "part": part,
                              "text": (p_text(p) or "").strip()[:60]})
        overlays += sum(1 for _ in root.iter(W + "txbxContent"))
    if overlays:
        bump("overlay_textbox")
    return {"kinds": counts, "instrs": instrs, "overlays": overlays,
            "aliases": aliases[:FORM_SPOT_LIMIT], "spots": spots}


# ------------------------------------------------------------------ 逐行矩阵（量化评分表）
# 要写的列（专家/申请人打分）与只是印上去的列（分值上限）必须分开：
# 把「分值」当填写位写进去等于改了评分标准本身。
_SCORE_FILL_HEAD_RE = re.compile(r"得分|自评|复评|打分|实际得分|评分结果")
_SCORE_MAX_HEAD_RE = re.compile(r"^分值|最高分|满分|权重")
_SCORE_SECTION_RE = re.compile(r"^[一二三四五六七八九十]+、")
MATRIX_ITEM_LIMIT = 300


def score_regions(parts: Dict[str, etree._Element]) -> List[dict]:
    """把整表被跳过的量化评分表拆成「一行一问」的结构化区域登记。

    为什么不能当普通候选提：一张 122 行的评分表能生成 200+ 个候选，把 fields
    完全淹没，而且评分位是专家现场打的，程序不代填。但“不代填”不等于“看不见”——
    逐行进映射表的 regions，才能回答“那张表里到底问了些什么”。
    """
    regions: List[dict] = []
    for part, root in parts.items():
        for ti, tbl in iter_tables(root, part):
            cells, ncols = build_grid(tbl, part, ti)
            if not _is_score_table(cells):
                continue
            by_row: Dict[int, List[Cell]] = {}
            for c in cells:
                by_row.setdefault(c.row, []).append(c)
            rows = sorted(by_row)
            # 1) 表头行：短格里出现「分值/得分/自评」最多的一行
            hr, best = None, 0
            for r in rows:
                hits = sum(1 for c in by_row[r]
                           if 2 <= len(_compact(c.text or "")) <= 14
                           and (_SCORE_TABLE_RE.search(_compact(c.text or ""))
                                or _SCORE_FILL_HEAD_RE.search(_compact(c.text or ""))))
                if hits > best:
                    hr, best = r, hits
            if hr is None:
                continue
            # 2) 列分工：哪些列是待填的打分级，哪些只是印上去的上限
            cols: List[dict] = []
            fill_cols: List[int] = []
            for c in sorted(by_row[hr], key=lambda x: x.col):
                t = _compact(c.text or "")
                if not t or len(t) > 16:
                    continue
                if _SCORE_MAX_HEAD_RE.search(t):
                    role = "max"                 # 分值/满分/权重：不可写
                elif _SCORE_FILL_HEAD_RE.search(t):
                    role = "fill"
                    fill_cols.append(c.col)
                elif _SCORE_TABLE_RE.search(t):
                    role = "fill"
                    fill_cols.append(c.col)
                else:
                    role = "item"                # 评价项目/评价细则文本列
                cols.append({"col": c.col, "header": (c.text or "").strip()[:40], "role": role})
            if not fill_cols:
                continue
            # 3) 项目列：正文行里字数最多的那一列（分组带算标签不算列）
            weight: Dict[int, int] = {}
            for r in rows:
                if r <= hr:
                    continue
                for c in by_row[r]:
                    if c.col in fill_cols:
                        continue
                    weight[c.col] = weight.get(c.col, 0) + _cjk_len(c.text or "")
            item_col = max(weight, key=lambda k: weight[k]) if weight else 0
            # 4) 逐行登记
            items: List[dict] = []
            section = ""
            for r in rows:
                if r <= hr:
                    continue
                idx = {c.col: c for c in by_row[r]}
                lab = idx.get(item_col)
                text = (lab.text if lab is not None else "").strip()
                if text and _SCORE_SECTION_RE.search(_compact(text)):
                    section = text.replace("\n", "")[:40]
                    continue
                if not text:
                    # 整行只有分格：拿同列前一行的内容当项目（vMerge 延续行）
                    text = section
                if not text:
                    continue
                targets = []
                for fc in fill_cols:
                    cell = idx.get(fc)
                    if cell is None:
                        continue
                    info = slots.annotate(kind="cell_blank", label=text,
                                          text=(cell.text or ""),
                                          blank_target=not (cell.text or "").strip(),
                                          col_header=next((x["header"] for x in cols
                                                           if x["col"] == fc), ""),
                                          structure_hint="matrix_row")
                    targets.append({"col": fc, "mode": "set", "loc": cell.loc,
                                    "slot": info["slot"], "carrier": info["carrier"],
                                    "structure": info["structure"], "policy": info["policy"],
                                    "why": info["why"], "has_value": bool((cell.text or "").strip())})
                if not targets:
                    continue
                items.append({"row": r, "section": section,
                              "item": text.replace("\n", " ⏎ ")[:80],
                              "targets": targets})
                if len(items) >= MATRIX_ITEM_LIMIT:
                    break
            regions.append({
                "kind": "score_matrix", "part": part, "table": ti,
                "rows": len(rows), "cols": ncols, "header_row": hr,
                "item_col": item_col, "columns": cols, "fill_cols": fill_cols,
                "items": items, "truncated": len(items) >= MATRIX_ITEM_LIMIT,
                "note": "逐行矩阵：每行一个独立打分位，已登记为区域，程序不代填",
            })
    return regions


# ------------------------------------------------------------------ 各形态
def _inner_labels(text: str, fd=None) -> List[str]:
    """扫出格内/段内所有 '标签：' 的标签（用于一格多位填空）。

    冒号后必须是「空白位」（连续空格/下划线）、行尾、或一个极短的已有值，
    否则那是叙述句里的「例如：每月大约有适合使用该新药的病人数量…」，
    把值插进去会污染填表说明。
    """
    ms = list(_INNER_LABEL_RE.finditer(text or ""))
    out: List[str] = []
    for i, m in enumerate(ms):
        lab = _clean_label(m.group(1))
        core = _LABEL_CHARS_RE.sub("", lab)
        if len(core) < 2 or _HAS_SENT_PUNCT.search(lab):
            continue
        nxt = ms[i + 1].start() if i + 1 < len(ms) else len(text)
        seg = (text or "")[m.end():nxt]
        if seg.strip() and not re.search(r"[ \u3000_\uFF3F]{2,}", seg) \
                and len(seg.strip()) > 6:
            continue
        if lab not in out:
            out.append(lab)
    return out


def _pick_label(fd, txt: str, blank_right: bool) -> Optional[str]:
    """一格多行时的标签判定：先逐行精确，再拼回整格精确，最后才走宽泛包含。

    拼接那一歩专治表格里的拆行标签：'零 售\n价'、'医保\n类别'、'是否中\n标品种'。
    """
    lines = _label_lines(txt, blank_right)
    joined = _compact(txt)
    if 3 <= len(joined) <= 16:
        cands = lines + [joined]
    else:
        cands = lines
    for l in cands:
        if _match_strong(fd, l):
            return l
    for l in cands:
        if _match(fd, l):
            return l
    if _looks_like_label(txt):
        return _clean_label(txt)
    return None


def _emit_neighbor(cands, fd, c: Cell, right: Optional[Cell], lab: str,
                   claimed: List[str], part: str, ncols: int = 0) -> bool:
    """标签格右侧那一段的四分支：空格 / 说明长文 / 选项格 / 占位。"""
    key = _match(fd, lab)
    if not _looks_like_label(lab) and not key:
        return False
    if right is None:
        # 整行只有这一格（章节标题 / 备注行）时不能往标题里插字
        seg = _segments_with_ws(c.text) or _self_inline(c.text)
        if seg and ncols and c.span < ncols:
            cands.append(Candidate(
                kind="cell_inline", part=part, label=lab, field_key=key,
                confidence=_score(lab, fd, "cell_inline", {"vmerge": c.vmerge}),
                mode="insert_inline", loc=c.loc,
                inline={"pre": seg[0], "post": seg[2]}, text_len=len(c.text),
            ))
            if key:
                claimed.append(key)
            return True
        return False

    if not right.text:
        if key and key in claimed:
            return True
        cands.append(Candidate(
            kind="cell_blank", part=part, label=lab, field_key=key,
            confidence=_score(lab, fd, "cell_blank",
                              {"blank_target": True,
                               "vmerge": c.vmerge or right.vmerge}),
            mode="set", loc=right.loc, text_len=len(c.text),
        ))
        if key:
            claimed.append(key)
        return True

    if len(right.text) >= 40 and re.search(r"内容|包括|是指|说明|包括但不限于", right.text):
        cands.append(Candidate(
            kind="cell_append", part=part, label=lab, field_key=key,
            confidence=_score(lab, fd, "cell_append", {}),
            mode="append", loc=right.loc, text_len=len(right.text),
            note="目标是填表说明文本，只能追加不能覆盖",
        ))
        if key:
            claimed.append(key)
        return True

    if _has_options(right):
        return False  # 右侧是选项格，由 ① / ② 分支认领

    seg = _self_inline(right.text)
    if seg:
        cands.append(Candidate(
            kind="cell_inline", part=part, label=lab, field_key=key,
            confidence=_score(lab, fd, "cell_inline", {"vmerge": c.vmerge}),
            mode="insert_inline", loc=right.loc,
            inline={"pre": seg[0], "post": seg[2]}, text_len=len(c.text),
        ))
        if key:
            claimed.append(key)
        return True
    return False


def _self_inline(txt: str):
    """格内自带填空位：'一次   次/日'、'/日' 这类。"""
    seg = _segments_with_ws(txt)
    if seg and len(txt) <= 40:
        return seg
    t = txt.strip()
    if len(t) <= 8 and re.match(r"^[/(（]", t):
        return ("", "", t)
    return None


def _group_label(fd, cells, idx, c: Cell) -> Tuple[Optional[str], str]:
    """选项组的归属字段：往同行左侧找最近的标签格（不能取第一个命中的）。"""
    left = [x for x in cells
            if x.row == c.row and x.col < c.col
            and not any(ch in x.text for ch in BOX_CHARS)
            and x.text.strip()]
    left.sort(key=lambda x: x.col, reverse=True)
    for cand in left:
        for l in _label_lines(cand.text, blank_right=False) or [_clean_label(cand.text)]:
            k = _match(fd, l)
            if k:
                return k, l
        k = _match(fd, _clean_label(cand.text))
        if k:
            return k, _clean_label(cand.text)
    return None, ""


def _pre_marked(ftxt: str, mode: str, el=None) -> bool:
    """模板里已经打好的勾（☑/√），说明这一栏已有结论。

    只查字面字符会漏：符号字体写的勾（<w:sym Wingdings 2 'R'>）在文本流里根本不存
    在，漏了就把它当成空选项组，进而自动改勾——把专家已下的结论推翻。
    """
    if mode == "checkbox":
        return (any(ch in MARK_CHARS for ch in ftxt)
                or (el is not None and has_sym_mark(el)))
    return any(ch in MARK_CHARS for lab, s, n, inner in paren_options(ftxt) for ch in inner)


def _checkbox_candidate(fd, cells, idx, c: Cell, ftxt: str, part: str):
    if not raw_box(ftxt) or len(ftxt) > 140:
        return None
    labs = valid_options([lab for lab, _ in cell_options(ftxt)])
    if len(labs) < 2:
        return None
    head = checkbox_head(ftxt)
    hkey = _match(fd, head)
    gkey, glabel = _group_label(fd, cells, idx, c)
    key = hkey or gkey
    label = head if (hkey and head) else (glabel or head)
    marked = _pre_marked(ftxt, "checkbox", c.tc)
    return Candidate(
        kind="checkbox", part=part, label=label or ftxt.replace("\n", " ").strip()[:40],
        field_key=key,
        confidence=_score(label or "", fd, "checkbox",
                          {"vmerge": c.vmerge, "pre_marked": marked}) if key else 0.55,
        mode="checkbox", loc=c.loc, options=labs,
        note=("模板已预勾选，自动改勾会推翻原结论，交人工确认" if marked and key
              else "需确认该复选框组的 field_key 与选项互斥关系"),
    )


def _paren_candidate(fd, cells, idx, c: Cell, ftxt: str, part: str):
    """'是（   ）      否（   ）'：往括号里打勾。"""
    opts = paren_options(ftxt)
    if len(opts) < 2 or len(ftxt) > 140:
        return None
    labs = valid_options([o[0] for o in opts])
    if len(labs) < 2:
        return None
    key, glabel = _group_label(fd, cells, idx, c)
    if not key:
        key = _match(fd, _clean_label(ftxt))
        glabel = glabel or ftxt.replace("\n", " ").strip()[:40]
    marked = _pre_marked(ftxt, "paren_mark", c.tc)
    return Candidate(
        kind="paren_group", part=part, label=glabel or ftxt[:40], field_key=key,
        confidence=_score(glabel or "", fd, "paren_group",
                          {"vmerge": c.vmerge, "pre_marked": marked}) if key else 0.55,
        mode="paren_mark", loc=c.loc, options=labs,
        note="括号型选项，值写进括号内（√）",
    )


def _date_candidate(fd, text: str, loc: dict, part: str, kind: str, extra: float,
                    para: bool = False):
    """'填表日期    年   月日' / '申请日期：   年  月  日' 一整段日期骨架。"""
    m = _DATE_SKELETON_RE.search(text or "")
    if not m:
        return None
    lab = _clean_label(m.group(1))
    key = _match(fd, lab)
    if not key:
        return None
    d = Candidate(
        kind=kind, part=part, label=lab, field_key=key,
        # 年月日骨架本身就是极强的结构证据（普通文本里不会同时出现 年/月/日 空位）
        confidence=max(0.0, min(0.99, _score(lab, fd, kind, {}) + extra + 0.10)),
        mode="date_ymd", loc=loc, text_len=len(text),
        note="年月日骨架整体覆写，不要只填第一个空",
    )
    if para:
        d.para_hint = text[:120]
    return d


def _guess_checkbox_key(fd, cells, idx, c: Cell):
    """兼容老调用：返回 (field_key, 左侧标签)。"""
    return _group_label(fd, cells, idx, c)


def _body_paragraphs(root: etree._Element):
    """只取不在表格内、也不在叠加层（文本框/图形框）里的段落。

    w:txbxContent 里装的也是 w:p，不排掉就会把页脚页码、浮动说明当正文候选；
    mc:AlternateContent 更会把同一段文字存成两份，同一标签提两次。
    """
    for p in root.iter(W + "p"):
        parent = p.getparent()
        anc = parent
        in_cell = False
        while anc is not None:
            if anc.tag == W + "tc":
                in_cell = True
                break
            anc = anc.getparent()
        if in_cell or in_overlay(p):
            continue
        yield p


def label_hash(cands: List[Candidate]) -> str:
    labs = sorted({norm(c.label) for c in cands if c.label})
    return hashlib.sha1("|".join(labs).encode()).hexdigest()[:12]
