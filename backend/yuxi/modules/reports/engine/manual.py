# -*- coding: utf-8 -*-
"""人工自定义映射：把「人在原文里指出来的那一块」变成过得了闸门的落点。

为什么要有这一层：引擎只提它写得判据的位置，AI 精修又只在配了模型时才生效，
而几千份模板里总有“人一眼就看出、机器提不到”的空位。人既然能在文档里指出来，
这个指认就必须能变成映射表里一条正常的 loc——带类型、可回滚、留痕。

三条硬规矩（与 §4 的注册闸门同源，不是新发明）：
1. **前端坐标一律不采信**：每条 op 都拿真实 XML 网格复核。伪造成果写进文档就是坏档，
   而且填不上还会静默过去，比报错糟得多。
2. **落点形态决定允许的写入模式**：段落 loc 只认 fill 端真支持的三种模式，
   否则提交时看着成功、填充时 `para_unsupported` 静默不写。
3. **类型仍由分类器判**：人只负责「这儿该填什么、绑哪个字段、要不要解禁」这个决定，
   不负责编类型。人工新增的位一样要过 `anchors.tag_candidate`，
   否则映射表里就混进一批“有落点没类型”的 loc，类型底账从此对不上数。
"""
from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

from lxml import etree

from . import slots
from .anchors import (Candidate, cell_options, paren_options, tag_candidate,
                      valid_options, _body_paragraphs)
from .grid import build_grid, find_cell
from .ooxml import W, flow_text, norm, p_text, raw_text
from .writers import label_pattern

# 写入器支持的模式（README §3）。这份表必须与 writers.py 的实际分支一一对应：
# 列了写入器做不到的模式，就等于在页面上造“注册时加成功、填充时静默不写”的假成功。
# 表内：set/append 无条件可写；insert_inline 要有锚点；checkbox/paren_mark 要有选项；
#      insert_after_label/date_ymd 是“同格追加”类，标签必须在这一格里。
MODES_CELL = ("set", "append", "insert_inline", "checkbox", "paren_mark",
              "insert_after_label", "date_ymd")
# 段落：fill 端只认这三种（其余一律 para_unsupported）
MODES_PARA = ("insert_after_label", "date_ymd", "insert_inline")
MODES_ALL = tuple(dict.fromkeys(MODES_CELL + MODES_PARA))
# 表格里只有同格追加类模式需要“标签在本格或左邻格”；纯写入位的标签只是定位凭据
MODES_SELF = ("insert_after_label", "date_ymd")

# 模式的中文名：跟着 /api/manual/schema 一起出。前端自带一份就必定与后端不同步，
# 到时会拿旧叫法去解释新模式（口径同 app.py 的 /api/slot-types）。
MODE_NAMES = {
    "set": "整格填写",
    "append": "同格追加",
    "insert_inline": "段内补全（前后锚点）",
    "checkbox": "勾选方框",
    "paren_mark": "括号填空",
    "insert_after_label": "标签后填写",
    "date_ymd": "日期分槽（年月日）",
}

# 落点形态 + 模式 -> anchors 的 kind（复用既有 kind，类型分类器才认得载体）
KIND_BY_SHAPE_MODE: Dict[Tuple[str, str], str] = {
    ("cell", "set"): "cell_blank",
    ("cell", "append"): "cell_append",
    ("cell", "insert_inline"): "cell_inline",
    ("cell", "checkbox"): "checkbox",
    ("cell", "paren_mark"): "paren_group",
    ("cell", "date_ymd"): "cell_date",
    ("cell", "insert_after_label"): "cell_label",
    ("para", "insert_after_label"): "para_label",
    ("para", "insert_inline"): "para_inline",
    ("para", "date_ymd"): "para_date",
}

