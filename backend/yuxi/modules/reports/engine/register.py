# -*- coding: utf-8 -*-
"""注册器：把一份模板解析成「模板映射表 + 结构指纹」。

产物 = mapping.json，是运行时可审计、可 diff、可回滚的配置资产。
"""
from __future__ import annotations

import json
import os
import re
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from typing import Dict, List, Optional

from . import convert
from . import slots
from .anchors import Candidate, extract, label_hash, score_regions, survey_forms
from .grid import build_grid
from .ooxml import W, norm, read_parts, sha256_file

DEFAULT_THRESHOLD = 0.80
DOC_EXTS = (".docx", ".doc")
# 旧版 .doc 的转换缓存目录（路径单一来源在 convert 里，避免两处各自拼接）
DEFAULT_DOC_CACHE = convert.DEFAULT_CACHE_DIR


def _slug(name: str) -> str:
    stem = os.path.splitext(os.path.basename(name))[0]
    s = re.sub(r"[^\w\u4e00-\u9fa5]+", "_", stem).strip("_")
    return s[:40] or "tpl"


def _b(d: dict, *keys) -> dict:
    return {k: d.get(k) for k in keys}


def sorted_block(d: dict) -> dict:
    """禁区条目只留看得懂的部分：置信度对它们没有意义。"""
    return _b(d, "idx", "label", "slot", "carrier", "structure", "policy", "why",
              "mode", "loc", "confidence", "options", "field_key")


def build_fingerprint(parts) -> dict:
    """结构指纹：模板升版时指纹变化 -> 自动标记待重新注册，避免静默错位。"""
    tables = []
    total_cells = 0
    for part, root in parts.items():
        for ti, tbl in enumerate(root.iter(W + "tbl")):
            cells, ncols = build_grid(tbl, part, ti)
            rows = (max((c.row for c in cells), default=-1) + 1)
            tables.append([part.split("/")[-1], rows, ncols, len(cells)])
            total_cells += len(cells)
    return {"tables": tables, "cells": total_cells}


