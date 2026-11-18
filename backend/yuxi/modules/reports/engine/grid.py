# -*- coding: utf-8 -*-
"""逻辑网格还原：把 gridSpan / vMerge 展开成 (row, logical_col)。

坑点：合并单元格在 OOXML 里是一个 tc + gridSpan，若按物理顺序索引会错位；
vMerge="continue" 的 tc 只是视觉延续，不承载独立内容，必须跳过。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from lxml import etree

from .ooxml import W, tc_text


@dataclass
class Cell:
    part: str
    table_idx: int
    row: int
    col: int
    span: int
    vmerge: Optional[str]  # None | 'restart'
    tc: etree._Element = field(repr=False)
    text: str

    @property
    def loc(self) -> dict:
        return {"part": self.part, "table": self.table_idx, "row": self.row, "col": self.col}


def build_grid(tbl: etree._Element, part: str, table_idx: int) -> Tuple[List[Cell], int]:
    grid_el = tbl.find(W + "tblGrid")
    ncols = len(grid_el.findall(W + "gridCol")) if grid_el is not None else 0
    cells: List[Cell] = []
    for ri, tr in enumerate(tbl.findall(W + "tr")):
        col = 0
        for tc in tr.findall(W + "tc"):
            pr = tc.find(W + "tcPr")
            gs = pr.find(W + "gridSpan") if pr is not None else None
            span = int(gs.get(W + "val")) if gs is not None else 1
            vm_el = pr.find(W + "vMerge") if pr is not None else None
            vmerge = (vm_el.get(W + "val") or "continue") if vm_el is not None else None
            if vmerge != "continue":
                cells.append(
                    Cell(part, table_idx, ri, col, span, vmerge, tc, tc_text(tc))
                )
            col += span
            ncols = max(ncols, col)
    return cells, ncols


def iter_tables(part_root: etree._Element, part_name: str):
    for ti, tbl in enumerate(part_root.iter(W + "tbl")):
        yield ti, tbl


def grid_index(cells: List[Cell]) -> Dict[Tuple[int, int], Cell]:
    return {(c.row, c.col): c for c in cells}


def find_cell(parts: Dict[str, etree._Element], loc: dict) -> Optional[Cell]:
    """按 (part, table, row, col) 精确定位单元格。"""
    part = loc.get("part")
    root = parts.get(part)
    if root is None:
        return None
    tables = list(root.iter(W + "tbl"))
    ti = loc.get("table", 0)
    if ti >= len(tables):
        return None
    cells, _ = build_grid(tables[ti], part, ti)
    for c in cells:
        if c.row == loc.get("row") and c.col == loc.get("col"):
            return c
    return None


def search_all(parts: Dict[str, etree._Element]):
    """遍历所有部件/表格，产出 (Cell, neighbors) 便于兜底查找。"""
    for part, root in parts.items():
        for ti, tbl in iter_tables(root, part):
            cells, ncols = build_grid(tbl, part, ti)
            idx = grid_index(cells)
            for c in cells:
                yield c, idx, ncols