# 「年…月…日」空位骨架：与 writers.write_date_ymd 里那段拼法一致。
# 改了写入器必须改这里，否则会出现页面上能加、填充时 pattern_not_found 的假成功。
DATE_SKELETON = (r"[ \u3000_]*(?:[0-9０-９]+)?[ \u3000_]*年"
                 r"[ \u3000_0-9０-９]*月[ \u3000_0-9０-９]*日")

# 新字段键沿用 AI 精修的口径：英文 snake_case + 必须有中文名。
# 字典外的键只能在本模板生效（落 extra_fields），不污染全局同义词表。
_KEY_RE = re.compile(r"[a-z][a-z0-9_]{1,39}$")
# 给页面做前置校验用的同一份判据：两边各写一个正则，迟早会不一致
NEW_KEY_PATTERN = _KEY_RE.pattern


# 新建字段可用的类型：口径就是 schema/field_dict.json 里在用的那几个。
# 造一个新词，填表抽屉里就有一段控件渲染不出来（inputFor 只认这几个）。
FIELD_TYPES = {
    "text": "单行文本",
    "bool": "是/否",
    "amount": "金额",
    "date": "日期",
    "enum": "枚举（带选项）",
    "phone": "电话",
}


class ManualError(ValueError):
    """一条人工 op 被拒绝。`reason` 给人看，`code` 给页面分支用。"""

    def __init__(self, reason: str, code: str = "invalid"):
        super().__init__(reason)
        self.reason = reason
        self.code = code


# ------------------------------------------------------------------ 定位复核
def _paras(parts) -> List[Tuple[str, etree._Element]]:
    out = []
    for part, root in parts.items():
        if root is None:
            continue
        out.extend((part, p) for p in _body_paragraphs(root))
    return out


def resolve_loc(parts, loc: dict) -> Tuple[str, object]:
    """把 loc 换成真实元素：("cell", Cell) 或 ("para", (段落, 部件名))。

    找不到就抛 ManualError——页面上据此告诉用户“这个位置在文档里不存在”，
    而不是把一条填不出来的 loc 落进映射表。
    """
    if not isinstance(loc, dict):
        raise ManualError("落点坐标格式不对", "loc_shape")
    if "row" in loc and "table" in loc:
        cell = find_cell(parts, loc)
        if cell is None:
            raise ManualError(
                "第 %s 表第 %s 行第 %s 列在文档里不存在（表可能已升版，请重新上传）"
                % (loc.get("table"), loc.get("row"), loc.get("col")), "loc_missing")
        return "cell", cell
    if "col" in loc:
        raise ManualError("表格落点必须同时给 row 与 col", "loc_shape")
    ptext = (loc.get("para_text") or "").strip()
    if not ptext:
        raise ManualError("段落落点必须带 para_text（从预览里选中的段落原文取）", "loc_shape")
    paras = _paras(parts)
    for part, p in paras:
        if p_text_head(p) == ptext:
            return "para", (p, part)
    # 退回包含匹配：用户可能只选中了标签那半句（前端拿完整 data-ptext 时不会走到这里）
    for part, p in paras:
        if ptext in (p_text_head(p) or ""):
            return "para", (p, part)
    raise ManualError("该段落原文在正文里找不到了（文档已变化，请重新上传）", "loc_missing")


def p_text_head(p: etree._Element) -> str:
    """与 anchors 完全同口径的段落原文键：`p_text(p)[:120]`，不 strip。"""
    return (p_text(p) or "")[:120]


def cell_text(parts, loc: dict) -> str:
    shape, target = resolve_loc(parts, loc)
    if shape == "cell":
        return target.text or ""
    return p_text_head(target[0])


