# -*- coding: utf-8 -*-
"""填充器：查表 -> 定位 -> 校验 -> 写入 -> 回执。

定位采用三级降级：
1. 按注册的 (part, table, row, col) 精确定位
2. 校验同行左侧标签是否仍是原标签（防模板漂移后错位写入）
3. 校验失败 -> 全文按标签搜索兜底 -> 仍失败则报错，绝不盲写
"""
from __future__ import annotations

import os
import re
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import date, datetime
from typing import Dict, List, Optional, Tuple

from lxml import etree

from . import convert
from . import slots
from .fielddict import FieldDict, adapt_data
from .grid import build_grid, find_cell, iter_tables
from .ooxml import W, norm, parts_to_bytes, raw_text, read_parts, write_with_overrides
from .register import build_fingerprint
from .writers import (append_cell_text, insert_inline, insert_para_inline, label_pattern,
                      set_cell_text, set_checkbox, set_paren_mark, write_after_label,
                      write_date_ymd)

BOOL_TRUE = {"是", "true", "1", "y", "yes", "有", "√"}
BOOL_FALSE = {"否", "false", "0", "n", "no", "无"}
# 写入器返回这些状态表示「没写成」，必须继续试下一个 loc 而不是当成功
FAIL_STATUS = {"not_found", "no_box", "no_paren", "option_not_found", "empty_option",
               "empty_target", "bad_date", "pattern_not_found"}


# ------------------------------------------------------------------ 值格式化
def format_value(fd: FieldDict, key: str, raw) -> Tuple[str, Optional[str]]:
    """返回 (格式化后的字符串, 告警)。"""
    if raw is None:
        return "", "空值"
    t = fd.type_of(key)
    warn = None

    if t == "bool":
        s = str(raw).strip().lower()
        v = "是" if s in BOOL_TRUE else ("否" if s in BOOL_FALSE else None)
        if v is None:
            return str(raw), f"布尔值无法识别: {raw!r}"
        return v, None

    if t == "date":
        if isinstance(raw, (datetime, date)):
            return raw.strftime("%Y-%m-%d"), None
        s = str(raw).strip()
        for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y年%m月%d日", "%Y.%m.%d", "%Y%m%d"):
            try:
                return datetime.strptime(s, fmt).strftime("%Y-%m-%d"), None
            except ValueError:
                continue
        if re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2}", s):
            return s, None
        return s, f"日期格式未识别: {s!r}"

    if t == "amount":
        if isinstance(raw, (int, float)):
            return f"{raw:.2f}", None
        return str(raw).strip(), None

    if t == "phone":
        s = re.sub(r"[^0-9+\-]", "", str(raw))
        if len(re.sub(r"\D", "", s)) < 7:
            return str(raw), f"电话号码可疑: {raw!r}"
        return s, None

    if t == "enum":
        s = str(raw).strip()
        opts = fd.spec(key).get("options", [])
        if opts and s not in opts:
            for o in opts:
                if s in o or o in s:
                    return o, None
            return s, f"枚举值不在选项内: {s!r}"
        return s, None

    # text
    s = str(raw).replace("\r\n", "\n").replace("\r", "\n")
    s = "\n".join(line.strip() for line in s.split("\n") if line.strip())
    max_len = fd.max_len(key)
    if max_len and len(s) > max_len:
        s = s[:max_len]
        warn = f"超长截断（上限 {max_len}）"
    return s, warn


# ------------------------------------------------------------------ 定位
def _table_of(parts, part: str, ti: int) -> Optional[etree._Element]:
    root = parts.get(part)
    if root is None:
        return None
    tables = list(root.iter(W + "tbl"))
    return tables[ti] if ti < len(tables) else None


def _grid_cells(parts, part: str, ti: int):
    tbl = _table_of(parts, part, ti)
    if tbl is None:
        return None, None
    return build_grid(tbl, part, ti)


def _label_ok(cells, loc: dict, label_norm: str) -> bool:
    """校验：目标格左侧（或目标格自己）是否仍是原标签。

    自身追加类（同格填空/年月日骨架/带组标签的复选框）的标签就在目标格内，
    只查左邻会误判定位失败，错写到右邻格去。
    """
    if not label_norm:
        return True
    row, col = loc.get("row"), loc.get("col")
    for c in cells:
        if c.row == row and c.col == col:
            if label_norm in norm(c.text):
                return True
        if c.row == row and c.col + c.span == col:
            if label_norm in norm(c.text):
                return True
    return False


def _find_self_cell(parts, label_norm: str):
    """全文找「自身含该标签」的格（自身追加类模式的兜底）。"""
    if not label_norm:
        return None
    for part, root in parts.items():
        for ti, tbl in iter_tables(root, part):
            cells, _ = build_grid(tbl, part, ti)
            for c in cells:
                if c.text and label_norm in norm(c.text):
                    return c
    return None