def register_file(path: str, fd, threshold: float = DEFAULT_THRESHOLD,
                  template_id: Optional[str] = None,
                  cache_dir: Optional[str] = None) -> dict:
    """注册一份模板。.doc 会先转成 docx（缓存复用），但溯源信息仍记录原始文件。"""
    t0 = time.perf_counter()
    docx = convert.ensure_docx(path, cache_dir=cache_dir)
    parts = read_parts(docx)
    if not parts:
        raise ValueError(f"不是可解析的 docx：{path}")

    cands: List[Candidate] = extract(parts, fd)
    fp = build_fingerprint(parts)
    fp["label_hash"] = label_hash(cands)
    mapping = compose_mapping(cands, fd, template_id or _slug(path), path, fp, threshold,
                              parts=parts)
    if os.path.abspath(docx) != os.path.abspath(path):
        # 旧版 .doc：填充时必须打开转换后的 docx，否则结构指纹对不上
        mapping["source"]["docx"] = os.path.abspath(docx)
    mapping["stats"]["register_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    return mapping


def compose_mapping(cands: List[Candidate], fd, template_id: str, source_path: str,
                    fp: dict, threshold: float = DEFAULT_THRESHOLD,
                    decisions: Optional[Dict[str, dict]] = None,
                    parts=None) -> dict:
    """把候选锚点组装成映射表。

    decisions = {候选下标(str): {"field_key": ..., "accept": bool}}，
    人工确认结果优先于自动打分 —— 这是 Web 审核页回流配置的入口。

    parts 给定时附带不可见形态普查（窗体域/内容控件/域代码/叠加层）。
    这些位当前写入器写不了，不登记就只能“静默少提”。
    """
    t0 = time.perf_counter()
    accepted, unresolved, blocked = [], [], []
    for i, c in enumerate(cands):
        d = c.to_dict()
        d["idx"] = i
        d["verify"] = {"label": norm(c.label)}
        dec = (decisions or {}).get(str(i))
        if dec is not None:
            # 人工表态优先于类型禁区：签字/审批区默认不让程序动，但确实有的表
            # 是由申请人把主任意见打上去再交的。这种决定必须留得下痕迹，
            # 而不是被默认策略静默拒掉——那等于把人的判断当噪声。
            # 但“表态”只算人说的：模型不得自己把禁区推成可写（by="model" 一律拦）。
            key = dec.get("field_key") or c.field_key
            d["field_key"] = key
            human = (dec.get("by") or "human") != "model"
            if dec.get("accept") and key and not human \
                    and c.policy in slots.NON_FILLABLE_POLICIES:
                d["reason"] = "类型 %s：%s（模型表态不能解除禁区）" % (
                    c.slot, slots.POLICY_NAMES.get(c.policy, c.policy))
                blocked.append(d)
                continue
            if dec.get("accept") and key:
                if c.policy in slots.NON_FILLABLE_POLICIES:
                    d["policy_override"] = "人工采用，类型禁区已解除"
                accepted.append(d)
            else:
                d["reason"] = "人工未采用" if not dec.get("accept") else "未指定字段"
                unresolved.append(d)
            continue
        # 无人表态时按类型分流：签字/审批/盖章与已预勾的选项组不是“还没确认”，
        # 而是“确认了也不能写”。放进 unresolved 只会让人反复对同一个禁区表态，
        # 并且模型一旦提这些位，闸门得能给出“类型不允许”而不是“置信度不够”的理由。
        if c.policy in slots.NON_FILLABLE_POLICIES:
            d["reason"] = "类型 %s：%s" % (c.slot, slots.POLICY_NAMES.get(c.policy, c.policy))
            blocked.append(d)
            continue
        if c.field_key and c.confidence >= threshold:
            accepted.append(d)
        else:
            d["reason"] = ("未匹配到标准字段" if not c.field_key
                           else f"置信度 {c.confidence:.2f} < {threshold:.2f}")
            unresolved.append(d)

    # 同字段多位置（页眉+表格+签名区都会出现），必须 one-to-many
    grouped: Dict[str, dict] = {}
    for d in accepted:
        g = grouped.setdefault(d["field_key"], {"key": d["field_key"], "locs": []})
        g["locs"].append({
            "mode": d["mode"],
            "loc": d["loc"],
            "label": d["label"],
            "inline": d.get("inline"),
            "options": d.get("options") or [],
            # 四轴类型：写入靠 mode/loc，但“那儿到底是个什么东西”只能靠类型回答
            "carrier": d.get("carrier") or "",
            "slot": d.get("slot") or "",
            "structure": d.get("structure") or "",
            "policy": d.get("policy") or "",
            "policy_override": d.get("policy_override"),
        })

    # 类型底账：几千份没见过的模板靠这个计数自己暴露缺口，而不是静默少提
    by_slot: Dict[str, int] = {}
    by_policy: Dict[str, int] = {}
    by_structure: Dict[str, int] = {}
    for c in cands:
        by_slot[c.slot or "unknown"] = by_slot.get(c.slot or "unknown", 0) + 1
        by_policy[c.policy or "review"] = by_policy.get(c.policy or "review", 0) + 1
        by_structure[c.structure or "unknown"] = by_structure.get(c.structure or "unknown", 0) + 1

    required = {k for k, v in fd.fields.items() if v.get("required")}
    covered = set(grouped)
    # 覆盖率的分母只算“可填位”：签字/审批/已预勾这类禁区本来就不是程序的责任，
    # 把它们计进去会让模板越完整反而分数越低，也没法跟旧语料横向对比。
    fillable_labels = {c.label for c in cands
                       if c.label and c.policy not in slots.NON_FILLABLE_POLICIES}
    coverage = len(covered) / max(1, len(fillable_labels))

    forms = survey_forms(parts) if parts is not None else None
    regions = score_regions(parts) if parts is not None else []

    mapping = {
        "template_id": template_id or _slug(source_path),
        "source": {
            "path": os.path.abspath(source_path),
            "filename": os.path.basename(source_path),
            "sha256": sha256_file(source_path),
            "size": os.path.getsize(source_path),
        },
        "fingerprint": fp,
        "field_dict_version": fd.version,
        "registered_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "threshold": threshold,
        "fields": sorted(grouped.values(), key=lambda x: x["key"]),
        "unresolved": unresolved,
        # 类型禁区：单独列表而不是塞进 fields，是为了让“为什么这些空格没填”在库里可见
        "non_fillable": [sorted_block(d) for d in blocked],
        # 逐行矩阵（量化评分表）：整表不当候选提，但一行一问地登记在这里
        "regions": regions,
        # 写不了的机制型位置清单（窗体域/内容控件/域代码/文本框），有则必列
        "forms": forms or {"kinds": {}, "instrs": {}, "overlays": 0, "spots": []},
        "stats": {
            "candidates": len(cands),
            "accepted": len(accepted),
            "unresolved": len(unresolved),
            "non_fillable": len(blocked),
            "by_slot": dict(sorted(by_slot.items(), key=lambda x: -x[1])),
            "by_policy": dict(sorted(by_policy.items())),
            "by_structure": dict(sorted(by_structure.items(), key=lambda x: -x[1])),
            "forms": (forms or {}).get("kinds", {}),
            "regions": len(regions),
            "matrix_rows": sum(len(r["items"]) for r in regions),
            "coverage": round(coverage, 4),
            "required_missing": sorted(required - covered),
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            "needs_review": bool(unresolved),
        },
    }
    return mapping


def _worker(args):
    path, threshold, fd_path, cache_dir = args
    from .fielddict import FieldDict
    fd = FieldDict(fd_path)
    try:
        return register_file(path, fd, threshold, cache_dir=cache_dir)
    except Exception as e:  # 单份失败不影响整批
        return {"source": {"path": path, "filename": os.path.basename(path)},
                "error": f"{type(e).__name__}: {e}"}


def register_dir(src_dir: str, out_dir: str, fd, threshold: float = DEFAULT_THRESHOLD,
                 workers: int = 8, limit: Optional[int] = None,
                 cache_dir: Optional[str] = None) -> dict:
    files = []
    for root, _, names in os.walk(src_dir):
        for n in names:
            if n.lower().endswith(DOC_EXTS) and not n.startswith("~$"):
                files.append(os.path.join(root, n))
    files.sort()
    if limit:
        files = files[:limit]
    os.makedirs(out_dir, exist_ok=True)
    cache_dir = cache_dir or DEFAULT_DOC_CACHE

    # .doc 转换在主进程串行做：Word COM 不是并发安全的，多进程同时唤 Word 会死锁/失败
    prewarm: List[dict] = []
    kept: List[str] = []
    for p in files:
        try:
            if convert.needs_conversion(p):
                convert.ensure_docx(p, cache_dir=cache_dir)
            kept.append(p)
        except Exception as e:  # noqa: BLE001
            prewarm.append({"source": {"path": p, "filename": os.path.basename(p)},
                            "error": f"{type(e).__name__}: {e}"})
    files = kept

    results = list(prewarm)
    t0 = time.perf_counter()
    with ProcessPoolExecutor(max_workers=workers) as ex:
        futures = {ex.submit(_worker, (p, threshold, fd.path, cache_dir)): p for p in files}
        for fu in as_completed(futures):
            results.append(fu.result())

    index = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
             "templates": [], "summary": {}}
    need_review = failed = 0
    for m in results:
        if "error" in m:
            failed += 1
            index["templates"].append({"template_id": None, "file": m["source"]["filename"],
                                       "error": m["error"]})
            continue
        tid = m["template_id"]
        out = os.path.join(out_dir, f"{tid}.json")
        with open(out, "w", encoding="utf-8") as f:
            json.dump(m, f, ensure_ascii=False, indent=2)
        st = m["stats"]
        if st["needs_review"]:
            need_review += 1
        index["templates"].append({
            "template_id": tid,
            "file": m["source"]["filename"],
            "mapping": os.path.basename(out),
            "fields": len(m["fields"]),
            "coverage": st["coverage"],
            "unresolved": st["unresolved"],
            "required_missing": st["required_missing"],
            # 批量扫几千份时，这份索引就是类型雷达的台账：哪份没见过的形态冒出来了，
            # 不必打开单份映射表就能看到（unknown 非零就是要补判据的位置）。
            "blocked": st.get("non_fillable", 0),
            "unknown_slot": (st.get("by_slot") or {}).get("unknown", 0),
            "regions": st.get("regions", 0),
            "form_kinds": st.get("forms", {}),
        })
    total = len(results)
    index["summary"] = {
        "total": total,
        "ok": total - failed,
        "failed": failed,
        "needs_review": need_review,
        "auto_clean": total - failed - need_review,
        "elapsed_s": round(time.perf_counter() - t0, 2),
        "blocked": sum(t.get("blocked", 0) for t in index["templates"]),
        "unknown_slot": sum(t.get("unknown_slot", 0) for t in index["templates"]),
        "regions": sum(t.get("regions", 0) for t in index["templates"]),
    }
    with open(os.path.join(out_dir, "index.json"), "w", encoding="utf-8") as f:
        json.dump(index, f, ensure_ascii=False, indent=2)
    return index