# ------------------------------------------------------------------ 模式复核
def _check_inline(tc, inline: dict) -> dict:
    """表内 insert_inline 的锚点必须落到 writers.insert_inline 的某条成功分支上。

    写入器只有两条出路：「pre + 空白 + post」命中就替换那段空白，命中不了但 pre
    存在就插在 pre 之后；只给 post 就插在 post 之前。**只给 pre 一律 not_found**。
    判反方向就是“页面上加成功了、填充时静默不写”。
    """
    pre = (inline or {}).get("pre") or ""
    post = (inline or {}).get("post") or ""
    if not post:
        raise ManualError("段内补全必须给出后锚点（只有前锚点写入器不支持）；"
                          "想写在标签后面就用「同格追加」", "inline")
    text = flow_text(tc)
    if post not in text:
        raise ManualError("后锚点“%s”在这格里找不到" % post, "inline")
    if pre and pre not in text:
        raise ManualError("前锚点“%s”在这格里找不到" % pre, "inline")
    return {"pre": pre, "post": post}


def _check_options(tc, wanted: List[str]) -> List[str]:
    """复选框/括号选项一律从真实格文本重取：前端传来的选项名只当“用户想要的”，
    模板里不存在的那个直接拒——勾错比不勾更糟。"""
    text = flow_text(tc)
    got = valid_options([lab for lab, _ in cell_options(text)])
    if not got:
        got = valid_options([lab for lab, _s, _n, _i in paren_options(text)])
    if not got:
        raise ManualError("这一格里没有可勾的选项框/空括号，不能用勾选模式", "options")
    for w in wanted or []:
        if not any(norm_eq(str(w), o) for o in got):
            raise ManualError("模板里没有选项“%s”，现有选项：%s"
                              % (w, "、".join(got[:12])), "options")
    return got


def norm_eq(a: str, b: str) -> bool:
    return norm(a) == norm(b) or norm(a) in norm(b) or norm(b) in norm(a)


def _check_self_label(el, label: str, mode: str, text: str) -> str:
    """同格追加 / 日期分槽：标签必须就在这一处里，日期还得真有骨架。

    写入端 write_after_label / write_date_ymd 都是拿 flow_text 正则搜标签的，搜不到就
    pattern_not_found。而表内还会退到 _find_self_cell 全文找标签——那等于“页面亮的是
    这格、值写到别格去”，预览与写入不一致比直接报错坏得多。
    """
    lab = (label or "").strip()
    pat = label_pattern(lab)
    if not pat:
        raise ManualError("「%s」必须给出该位置里实际存在的标签文字" % mode, "label")
    if not re.search(pat, text):
        raise ManualError("标签“%s”在这一处里找不到，值写不进去" % lab, "label")
    if mode == "date_ymd" and not re.search(pat + DATE_SKELETON, text):
        raise ManualError("这一处没有“年…月…日”的空位骨架，不能用日期分槽模式", "mode")
    return lab


def _check_cell_anchor(parts, loc: dict, label: str) -> None:
    """表内 set/append/勾选类：标签要出现就得在这一格或它左邻那格里。

    填充端的校验是 _label_ok（本格 + 左邻），过不了就换成 _find_by_label 全文兜底，
    写的格子与 loc 里那格不是同一处。人在预览里指的是这格，就必须写这格。
    """
    if not label:
        return
    part = loc.get("part")
    root = parts.get(part)
    if root is None:
        return
    tables = list(root.iter(W + "tbl"))
    ti = loc.get("table", 0)
    if ti >= len(tables):
        return
    ln = norm(label)
    for c in build_grid(tables[ti], part, ti)[0]:
        if c.row != loc.get("row"):
            continue
        if (c.col == loc.get("col") or c.col + c.span == loc.get("col")) \
                and ln in norm(c.text):
            return
    raise ManualError("标签“%s”既不在这一格里、也不在它左邻的格子里；"
                      "填充时会按标签写到别处，预览与实际写入的位置就不一致了"
                      % label, "label")


