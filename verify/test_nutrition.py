"""营养偏差校验的验收：倾向向量 vs 需求向量，容差 ±1。"""

from __future__ import annotations

from verify.conftest import make_card, make_hard
from verify.nutrition import clinical_targets, nutrition_deviation


def test_targets_from_clinical():
    hard = make_hard(clinical={"sodium": "strict_low", "sugar": "low", "protein": "high"})
    assert clinical_targets(hard) == {"钠": -2.0, "糖": -1.0, "蛋白": 1.0}


def test_no_clinical_no_evaluation():
    report = nutrition_deviation([make_card()], make_hard())
    assert report.ok and report.dims == () and "不评偏差" in report.note


def test_real_data_is_reported_as_insufficient(real_cards):
    """当前真实卡片倾向全 null：如实报告证据不足，不是放行也不是误判。"""
    report = nutrition_deviation(real_cards[:20], make_hard(clinical={"sodium": "low"}))
    assert report.ok
    assert report.evaluated_dims == 0
    assert "证据不足" in report.note


def test_deviation_within_tolerance():
    cards = [make_card(tendency={"钠": -2}), make_card(tendency={"钠": -1})]
    report = nutrition_deviation(cards, make_hard(clinical={"sodium": "low"}))
    dim = report.dims[0]
    assert dim.actual == -1.5 and dim.deviation == -0.5
    assert dim.within_tolerance is True and dim.sample_size == 2
    assert report.ok


def test_deviation_beyond_tolerance_fails():
    cards = [make_card(tendency={"钠": 2}), make_card(tendency={"钠": 1})]
    report = nutrition_deviation(cards, make_hard(clinical={"sodium": "strict_low"}))
    dim = report.dims[0]
    assert dim.actual == 1.5 and dim.deviation == 3.5
    assert dim.within_tolerance is False
    assert not report.ok


def test_null_tendency_excluded_from_mean():
    cards = [make_card(tendency={"钠": 0}), make_card()]  # 第二张全 null
    report = nutrition_deviation(cards, make_hard(clinical={"sodium": "low"}))
    assert report.dims[0].sample_size == 1 and report.dims[0].actual == 0


def test_beneficial_dims_targeted():
    cards = [make_card(tendency={"蛋白": 2})]
    report = nutrition_deviation(cards, make_hard(clinical={"protein": "high"}))
    assert report.dims[0].target == 1.0 and report.dims[0].within_tolerance is True