def merge_review(mapping_path: str, review_path: str, out_path: Optional[str] = None) -> dict:
    """把人工确认的结果合并进映射表（审核通过的低置信度字段转正）。"""
    with open(mapping_path, encoding="utf-8") as f:
        m = json.load(f)
    with open(review_path, encoding="utf-8") as f:
        review = json.load(f)  # {"accepted":[{field_key, mode, loc, label, inline, options}]}
    grouped = {g["key"]: g for g in m["fields"]}
    for d in review.get("accepted", []):
        g = grouped.setdefault(d["field_key"], {"key": d["field_key"], "locs": []})
        # 四轴类型一并合进 loc：人工转正的锚点不能成为“有落点没类型”的漏项
        g["locs"].append({k: d.get(k) for k in ("mode", "loc", "label", "inline", "options",
                                                "carrier", "slot", "structure", "policy")})
    m["fields"] = sorted(grouped.values(), key=lambda x: x["key"])
    kept = [u for u in m["unresolved"] if u.get("review_id") not in
            {d.get("review_id") for d in review.get("accepted", [])}]
    m["unresolved"] = kept
    m["stats"]["needs_review"] = bool(kept)
    m["reviewed_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    dst = out_path or mapping_path
    with open(dst, "w", encoding="utf-8") as f:
        json.dump(m, f, ensure_ascii=False, indent=2)
    return m