def _find_by_label(parts, label_norm: str):
    """全文按标签兜底，返回 (target_cell, label_cell)。"""
    if not label_norm:
        return None, None
    for part, root in parts.items():
        for ti, tbl in iter_tables(root, part):
            cells, _ = build_grid(tbl, part, ti)
            idx = {(c.row, c.col): c for c in cells}
            for c in cells:
                if label_norm in norm(c.text):
                    right = idx.get((c.row, c.col + c.span))
                    return right, c
    return None, None


def _find_para(parts, field: dict):
    """返回 (段落, 部件名) 或 (None, None)。

    段落里的标签可能是 '接收编号：'（带冒号），也可能是 '填表日期    年   月   日'
    （日期骨架，没有冒号），所以按「逐字容忍 + 冒号可选」的正则找：
    命中含冒号者优先，否则记住第一个宽松命中当兜底。
    注意不能拿整段文本做子串校验——前面字段写入后文本已变化。
    """
    label = field.get("label", "")
    pat = label_pattern(label)
    if not pat:
        return None, None
    rx = re.compile(pat)
    loose = None
    for part, root in parts.items():
        for p in root.iter(W + "p"):
            anc = p.getparent()
            in_cell = False
            while anc is not None:
                if anc.tag == W + "tc":
                    in_cell = True
                    break
                anc = anc.getparent()
            if in_cell:
                continue
            m = rx.search(raw_text(p))
            if not m:
                continue
            if "：" in m.group(0) or ":" in m.group(0):
                return p, part
            if loose is None:
                loose = (p, part)
    return loose if loose else (None, None)


def _display_name(fd: FieldDict, mapping: dict, key: str) -> str:
    """字段的人类可读名：先认标准字典，再认本映射表登记的字典外新字段（AI 精修补的）。"""
    return ((fd.spec(key) or {}).get("name")
            or ((mapping.get("extra_fields") or {}).get(key) or {}).get("name")
            or key)


def _option_target(spec: dict, value: str, value_raw) -> str:
    """复选框/括号选项的写入目标：先用数据原文精确命中模板选项，再用归一后的值。

    枚举归一（'乙类但有支付限定条件' -> '乙类'）会丢掉区分度，
    直接拿它去勾会选中第一个以 '乙类' 开头的选项，勾错比不勾更糟。
    """
    opts = [o for o in (spec.get("options") or []) if o]
    for cand in (str(value_raw or "").strip(), value):
        if not cand:
            continue
        c = norm(cand)
        for o in opts:
            if norm(o) == c:
                return o
    return value


def _resolve_template(template_path: str, mapping: dict,
                      cache_dir: Optional[str] = None) -> str:
    """.doc 先转 docx 再开；转换不可用时回退到注册期已经转好的那份。"""
    try:
        return convert.ensure_docx(template_path, cache_dir=cache_dir)
    except convert.ConvertError:
        recorded = (mapping.get("source") or {}).get("docx")
        if recorded and os.path.exists(recorded):
            return recorded
        raise