def _check_para_label(p, label: str, mode: str) -> str:
    """段落落点：先保证 fill 端 _find_para 找得到（raw_text + 逐字容忍标签），
    再保证具体写入函数找得到。段落用其它模式 fill 直接回 para_unsupported。"""
    lab = (label or "").strip()
    pat = label_pattern(lab)
    if not pat:
        raise ManualError("段落映射必须给出标签（值要写在标签后面）", "label")
    raw = raw_text(p)
    if not re.search(pat, raw):
        raise ManualError("标签“%s”在该段落里找不到，填充时会定位失败" % lab, "label")
    if mode == "insert_inline":
        # 段内补全是拿标签原文逐字搜「标签：+ 至少两个空格」的，容忍正则帮不上忙
        if not re.search(re.escape(lab) + r"[：:]+[ \u3000]{2,}", raw):
            raise ManualError("标签“%s”后面没有连续空白，段内补全写不进去；"
                              "可改用「同格追加」" % lab, "mode")
        return lab
    return _check_self_label(p, lab, mode, flow_text(p))


# ------------------------------------------------------------------ 字段绑定
def resolve_field(fd, op: dict, label: str) -> Tuple[str, Optional[dict]]:
    """返回 (field_key, extra_field_spec)。字典外新键必须给中文名，且只在本模板生效。"""
    key = (op.get("field_key") or "").strip()
    if not key:
        raise ManualError("必须绑定一个字段（可用字典里的标准键，或新建本模板专用键）", "field")
    spec = fd.spec(key)
    if spec:
        return key, None
    if not _KEY_RE.match(key):
        raise ManualError("新字段键要用小写字母开头的 snake_case（2–40 位），"
                          "如 %s" % "course_length", "field")
    name = (op.get("field_name") or "").strip()
    if not name:
        raise ManualError("新建字段必须给中文名（field_name），否则模板库里只显示裸键名", "field")
    typ = (op.get("type") or "text").strip()
    if typ not in FIELD_TYPES:
        raise ManualError("字段类型“%s”不存在，可用：%s" % (typ, "、".join(FIELD_TYPES)), "field")
    if label and not op.get("synonyms"):
        syn = [name, label]
    else:
        syn = [name] + list(op.get("synonyms") or [])
    return key, {"name": name, "type": typ,
                 "synonyms": [s for s in dict.fromkeys(syn) if s],
                 "manual_new": True}


