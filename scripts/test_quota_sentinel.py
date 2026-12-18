#!/usr/bin/env python3
"""quota-sentinel 的自检：消耗速率计算与耗尽预测。

纯 stdlib，不联网。跑法：python3 scripts/test_quota_sentinel.py
"""
import importlib.util
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))


def load_module():
    spec = importlib.util.spec_from_file_location(
        "quota_sentinel", os.path.join(HERE, "quota_sentinel.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


qs = load_module()

MINUTE = 60.0
HOUR = 3600.0


def sample(t, remaining, reset_at=1000000, window_start=None):
    return {"t": t, "remaining": remaining, "reset_at": reset_at,
            "window_start": window_start}


class ConsumptionRateTest(unittest.TestCase):
    def test_measured_rate_from_two_samples(self):
        # 10 分钟内消耗 20% -> 2 %/分钟
        samples = [sample(0, 80.0), sample(10 * MINUTE, 60.0)]
        rate, _ = qs.consumption_rate(samples, 10 * MINUTE)
        self.assertAlmostEqual(rate, 2.0, places=6)

    def test_span_too_short_falls_back(self):
        # 跨度 20 秒 < MIN_RATE_SPAN_SECONDS，实测速率不可信
        samples = [sample(0, 80.0), sample(20, 60.0)]
        rate, basis = qs.consumption_rate(samples, 20)
        # 没有 window_start，算不出速率
        self.assertIsNone(rate)
        self.assertIn("样本不足", basis)

    def test_zero_consumption_returns_zero_rate(self):
        # 跨度够但没消耗：速率是 0，不是「算不出」
        samples = [sample(0, 80.0), sample(30 * MINUTE, 80.0)]
        rate, _ = qs.consumption_rate(samples, 30 * MINUTE)
        self.assertEqual(rate, 0.0)

    def test_window_average_rate(self):
        # 没有实测样本（有 window_start），退回窗口平均速率
        # 窗口 100 分钟，已用 20% -> 0.2 %/分钟
        now = 100 * MINUTE
        samples = [sample(0, 80.0, window_start=0)]
        rate, basis = qs.consumption_rate(samples, now)
        self.assertAlmostEqual(rate, 0.2, places=6)
        self.assertIn("窗口平均速率", basis)


class PredictExhaustionTest(unittest.TestCase):
    def test_will_exhaust_before_window_reset(self):
        # 速率 1 %/分钟，剩 50%，60 分钟后窗口重置 -> 50 分钟后耗尽，早于重置
        now = 0.0
        reset_at = (now + 60 * MINUTE) * 1000
        samples = [sample(0, 80.0, reset_at), sample(30 * MINUTE, 50.0, reset_at)]
        info = {"remaining_percent": 50.0, "reset_at": reset_at}
        will, reason = qs.predict_exhaustion(samples, info, now)
        self.assertTrue(will)
        self.assertIn("耗尽", reason)

    def test_will_not_exhaust_window_resets_first(self):
        # 速率 0.1 %/分钟，剩 50% -> 500 分钟后耗尽，但窗口 60 分钟后重置
        now = 0.0
        reset_at = (now + 60 * MINUTE) * 1000
        samples = [sample(0, 80.0, reset_at), sample(30 * MINUTE, 77.0, reset_at)]
        info = {"remaining_percent": 77.0, "reset_at": reset_at}
        will, reason = qs.predict_exhaustion(samples, info, now)
        self.assertFalse(will)
        self.assertIn("不会耗尽", reason)

    def test_already_exhausted(self):
        info = {"remaining_percent": 0.0, "reset_at": 1000000}
        will, _ = qs.predict_exhaustion([], info, 0.0)
        self.assertTrue(will)

    def test_no_rate_means_no_prediction(self):
        # 算不出速率时不预测，交给剩余百分比阈值兜底
        info = {"remaining_percent": 90.0, "reset_at": 1000000}
        will, reason = qs.predict_exhaustion([], info, 0.0)
        self.assertFalse(will)
        self.assertIn("无法计算", reason)

    def test_zero_consumption_never_exhausts(self):
        now = 0.0
        reset_at = (now + 120 * MINUTE) * 1000
        samples = [sample(0, 80.0, reset_at), sample(60 * MINUTE, 80.0, reset_at)]
        info = {"remaining_percent": 80.0, "reset_at": reset_at}
        will, reason = qs.predict_exhaustion(samples, info, now)
        self.assertFalse(will)
        self.assertIn("不会耗尽", reason)

    def test_missing_reset_time(self):
        info = {"remaining_percent": 50.0, "reset_at": None}
        will, reason = qs.predict_exhaustion([], info, 0.0)
        self.assertFalse(will)
        self.assertIn("无法预测", reason)


class SampleWindowTest(unittest.TestCase):
    def test_samples_from_other_window_dropped(self):
        # 不同 reset_at 的样本不能混进速率计算
        now = 1000.0
        old = {"samples": [sample(0, 50.0, reset_at=111, window_start=0),
                           sample(600, 40.0, reset_at=111, window_start=0)]}
        path = qs.samples_path()
        backup = None
        try:
            with open(path, "r", encoding="utf-8") as fh:
                backup = fh.read()
        except Exception:
            pass
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                import json
                json.dump(old, fh)
            info = {"remaining_percent": 90.0, "reset_at": 222, "window_start": 100}
            kept = qs.record_sample(info, now)
            self.assertEqual(len(kept), 1)
            self.assertEqual(kept[0]["reset_at"], 222)
        finally:
            if backup is not None:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(backup)
            elif os.path.exists(path):
                os.remove(path)


class ProjectMatchTest(unittest.TestCase):
    def test_same_project_normalizes_separators_and_case(self):
        self.assertTrue(qs._same_project("/Users/x/Proj", "/users/x/proj/"))
        self.assertFalse(qs._same_project("/Users/x/Other", "/users/x/proj"))
        self.assertFalse(qs._same_project(None, "/users/x/proj"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