# ------------------------------------------------------------------ 主流程
def fill(template_path: str, mapping: dict, data: dict, out_path: str,
         fd: Optional[FieldDict] = None, strict: bool = True,
         cache_dir: Optional[str] = None) -> dict:
    fd = fd or FieldDict()
    t0 = time.perf_counter()
    docx = _resolve_template(template_path, mapping, cache_dir)
    parts = read_parts(docx)
    if not parts:
        raise ValueError(f"无法解析模板: {template_path}")

    receipt = {
        "template_id": mapping.get("template_id"),
        "template": os.path.abspath(template_path),
        "template_resolved": os.path.abspath(docx),
        "output": os.path.abspath(out_path),
        "ok": True,
        "strict": strict,
        "filled": [], "skipped": [], "errors": [],
        "warnings": [],
        "type_blocked": [],   # 落点类型上不许程序写（签字/审批/已预勾/表头）
    }

    # 1) 指纹校验
    current = build_fingerprint(parts)
    reg_fp = {k: mapping["fingerprint"][k] for k in ("tables", "cells")
              if k in mapping.get("fingerprint", {})}
    receipt["fingerprint_match"] = (current == reg_fp)
    if not receipt["fingerprint_match"]:
        msg = "结构指纹不一致（模板可能已升版），建议重新注册"
        receipt["warnings"].append(msg)
        if strict:
            receipt["ok"] = False
            receipt["errors"].append({"stage": "fingerprint", "message": msg,
                                      "registered": reg_fp, "current": current})
            return receipt

    # 2) 数据归一到 field_key（把本映射表自己的键也认下来，兼容 AI 精修新增字段）
    own = {f["key"] for f in mapping.get("fields", [])} | set(mapping.get("extra_fields") or {})
    adapted = adapt_data(fd, data, extra_keys=own)
    receipt["unmatched_input"] = adapted.pop("__unmatched__", {})

    modified: Dict[str, etree._Element] = {}

    # 3) 逐字段写入
    for field in mapping.get("fields", []):
        key = field["key"]
        if key not in adapted:
            receipt["skipped"].append({"key": key, "reason": "数据未提供"})
            continue
        value_raw = adapted[key]
        value, warn = format_value(fd, key, value_raw)
        if warn:
            receipt["warnings"].append(f"{key}: {warn}")
        if not value:
            receipt["skipped"].append({"key": key, "reason": "空值"})
            continue

        status = None
        written = None
        blocked: List[dict] = []
        for spec in field.get("locs", []):
            mode = spec["mode"]
            # 类型禁区双保险。注册阶段 never/locked/structural 本就不会落进 fields，
            # 但人工解禁、旧映射表、手改 JSON 都可能把它们带进来；写入端再拦一次。
            # policy_override 是唯一放行通道（人工明确采用过的位）。
            if slots.blocks_write(spec.get("policy")) and not spec.get("policy_override"):
                blocked.append({"mode": mode, "label": spec.get("label", ""),
                                "slot": spec.get("slot", ""),
                                "policy": spec.get("policy", "")})
                continue
            label = spec.get("label", "")
            label_norm = norm(label)
            loc = spec.get("loc") or {}
            self_mode = mode in ("insert_after_label", "date_ymd")

            # 段落里的填空（表格外）
            if "table" not in loc:
                p, part_name = _find_para(parts, spec)
                if p is None:
                    continue
                if self_mode:
                    status = (write_after_label(p, label, value) if mode == "insert_after_label"
                              else write_date_ymd(p, label, value))
                elif mode == "insert_inline":
                    status = insert_para_inline(p, label, value)   # 旧映射表兼容
                else:
                    status = "para_unsupported"
                if status in FAIL_STATUS or status == "para_unsupported":
                    continue
                written = {"mode": mode, "loc": {"part": part_name, "para": True},
                           "status": status, "label": label or key}
                modified[part_name] = parts[part_name]
                break

            # 表格内
            pair = _grid_cells(parts, loc.get("part"), loc.get("table", 0))
            cells = pair[0] or []
            cell = find_cell(parts, loc)
            label_cell = None
            if cell is None or not _label_ok(cells, loc, label_norm):
                if self_mode:
                    cell = _find_self_cell(parts, label_norm)
                else:
                    cell, label_cell = _find_by_label(parts, label_norm)
            if cell is None:
                receipt["errors"].append({"key": key, "loc": loc,
                                          "message": "定位失败且兜底失败"})
                continue

            tc = cell.tc
            style = spec.get("style")
            if mode == "set":
                status = set_cell_text(tc, value, label_cell.tc if label_cell else None, style)
            elif mode == "append":
                status = append_cell_text(tc, value, label_cell.tc if label_cell else None, style)
            elif mode == "insert_inline":
                inline = spec.get("inline") or {}
                status = insert_inline(tc, inline.get("pre") or "", inline.get("post") or "", value)
            elif mode == "checkbox":
                status = set_checkbox(tc, _option_target(spec, value, value_raw))
            elif mode == "paren_mark":
                status = set_paren_mark(tc, _option_target(spec, value, value_raw))
            elif mode == "insert_after_label":
                status = write_after_label(tc, label, value)
            elif mode == "date_ymd":
                status = write_date_ymd(tc, label, value)
            else:
                status = f"unknown_mode:{mode}"

            if status not in FAIL_STATUS and not status.startswith("unknown"):
                written = {"mode": mode, "loc": cell.loc, "status": status,
                           "label": label or key}
                modified[loc.get("part") or cell.loc.get("part")] = parts[
                    loc.get("part") or cell.loc.get("part")]
                break

        if blocked:
            names = "、".join(sorted({slots.slot_label(b["slot"]) for b in blocked}))
            receipt["type_blocked"].append({"key": key, "name": _display_name(fd, mapping, key),
                                            "slot": names, "locs": blocked})
            receipt["warnings"].append(f"{key}: {names} 属类型禁区，程序不代填")

        if written:
            # label 取的是落点那一格的原文标签。字段级没有 label 这个键（它挂在 locs 上），
            # 早先写的 field.get("label") 恒为空，回执里就只剩一个裸 snake_case 键；
            # 字典外的 AI 新字段本来就只在这张表里登记过中文名，不带上就更对不上号。
            receipt["filled"].append({"key": key, "name": _display_name(fd, mapping, key),
                                      "value_len": len(value), **written})
        else:
            reason = ("未写入(%s)" % status) if status is not None or not blocked else \
                "类型禁区（%s）" % "、".join(sorted({slots.POLICY_NAMES.get(b["policy"], b["policy"])
                                                    for b in blocked}))
            receipt["skipped"].append({"key": key, "name": _display_name(fd, mapping, key),
                                       "reason": reason})

    # 4) 必填校验
    #    区分两种情况：模板里有这个字段却没填上（阻断）；模板本身没这个位置（只告警）
    mapped_keys = {f["key"] for f in mapping.get("fields", [])}
    filled_keys = {f["key"] for f in receipt["filled"]}
    required_keys = {k for k in fd.fields if fd.is_required(k)}
    # 模板里有位置、但没写上（含"数据没给"）-> 阻断
    missing = sorted(k for k in mapped_keys if k in required_keys and k not in filled_keys)
    # 模板里压根没有这个必填位 -> 只告警
    not_in_template = sorted(required_keys - mapped_keys)
    receipt["missing_required"] = missing
    receipt["required_not_in_template"] = not_in_template
    if not_in_template:
        receipt["warnings"].append(f"必填字段在本模板中无对应填写位: {not_in_template}")
    if missing:
        msg = f"必填字段未写入: {missing}"
        receipt["errors"].append({"stage": "required", "message": msg})
        if strict:
            receipt["ok"] = False

    # 5) 写出（未修改的部件原样透传）
    overrides = {name: parts_to_bytes(root) for name, root in modified.items() if root is not None}
    if not overrides:
        overrides = {}  # 允许全空输出，便于核对
    write_with_overrides(docx, out_path, overrides)
    receipt["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    receipt["ok"] = receipt["ok"] and not receipt["errors"]
    return receipt


# ------------------------------------------------------------------ 批量
# 批量模式下每个进程只加载一次映射表和字段字典，避免逐份重复解析
_CTX: Dict[str, object] = {}


def _init_ctx(template_path: str, mapping_path: str, strict: bool, cache_dir=None) -> None:
    import json
    with open(mapping_path, encoding="utf-8") as f:
        _CTX["mapping"] = json.load(f)
    _CTX["fd"] = FieldDict()
    _CTX["template"] = template_path
    _CTX["strict"] = strict
    _CTX["cache_dir"] = cache_dir


def _fill_worker(args):
    out_path, data = args
    try:
        return fill(_CTX["template"], _CTX["mapping"], data, out_path,
                    _CTX["fd"], _CTX["strict"], _CTX.get("cache_dir"))
    except Exception as e:
        return {"ok": False, "output": out_path,
                "errors": [{"stage": "exception", "message": f"{type(e).__name__}: {e}"}]}


def fill_batch(template_path: str, mapping_path: str, records: List[dict],
               out_dir: str, workers: int = 8, strict: bool = True,
               name_fmt: str = "{index:04d}_{tid}.docx",
               cache_dir: Optional[str] = None) -> dict:
    os.makedirs(out_dir, exist_ok=True)
    import json
    with open(mapping_path, encoding="utf-8") as f:
        mapping = json.load(f)
    tid = mapping["template_id"]
    jobs = []
    for i, rec in enumerate(records):
        out = os.path.join(out_dir, name_fmt.format(index=i, tid=tid))
        jobs.append((out, rec))

    # 旧版 .doc 先在主进程转一次：多进程同时唤 Word 不安全，也避免重复转换
    if convert.needs_conversion(template_path):
        template_path = _resolve_template(template_path, mapping, cache_dir)

    t0 = time.perf_counter()
    receipts = []
    with ProcessPoolExecutor(max_workers=workers, initializer=_init_ctx,
                             initargs=(template_path, mapping_path, strict, cache_dir)) as ex:
        futures = {ex.submit(_fill_worker, j): i for i, j in enumerate(jobs)}
        for fu in as_completed(futures):
            r = fu.result()
            r["index"] = futures[fu]
            receipts.append(r)
    receipts.sort(key=lambda x: x.get("index", 0))
    ok = sum(1 for r in receipts if r.get("ok"))
    total_ms = sum(r.get("elapsed_ms", 0) for r in receipts)
    rec_path = os.path.join(out_dir, "fill_receipts.json")
    with open(rec_path, "w", encoding="utf-8") as f:
        json.dump(receipts, f, ensure_ascii=False, indent=2)
    wall = time.perf_counter() - t0
    return {"total": len(receipts), "ok": ok, "failed": len(receipts) - ok,
            "elapsed_s": round(wall, 2),
            "docs_per_sec": round(len(receipts) / max(wall, 1e-9), 1),
            # 注意：这是「进程内耗时之和」，并行时会因 CPU 争抢而偏大，看吞吐请用 docs_per_sec
            "avg_worker_ms": round(total_ms / max(1, len(receipts)), 1),
            "workers": workers,
            "failures": [{"index": r.get("index"),
                          "messages": [e.get("message") for e in r.get("errors", [])]}
                         for r in receipts if not r.get("ok")][:10],
            "receipts": rec_path}