# ------------------------------------------------------------------ 单条 op
def to_candidate(parts, fd, op: dict, strict: bool = True,
                 kind: Optional[str] = None) -> Tuple[Candidate, dict]:
    """校验一条人工 op 并转成候选（已打四轴类型）。不合法就抛 ManualError。

    `strict=False` 只用于「没动落点、也没改写入方式和标签」的修改：引擎自己配的
    loc/label/options 是按判据生成的，拿人工那套更严的规则去复核会把常见候选
    一律拒掉（比如标签在左邻格、模式是 set 的空白格），人反而改不了。
    """
    mode = (op.get("mode") or "").strip()
    if mode not in MODES_ALL:
        raise ManualError("写入方式“%s”不存在，只能用：%s" % (mode, "、".join(MODES_ALL)), "mode")
    shape, target = resolve_loc(parts, op.get("loc") or {})
    label = (op.get("label") or "").strip()
    inline = op.get("inline") or None
    options = list(op.get("options") or [])

    if shape == "cell":
        if mode not in MODES_CELL:
            raise ManualError("表格内的格子不能用「%s」写入（那是段落用的模式）" % mode, "mode")
        tc = target.tc
        if mode == "insert_inline" and strict:
            inline = _check_inline(tc, inline or {})
        elif mode in ("checkbox", "paren_mark") and strict:
            options = _check_options(tc, options)
        elif mode in MODES_SELF:
            if strict:
                _check_self_label(tc, label, mode, flow_text(tc))
        elif strict:
            _check_cell_anchor(parts, target.loc, label)
        if not label:
            label = (target.text or "").strip()[:40]
        loc = target.loc
        text = target.text or ""
    else:
        if mode not in MODES_PARA:
            raise ManualError("表格外段落只能用「%s」这几种写入方式" % "、".join(MODES_PARA), "mode")
        p, part = target
        label = _check_para_label(p, label or "", mode)
        if mode == "insert_inline" and strict:
            # 段落里的段内补全靠标签与空白定位，不吃 pre/post 锚点
            inline = None
        loc = {"para_text": p_text_head(p), "part": part}
        if "part" in (op.get("loc") or {}):
            loc["part"] = op["loc"]["part"]
        text = p_text_head(p)

    key, extra = resolve_field(fd, op, label)
    kind = kind or KIND_BY_SHAPE_MODE[(shape, mode)]
    cand = Candidate(kind=kind, part=loc.get("part") or "word/document.xml",
                     label=label, field_key=key, confidence=1.0, mode=mode, loc=loc,
                     options=options, inline=inline, para_hint=text[:120],
                     text_len=len(text),
                     note="人工在预览里指定的落点（优先级高于引擎与模型）")
    cand = tag_candidate(cand, parts)
    blocked = cand.policy in slots.NON_FILLABLE_POLICIES
    if blocked and not op.get("unblock"):
        raise ManualError(
            "这一处被类型判成「%s」（%s），默认不能程序写。确认要写请勾选解禁并说明理由。"
            % (slots.slot_label(cand.slot), slots.POLICY_NAMES.get(cand.policy, cand.policy)),
            "blocked")
    if blocked and not (op.get("reason") or "").strip():
        raise ManualError("解禁类型禁区必须写一句理由（会留进映射表备查）", "unblock_reason")

    record = {
        "op": "add",
        "field_key": key, "field_name": (extra or {}).get("name")
        or fd.spec(key).get("name") or key,
        "mode": mode, "loc": loc, "label": label,
        "options": options, "inline": inline,
        "carrier": cand.carrier, "slot": cand.slot, "slot_name": slots.slot_label(cand.slot),
        "structure": cand.structure, "policy": cand.policy,
        "policy_name": slots.POLICY_NAMES.get(cand.policy, cand.policy),
        "why": cand.why, "blocked": blocked,
        "unblock": bool(op.get("unblock")), "reason": (op.get("reason") or "").strip(),
        "shape": shape, "kind": kind,
        "extra_field": extra,
        "sample": re.sub(r"\s+", " ", text)[:60],
        "source": "manual",
    }
    if op.get("id"):
        record["id"] = op["id"]
    return cand, record


def amend_candidate(parts, fd, cands: List[Candidate], op: dict) -> dict:
    """改一条引擎候选：重新校验落点与模式，就地改掉候选对象。

    引擎的 loc 也可能本来就错（合并格还原后偏了一列），人不许改就只能看着它填错。
    只换字段绑定时走宽松复核（strict=False）；一旦人动了落点/模式/标签，
    就得按新意见重新过写入器可达性——那已经是人工的位，不再能拿引擎当背书。
    """
    try:
        idx = int(op.get("idx"))
    except (TypeError, ValueError):
        raise ManualError("修改既有候选必须给出编号 idx", "idx") from None
    if not (0 <= idx < len(cands)):
        raise ManualError("编号 %s 的候选不存在（引擎结果已变化，请重新上传）" % idx, "idx")
    c = cands[idx]
    moved = bool(op.get("loc"))
    mode_changed = bool(op.get("mode")) and op["mode"] != c.mode
    label_changed = bool(op.get("label")) and norm(op["label"]) != norm(c.label)
    sub = {
        "mode": op.get("mode") or c.mode,
        "loc": op.get("loc") or c.loc,
        "label": c.label if op.get("label") is None else op["label"],
        "field_key": op.get("field_key") or c.field_key,
        "field_name": op.get("field_name"),
        "options": c.options if op.get("options") is None else op["options"],
        "inline": c.inline if op.get("inline") is None else op["inline"],
        "unblock": op.get("unblock"),
        "reason": op.get("reason"),
        "id": op.get("id"),
    }
    strict = moved or mode_changed or label_changed
    cand, record = to_candidate(parts, fd, sub, strict=strict,
                                kind=None if strict else c.kind)
    cands[idx] = cand
    record.update({"op": "amend", "idx": idx, "was": {
        "mode": c.mode, "loc": c.loc, "label": c.label, "field_key": c.field_key,
        "slot": c.slot, "policy": c.policy}})
    return record


