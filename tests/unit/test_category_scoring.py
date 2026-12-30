"""防单分项退化的品类加权（WO-07）。

护栏：有效分项 < 2 -> 单信号降级，不做权重放大、不跨组混排。
"""

from __future__ import annotations

import pytest

from shangmao.sales.category_scoring import rank_leads, score_lead

pytestmark = pytest.mark.unit

W = {"availability": 0.4, "exclusivity": 0.2, "expiry": 0.2, "facility": 0.2}


class TestWeightedScoring:
    def test_full_signals_weighted(self):
        r = score_lead({"availability": 0.9, "exclusivity": 0.5,
                        "expiry": 0.3, "facility": 1.0}, W)
        assert not r.degraded
        # 手算：0.9*.4 + 0.5*.2 + 0.3*.2 + 1.0*.2 = 0.36+0.1+0.06+0.2 = 0.72
        assert r.score == pytest.approx(0.72)

    def test_missing_signals_renormalize_weights(self):
        r = score_lead({"availability": 0.9, "exclusivity": None,
                        "expiry": 0.3, "facility": None}, W)
        assert not r.degraded
        # 手算：有效权重 0.4+0.2=0.6 -> (0.36+0.06)/0.6 = 0.70
        assert r.score == pytest.approx(0.70)


class TestDegradationGuardrail:
    def test_single_signal_degrades(self):
        r = score_lead({"availability": 0.95, "exclusivity": None,
                        "expiry": None, "facility": None}, W)
        assert r.degraded
        assert r.score is None
        assert r.single_signal == ("availability", 0.95)

    def test_all_missing_degrades(self):
        r = score_lead({"availability": None, "exclusivity": None,
                        "expiry": None, "facility": None}, W)
        assert r.degraded
        assert r.single_signal is None

    def test_unknown_signal_rejected(self):
        with pytest.raises(ValueError, match="未知信号分项"):
            score_lead({"mood": 1.0}, W)

    def test_degraded_not_mixed_in_ranking(self):
        leads = [
            ("店A", score_lead({"availability": 0.9, "exclusivity": 0.8,
                                "expiry": None, "facility": None}, W)),
            ("店B", score_lead({"availability": 0.99, "exclusivity": None,
                                "expiry": None, "facility": None}, W)),  # 单信号降级
            ("店C", score_lead({"availability": 0.5, "exclusivity": 0.5,
                                "expiry": 0.5, "facility": 0.5}, W)),
        ]
        ranked, degraded, excluded = rank_leads(leads)
        names = [n for n, _ in ranked]
        assert "店B" not in names          # 降级线索不混排
        assert degraded == ["店B"]
        assert excluded == []
        assert names[0] == "店A"           # 店A 加权 0.86 高于店C 0.5

    def test_zero_availability_is_gate_not_score(self):
        """审计场景：可售为 0 即便其他分项满分，也不得参与排序。"""
        r = score_lead({"availability": 0.0, "exclusivity": 1.0,
                        "expiry": 1.0, "facility": 1.0}, W)
        assert r.excluded
        assert r.score is None
        ranked, _degraded, excluded = rank_leads([("不可售店品", r)])
        assert ranked == []
        assert excluded == ["不可售店品"]
