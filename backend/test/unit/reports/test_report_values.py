"""填充值准入校验的单测：识别「一个字段里并列多个候选值」。"""

from __future__ import annotations

from yuxi.modules.reports.engine.fielddict import FieldDict
from yuxi.modules.reports.values import parallel_candidates

FD = FieldDict()


def test_flags_parallel_pack_specs_over_limit() -> None:
    """超长的并列包装规格必须拦下，并原样给出候选，供模型向用户确认。"""
    data = {
        "规格": (
            "5厘米×7厘米/贴×2贴/袋×4袋/盒、5厘米×7厘米/贴×2贴/袋×6袋/盒、"
            "5厘米×7厘米/贴×2贴/袋×8袋/盒、4厘米×4厘米/贴×8贴/袋×5袋/盒"
        )
    }

    found = parallel_candidates(FD, data)

    assert list(found) == ["spec"]
    assert len(found["spec"]) == 4
    assert found["spec"][0].startswith("5厘米×7厘米")


def test_accepts_single_spec_within_limit() -> None:
    """单一规格在上限内，不构成损坏，放行。"""
    assert parallel_candidates(FD, {"spec": "5厘米×7厘米/贴×2贴/袋×4袋/盒"}) == {}


def test_accepts_long_prose_without_parallel_candidates() -> None:
    """超长的叙述性文字即使带顿号也不误判：段长超过 40 字即视为正文。"""
    prose = "本品为外用药，皮肤破溃处禁用；忌生冷食物，避风寒；" * 15

    assert len(prose) > FD.max_len("efficacy")
    assert parallel_candidates(FD, {"efficacy": prose}) == {}


def test_ignores_non_string_values() -> None:
    """非字符串值交给引擎的类型归一处理，这里不介入。"""
    assert parallel_candidates(FD, {"spec": ["a", "b"], "dosage_form": None}) == {}