def _claim(loc: dict, label: str = "") -> Tuple:
    """「这一处被谁占了」。口径与 harness._claim_key 一致（两处必须同进同退）：
    一个格子只能归一个字段；同一段落可以并排好几个填写位，所以段落要把标签算进键。"""
    if not loc:
        return ("empty",)
    if "table" in loc:
        return (loc.get("part"), loc.get("table"), loc.get("row"), loc.get("col"))
    return (loc.get("part"), "para", (loc.get("para_text") or "")[:60], norm(label))


# ------------------------------------------------------------------ 批量入口
def prepare(parts, fd, ops: List[dict], cands: List[Candidate],
            base_offset: int = 0,
            human_decisions: Optional[Dict[str, dict]] = None) -> dict:
    """把台账里的 ops 落到候选层：amend 就地改，add 追加，drop 记成人工不采用。

    `base_offset` 是人工候选在最终候选表里的起点：精修路径里模型新增会先插进来，
    算错起点就等于把人工决策套到另一条候选头上。越界的 op 一律拒绝并带原因回来。

    `human_decisions` 是页面上当前的勾选状态，只用来判断“哪些位置其实已经空出来了”：
    人先把引擎那条取消、再在同一格绑新字段是正常的，不算抢位。

    返回 `{"manual_cands", "base", "decisions", "records", "rejected"}`。被拒的条目必须原样
    带回页面：人工意见默默没生效，是最不能发生的一类事故。
    """
    manual_cands: List[Candidate] = []
    records: List[dict] = []
    add_records: List[dict] = []
    rejected: List[dict] = []
    decisions: Dict[str, dict] = {}
    base = len(cands) + base_offset
    freed = set()
    for op in ops or []:
        if (op.get("op") or "add").strip() == "drop":
            try:
                freed.add(int(op.get("idx")))
            except (TypeError, ValueError):
                pass
    occupied: Dict[Tuple, Tuple[int, str]] = {}
    for i, c in enumerate(cands):
        d = (human_decisions or {}).get(str(i)) or {}
        if i in freed or d.get("accept") is False:
            continue                       # 人已取消的位不占地
        key = c.field_key or d.get("field_key")
        if not key:
            continue                       # 没绑字段的候选不会被写入，也不算占位
        occupied.setdefault(_claim(c.loc, c.label), (i, key))
    for op in ops or []:
        kind = (op.get("op") or "add").strip()
        try:
            if kind == "drop":
                try:
                    idx = int(op.get("idx"))
                except (TypeError, ValueError):
                    raise ManualError("删除候选必须给出编号 idx", "idx") from None
                if not (0 <= idx < len(cands)):
                    raise ManualError("编号 %s 的候选不存在（引擎结果已变化，请重新上传）"
                                      % idx, "idx")
                decisions[str(idx)] = {"accept": False, "by": "human"}
                occupied.pop(_claim(cands[idx].loc, cands[idx].label), None)
                records.append({"op": "drop", "idx": idx, "id": op.get("id"),
                                "label": cands[idx].label,
                                "field_key": cands[idx].field_key,
                                "note": (op.get("reason") or "").strip()})
                continue
            if kind == "amend":
                rec = amend_candidate(parts, fd, cands, op)
                # 改绑新字段后，“这一处被谁占”跟着变，否则后面的 add 会被旧结论误拦
                occupied.pop(_claim(rec["was"]["loc"], rec["was"]["label"]), None)
                occupied[_claim(rec["loc"], rec["label"])] = (rec["idx"], rec["field_key"])
                # 改过就要表态：落库时页面可能还带着改之前那份旧字段决策（或者是模型那条），
                # 不拿人工结论盖上去，人换的字段会被静默换回去。
                decisions[str(rec["idx"])] = {"accept": True, "field_key": rec["field_key"],
                                              "by": "human"}
                records.append(rec)
                continue
            if kind != "add":
                raise ManualError("不认识的人工操作类型：%s" % kind, "op")
            cand, rec = to_candidate(parts, fd, op)
            sig = _claim(cand.loc, cand.label)
            who = occupied.get(sig)
            if who is not None:
                if who[1] == cand.field_key:
                    raise ManualError(
                        "这一处已经由编号 %d 绑了同一个字段，再加一条只会让它被写两遍。"
                        "要改它就点那一条的修改。" % who[0], "occupied")
                raise ManualError(
                    "这一处已由编号 %d（字段 %s）写入。一个位置只能归一个字段："
                    "要换字段请改那一条，确认要让位就先删除它再新增。"
                    % (who[0], who[1]), "occupied")
            occupied[sig] = (base + len(add_records), cand.field_key)
            manual_cands.append(cand)
            add_records.append(rec)
            records.append(rec)
        except ManualError as e:
            rejected.append({"id": op.get("id"), "op": kind, "idx": op.get("idx"),
                             "label": op.get("label") or "",
                             "field_key": op.get("field_key") or "",
                             "code": e.code, "reason": e.reason})
    for i, rec in enumerate(add_records):
        # by=human 是禁区解禁的唯一通道（与 compose_mapping 的人工表态口径一致）
        decisions[str(base + i)] = {"accept": True, "field_key": rec["field_key"],
                                    "by": "human"}
    return {"manual_cands": manual_cands, "base": base, "decisions": decisions,
            "records": records, "rejected": rejected}


