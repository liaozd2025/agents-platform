"""Word 模板解析与填充引擎（自 docx_filler 收敛移植）。

引擎对外只暴露四个动作：解析模板产出候选、按人工决策组装映射、
填充数据产出文档、回读校验。所有函数都是纯同步纯 CPU 的，
调用方负责放到线程里执行，不在此处持有数据库或对象存储连接。
"""

from __future__ import annotations

from functools import lru_cache

from .anchors import extract as extract_candidates
from .convert import ConvertError, ensure_docx
from .fielddict import DEFAULT_PATH as FIELD_DICT_PATH
from .fielddict import FieldDict, adapt_data
from .fill import fill
from .ooxml import read_parts
from .register import DEFAULT_THRESHOLD, build_fingerprint, compose_mapping, register_file
from .slots import slot_label

__all__ = [
    "ConvertError",
    "DEFAULT_THRESHOLD",
    "FIELD_DICT_PATH",
    "FieldDict",
    "adapt_data",
    "build_fingerprint",
    "compose_mapping",
    "extract_candidates",
    "fill",
    "field_dict",
    "field_dict_version",
    "read_parts",
    "register_file",
    "register_with_candidates",
    "slot_label",
]


@lru_cache(maxsize=1)
def field_dict() -> FieldDict:
    """返回进程内共享的标准字段字典（内容随代码走，不需要热更新）。"""
    return FieldDict()


def field_dict_version() -> str:
    """按字典内容取版本指纹，供模板记录声明自己按哪一版字段字典注册。"""
    import hashlib

    with open(FIELD_DICT_PATH, "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest()[:8]


def register_with_candidates(
    path: str,
    template_id: str,
    *,
    threshold: float = DEFAULT_THRESHOLD,
) -> tuple[dict, list[dict]]:
    """注册模板并额外返回带下标的候选明细。

    ``register_file`` 输出的 mapping 把同字段的多个写入位聚合成 locs，
    候选下标在这一步就丢了；审核页需要按 idx 回写结论，所以这里保留一份
    原始候选。步骤与 register_file 完全一致，只是多带了候选列表。
    """
    from .anchors import extract, label_hash
    from .register import compose_mapping

    docx = ensure_docx(path)
    parts = read_parts(docx)
    if not parts:
        raise ValueError(f"不是可解析的 docx：{path}")
    dictionary = field_dict()
    candidates = extract(parts, dictionary)
    fingerprint = build_fingerprint(parts)
    fingerprint["label_hash"] = label_hash(candidates)
    mapping = compose_mapping(
        candidates, dictionary, template_id, path, fingerprint, threshold, parts=parts
    )
    payload: list[dict] = []
    for index, candidate in enumerate(candidates):
        item = candidate.to_dict()
        item["idx"] = index
        payload.append(item)
    return mapping, payload