def mark_manual(mapping: dict, records: List[dict]) -> int:
    """给落库 loc 打上 source=manual 并记理解禁理由；新建字段登记进 extra_fields。

    人工位要是看不出来是人工加的，下次模板升版时就没人知道该优先复核哪几条。
    """
    adds = {(r["field_key"], _loc_key(r["loc"]), r.get("mode")): r for r in records
            if r.get("op") == "add"}
    amends = {(r["field_key"], _loc_key(r["loc"]), r.get("mode")) for r in records
              if r.get("op") == "amend"}
    n = 0
    for f in mapping.get("fields", []):
        for l in f.get("locs", []):
            sig = (f["key"], _loc_key(l.get("loc") or {}), l.get("mode"))
            rec = adds.get(sig)
            if rec is not None:
                l["source"] = "manual"
                if rec.get("unblock") and rec.get("reason"):
                    l["policy_override"] = "人工解禁：%s" % rec["reason"]
                n += 1
            elif sig in amends:
                l["source"] = "manual_amended"
                n += 1
        if any(k[0] == f["key"] for k in adds):
            f["manual_added"] = True
    extra = mapping.setdefault("extra_fields", {})
    for r in records:
        spec = r.get("extra_field")
        if spec and r["field_key"] not in extra:
            extra[r["field_key"]] = spec
    return n


def _loc_key(loc: dict) -> str:
    return "%s|%s|%s|%s|%s" % (loc.get("part"), loc.get("table"), loc.get("row"),
                               loc.get("col"), (loc.get("para_text") or "")[:40])


def table_cells(parts, part: str, table: int) -> List[dict]:
    """给页面回显某张表的逻辑网格（前端校验用户选的那一格确实存在）。"""
    root = parts.get(part)
    if root is None:
        return []
    tables = list(root.iter(W + "tbl"))
    if table >= len(tables):
        return []
    out = []
    for c in build_grid(tables[table], part, table)[0]:
        out.append({"row": c.row, "col": c.col, "span": c.span, "vmerge": c.vmerge,
                    "text": re.sub(r"\s+", " ", c.text or "")[:60], "loc": c.loc})
    return out
