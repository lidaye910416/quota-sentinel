#!/usr/bin/env python3
"""quota-sentinel 的自检：消耗速率计算与耗尽预测。

纯 stdlib，不联网。跑法：python3 scripts/test_quota_sentinel.py
"""
import contextlib
import importlib.util
import inspect
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta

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


class CronExpiryTest(unittest.TestCase):
    """到期时刻解析：cron 只有月/日/时/分，年份从 createdAt 推。"""

    def test_fire_time_in_same_year(self):
        # 2026-12-19 21:12 建的任务，cron 指向 12-20 02:07
        created = int(datetime(2026, 12, 19, 21, 12).timestamp() * 1000)
        fire = qs.cron_fire_at_ms("7 2 20 12 *", created)
        want = int(datetime(2026, 12, 20, 2, 7).timestamp() * 1000)
        self.assertEqual(fire, want)

    def test_fire_time_crosses_into_next_year(self):
        # 12-31 建的任务，cron 指向 1-02 —— 落在下一年
        created = int(datetime(2026, 12, 31, 22, 0).timestamp() * 1000)
        fire = qs.cron_fire_at_ms("7 2 2 1 *", created)
        want = int(datetime(2027, 1, 2, 2, 7).timestamp() * 1000)
        self.assertEqual(fire, want)

    def test_fire_time_ignores_created_seconds(self):
        # createdAt 带了秒数，年份归属不该被影响
        base = int(datetime(2026, 6, 1, 10, 0).timestamp() * 1000)
        with_seconds = base + 45_000
        self.assertEqual(qs.cron_fire_at_ms("0 12 2 6 *", with_seconds),
                         qs.cron_fire_at_ms("0 12 2 6 *", base))

    def test_unparsable_cron_returns_none(self):
        created = int(datetime(2026, 12, 19, 21, 12).timestamp() * 1000)
        self.assertIsNone(qs.cron_fire_at_ms("7 2 20 12", created))     # 少一段
        self.assertIsNone(qs.cron_fire_at_ms("7 2 20 12 * *", created))  # 多一段
        self.assertIsNone(qs.cron_fire_at_ms("x 2 20 12 *", created))   # 不是数字
        self.assertIsNone(qs.cron_fire_at_ms("70 2 20 12 *", created))  # 分钟越界
        self.assertIsNone(qs.cron_fire_at_ms("", created))
        self.assertIsNone(qs.cron_fire_at_ms("7 2 20 12 *", None))      # 没有 createdAt

    def test_expired_after_fire_time(self):
        created = int(datetime(2026, 12, 19, 21, 12).timestamp() * 1000)
        fire = qs.cron_fire_at_ms("7 2 20 12 *", created)
        self.assertFalse(qs.cron_is_expired("7 2 20 12 *", created, fire - 1000))
        # 宽限五分钟：上游命中后可能晚 60–90 秒才投递，这段时间里不能当死条目删掉
        self.assertFalse(qs.cron_is_expired("7 2 20 12 *", created, fire + 120_000))
        self.assertTrue(qs.cron_is_expired("7 2 20 12 *", created,
                                         fire + qs.CRON_EXPIRE_GRACE_MS + 1000))

    def test_unparsable_cron_is_not_treated_as_expired(self):
        # 看不懂 cron ≠ 已过期：以前这里返回 True，会把看不懂 cron 的任务直接删掉
        created = int(datetime(2026, 12, 19, 21, 12).timestamp() * 1000)
        self.assertFalse(qs.cron_is_expired("坏 cron", created, created))
        self.assertFalse(qs.cron_is_expired("0 2 * * *", created, created))


class OwnerSessionAliveTest(unittest.TestCase):
    """owner_session_alive：判断登记那条任务的会话是不是还活着。"""

    def base_task(self, **kw):
        task = {"id": "x", "cron": "7 2 20 12 *", "plugin": qs.PLUGIN_NAME}
        task.update(kw)
        return task

    def test_dead_pid_means_dead_session(self):
        task = self.base_task(createdByPid=999998, createdByProcStart="Sat Dec 19 05:00:00 2026")
        self.assertFalse(qs.owner_session_alive(task))

    def test_live_pid_with_matching_start_time_means_alive(self):
        task = self.base_task(createdByPid=os.getpid(), createdByProcStart="x")
        # 启动时刻读不出来时按活着处理（保守）
        self.assertTrue(qs.owner_session_alive(task))

    def test_no_pid_but_old_enough_is_dead(self):
        now = int(time.time() * 1000)
        task = self.base_task(createdAt=now - qs.ORPHAN_TASK_MS - 1000)
        self.assertFalse(qs.owner_session_alive(task, now))

    def test_no_pid_and_recent_is_left_alone(self):
        now = int(time.time() * 1000)
        task = self.base_task(createdAt=now - 1000)
        self.assertTrue(qs.owner_session_alive(task, now))


class UpsertTaskTest(unittest.TestCase):
    """upsert_task 对「别的会话留下的任务」的接管与丢弃。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="quota-sentinel-test-")
        self.root = os.path.join(self.tmp, "proj")
        self.path = os.path.join(self.root, ".claude", "scheduled_tasks.json")
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def write_tasks(self, tasks):
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump({"tasks": tasks}, fh)

    def read_tasks(self):
        with open(self.path, "r", encoding="utf-8") as fh:
            return json.load(fh)["tasks"]

    def other_session_task(self, cron, created_at=None):
        return {
            "id": "dead1234",
            "cron": cron,
            "prompt": "旧提示",
            "createdAt": created_at if created_at is not None else int(time.time() * 1000),
            "createdInProject": self.root,
            "plugin": qs.PLUGIN_NAME,
            "createdBySessionId": "old-session",
            "createdByPid": 4242,
            "createdByProcStart": 999,
        }

    def expired_pair(self):
        """造一个「已到期但字段自洽」的任务：createdAt 在三天前，cron 指向当天 04:00。

        createdAt 与 cron 的时刻必须自洽（cron 在 createdAt 之后），否则
        cron_fire_at_ms 的跨年规则会把它推到下一年——插件自己写出来的任务
        不会出现这种组合。
        """
        created = datetime.now().replace(hour=3, minute=0, second=0, microsecond=0) \
            - timedelta(days=3)
        target = created.replace(hour=4)
        cron = "%d %d %d %d *" % (target.minute, target.hour, target.day, target.month)
        return cron, int(created.timestamp() * 1000)

    def test_takes_over_unexpired_task_from_other_session(self):
        # 未到期的、别的会话留下的任务：接管
        cron = qs.build_cron(int(time.time() * 1000) + 3600_000)[0]
        task = self.other_session_task(cron)
        self.write_tasks([task])

        action, task_id = qs.upsert_task(self.root, "my-session", cron, "新提示")

        self.assertEqual(action, "unchanged")
        self.assertEqual(task_id, "dead1234")
        tasks = self.read_tasks()
        self.assertEqual(len(tasks), 1)
        got = tasks[0]
        # 接管：会话 id 换成当前的，租约键删掉
        self.assertEqual(got.get("createdBySessionId"), "my-session")
        self.assertNotIn("createdByPid", got)
        self.assertNotIn("createdByProcStart", got)
        # id / cron / prompt / createdAt / createdInProject / plugin 原样保留
        self.assertEqual(got.get("id"), "dead1234")
        self.assertEqual(got.get("cron"), cron)
        self.assertEqual(got.get("prompt"), "旧提示")
        self.assertEqual(got.get("createdAt"), task["createdAt"])
        self.assertEqual(got.get("createdInProject"), self.root)
        self.assertEqual(got.get("plugin"), qs.PLUGIN_NAME)

    def test_drops_expired_task_from_other_session(self):
        # 到期的任务整条丢弃，并新建一条
        expired_cron, created = self.expired_pair()
        self.write_tasks([self.other_session_task(expired_cron, created)])
        new_cron = qs.build_cron(int(time.time() * 1000) + 3600_000)[0]

        action, task_id = qs.upsert_task(self.root, "my-session", new_cron, "新提示")

        self.assertEqual(action, "created")
        tasks = self.read_tasks()
        self.assertEqual(len(tasks), 1)
        self.assertNotEqual(tasks[0].get("id"), "dead1234")
        self.assertEqual(tasks[0].get("createdBySessionId"), "my-session")
        self.assertEqual(tasks[0].get("cron"), new_cron)

    def test_same_cron_not_registered_twice(self):
        # 接管后 cron 与本次相同 → 沿用那一条，不新建
        cron = qs.build_cron(int(time.time() * 1000) + 3600_000)[0]
        self.write_tasks([self.other_session_task(cron)])

        action, task_id = qs.upsert_task(self.root, "my-session", cron, "新提示")

        self.assertEqual(action, "unchanged")
        self.assertEqual(task_id, "dead1234")
        self.assertEqual(len(self.read_tasks()), 1)

    def test_leaves_task_of_live_session_alone(self):
        # 别的会话还活着（租约进程还在）：它的调度器会认领并投递 —— 不抢、不删，
        # 也不重复登记第二条（同一个提醒响两次没意义）。
        cron = qs.build_cron(int(time.time() * 1000) + 3600_000)[0]
        task = self.other_session_task(cron)
        task["createdByPid"] = os.getpid()   # 活着的进程
        self.write_tasks([task])

        action, task_id = qs.upsert_task(self.root, "my-session", cron, "新提示")

        self.assertEqual(action, "unchanged")
        self.assertEqual(task_id, "dead1234")
        tasks = self.read_tasks()
        self.assertEqual(len(tasks), 1)
        got = tasks[0]
        # 归属还是原来那个会话，租约键也还在 —— 一个字没动
        self.assertEqual(got.get("createdBySessionId"), "old-session")
        self.assertEqual(got.get("createdByPid"), os.getpid())
        self.assertIn("createdByProcStart", got)
        self.assertEqual(got.get("prompt"), "旧提示")

    def test_live_session_task_with_other_cron_is_replaced(self):
        # 别的会话还活着、但 cron 不同 = 过期窗口：那条丢掉，本次登记新的
        old_cron = qs.build_cron(int(time.time() * 1000) + 3600_000)[0]
        task = self.other_session_task(old_cron)
        task["createdByPid"] = os.getpid()
        self.write_tasks([task])
        new_cron = qs.build_cron(int(time.time() * 1000) + 7200_000)[0]

        action, _ = qs.upsert_task(self.root, "my-session", new_cron, "新提示")

        self.assertEqual(action, "created")
        tasks = self.read_tasks()
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0].get("cron"), new_cron)
        self.assertEqual(tasks[0].get("createdBySessionId"), "my-session")

    def test_two_dead_tasks_same_cron_leave_one(self):
        # 两条同 cron、租约进程都死了：只能留一条，否则提醒会响两次，
        # 而且多出来的那条成了孤儿（额度恢复时撤不掉，到点照样响）
        cron = qs.build_cron(int(time.time() * 1000) + 3600_000)[0]
        first = self.other_session_task(cron)
        first["id"] = "dead0001"
        second = dict(first)
        second["id"] = "dead0002"
        self.write_tasks([first, second])

        action, task_id = qs.upsert_task(self.root, "my-session", cron, "新提示")

        self.assertEqual(action, "unchanged")
        tasks = self.read_tasks()
        self.assertEqual(len(tasks), 1)
        self.assertIn(tasks[0].get("id"), ("dead0001", "dead0002"))
        self.assertEqual(tasks[0].get("createdBySessionId"), "my-session")

    def test_dead_task_with_other_cron_is_replaced(self):
        # 死会话留下的任务 cron 跟本次算出来的不同 = 过期窗口：丢掉，登记新的
        old_cron = qs.build_cron(int(time.time() * 1000) + 3600_000)[0]
        self.write_tasks([self.other_session_task(old_cron)])
        new_cron = qs.build_cron(int(time.time() * 1000) + 7200_000)[0]

        action, _ = qs.upsert_task(self.root, "my-session", new_cron, "新提示")

        self.assertEqual(action, "created")
        tasks = self.read_tasks()
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0].get("cron"), new_cron)

    def test_dead_task_not_taken_over_without_session_id(self):
        # 拿不到自己的会话 id 就接不了管（上游认领看的是会话 id），别把那条弄废
        cron = qs.build_cron(int(time.time() * 1000) + 3600_000)[0]
        self.write_tasks([self.other_session_task(cron)])

        action, _ = qs.upsert_task(self.root, "", cron, "新提示")

        self.assertEqual(action, "created")
        tasks = self.read_tasks()
        self.assertEqual(len(tasks), 1)
        # 拿不到会话 id 就不写这个键（上游按「没写」处理）
        self.assertNotIn("createdBySessionId", tasks[0])

    def test_untouched_tasks_of_other_plugins(self):
        # 别的插件的任务不碰
        cron = qs.build_cron(int(time.time() * 1000) + 3600_000)[0]
        other = {"id": "aaaa", "cron": cron, "prompt": "别人的",
                 "createdAt": int(time.time() * 1000), "plugin": "other@other",
                 "createdBySessionId": "old-session"}
        self.write_tasks([other])

        qs.upsert_task(self.root, "my-session", cron, "新提示")

        tasks = self.read_tasks()
        self.assertEqual(len(tasks), 2)
        kept = [t for t in tasks if t.get("id") == "aaaa"][0]
        self.assertEqual(kept.get("createdBySessionId"), "old-session")
        self.assertEqual(kept.get("prompt"), "别人的")

    def test_expired_task_is_dropped_even_with_same_cron(self):
        # 到期的同 cron 任务也不能留着——它已经等不到 fire
        cron, created = self.expired_pair()
        self.write_tasks([self.other_session_task(cron, created)])

        action, _ = qs.upsert_task(self.root, "my-session", cron, "新提示")

        self.assertEqual(action, "created")
        tasks = self.read_tasks()
        self.assertEqual(len(tasks), 1)
        self.assertNotEqual(tasks[0].get("id"), "dead1234")


class WithdrawExpiredTasksTest(unittest.TestCase):
    """额度恢复后，撤掉到期的滞留任务。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="quota-sentinel-test-")
        self.root = os.path.join(self.tmp, "proj")
        self.path = os.path.join(self.root, ".claude", "scheduled_tasks.json")
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def write_tasks(self, tasks):
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump({"tasks": tasks}, fh)

    def read_tasks(self):
        with open(self.path, "r", encoding="utf-8") as fh:
            return json.load(fh)["tasks"]

    def test_expired_removed_and_live_kept(self):
        # 到期任务：createdAt 在三天前，cron 指向当天 04:00（已过去）
        created = datetime.now().replace(hour=3, minute=0, second=0, microsecond=0) \
            - timedelta(days=3)
        target = created.replace(hour=4)
        expired = {"id": "old1", "cron": "%d %d %d %d *" % (target.minute, target.hour,
                                                           target.day, target.month),
                   "prompt": "p", "createdAt": int(created.timestamp() * 1000),
                   "createdInProject": self.root,
                   "plugin": qs.PLUGIN_NAME, "createdBySessionId": "old-session"}
        live = {"id": "new1", "cron": qs.build_cron(int(time.time() * 1000) + 3600_000)[0],
                "prompt": "p", "createdAt": int(time.time() * 1000),
                "createdInProject": self.root, "plugin": qs.PLUGIN_NAME,
                "createdBySessionId": "old-session"}
        self.write_tasks([expired, live])

        removed = qs.withdraw_expired_tasks(self.root, "my-session")

        self.assertEqual(removed, 1)
        ids = [t.get("id") for t in self.read_tasks()]
        self.assertEqual(ids, ["new1"])

    def test_other_plugin_tasks_untouched(self):
        other = {"id": "aaaa", "cron": qs.build_cron(int(time.time() * 1000) - 3600_000)[0],
                 "prompt": "别人的", "createdAt": int(time.time() * 1000) - 86400_000,
                 "createdInProject": self.root, "plugin": "other@other"}
        self.write_tasks([other])

        removed = qs.withdraw_expired_tasks(self.root, "my-session")

        self.assertEqual(removed, 0)
        self.assertEqual(len(self.read_tasks()), 1)


class RecentRateTest(unittest.TestCase):
    """近期速率：长跑之后只看最近这一段，别把突发消耗摊平。"""

    def test_burst_in_last_minutes_not_diluted(self):
        # 两小时里前一段没消耗，最后五分钟烧掉 40%：
        # 全程平均是 0.33 %/分钟（会误判成「不会耗尽」），近期速率是 8 %/分钟。
        now = 120 * MINUTE
        samples = [sample(0, 100.0)]
        samples += [sample((114 + i) * MINUTE, 100.0) for i in range(3)]
        samples += [sample((117 + i) * MINUTE, 60.0) for i in range(4)]
        rate, basis = qs.consumption_rate(samples, now)
        self.assertAlmostEqual(rate, 8.0, places=6)
        self.assertIn("近期速率", basis)

    def test_idle_recent_window_reports_zero(self):
        # 最近五分钟没消耗：这段时间不会再耗尽，别退回全程平均去吓唬人
        now = 120 * MINUTE
        samples = [sample(0, 100.0), sample(100 * MINUTE, 60.0)]
        samples += [sample((114 + i) * MINUTE, 60.0) for i in range(7)]
        rate, basis = qs.consumption_rate(samples, now)
        self.assertEqual(rate, 0.0)
        self.assertIn("近期速率", basis)

    def test_falls_back_to_whole_series_when_recent_too_short(self):
        # 采样都是很久以前的（后台刷新进程死了一段时间）：退回全程实测速率
        now = 300 * MINUTE
        samples = [sample(0, 100.0), sample(60 * MINUTE, 70.0)]
        rate, basis = qs.consumption_rate(samples, now)
        self.assertAlmostEqual(rate, 0.5, places=6)
        self.assertIn("实测速率", basis)


class SessionStateTest(unittest.TestCase):
    """每会话一份的状态，以及「owner 还活着」的判定。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="quota-sentinel-session-")
        self.root = os.path.join(self.tmp, "proj")
        os.makedirs(os.path.join(self.root, ".claude"), exist_ok=True)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.env_backup = dict(os.environ)
        os.environ["QUOTA_SENTINEL_DATA_DIR"] = os.path.join(self.tmp, "data")
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        os.environ.clear()
        os.environ.update(self.env_backup)

    def test_sessions_do_not_overwrite_each_other(self):
        # 两个会话各写各的：后写的不能把先写的抹掉
        qs.write_session_state(self.root, "sess-a", {"task": {"id": "aaa", "cron": "x"}})
        qs.write_session_state(self.root, "sess-b", {"task": {"id": "bbb", "cron": "y"}})
        self.assertEqual(qs.read_session_state(self.root, "sess-a")["task"]["id"], "aaa")
        self.assertEqual(qs.read_session_state(self.root, "sess-b")["task"]["id"], "bbb")

    def test_live_owner_without_lease_keys_is_not_taken_over(self):
        # 租约键没了，但 owner 会话还活着（它自己记着主进程号）→ 不能抢它的任务
        qs.write_session_state(self.root, "live-session",
                               {"pid": os.getpid(), "started": qs._proc_start_of(os.getpid())})
        task = {"createdBySessionId": "live-session", "createdInProject": self.root,
                "createdAt": int((time.time() - 3600) * 1000)}
        self.assertTrue(qs.owner_session_alive(task, int(time.time() * 1000), self.root))

    def test_dead_owner_without_lease_keys_is_taken_over(self):
        # 租约键没了，owner 会话也没了：超过 ORPHAN_TASK_MS 就按死了处理
        qs.write_session_state(self.root, "dead-session", {"pid": 999999, "started": "x"})
        task = {"createdBySessionId": "dead-session", "createdInProject": self.root,
                "createdAt": int((time.time() - 3600) * 1000)}
        self.assertFalse(qs.owner_session_alive(task, int(time.time() * 1000), self.root))

    def test_dead_owner_with_fresh_task_is_still_dead(self):
        # 会话自己记着的进程号已经没了：就算任务刚登记不到五分钟，也按死了处理。
        # 以前这里会退回时间阈值说「还活着」，死会话的任务就没人接，提醒丢了。
        qs.write_session_state(self.root, "dead-session", {"pid": 999999, "started": "x"})
        task = {"createdBySessionId": "dead-session", "createdInProject": self.root,
                "createdAt": int(time.time() * 1000)}
        self.assertFalse(qs.owner_session_alive(task, int(time.time() * 1000), self.root))

    def test_owner_without_state_falls_back_to_age(self):
        # 会话没留状态（判不出来）：退回时间阈值，刚登记的当活着
        task = {"createdBySessionId": "unknown-session", "createdInProject": self.root,
                "createdAt": int(time.time() * 1000)}
        self.assertTrue(qs.owner_session_alive(task, int(time.time() * 1000), self.root))
        old = {"createdBySessionId": "unknown-session", "createdInProject": self.root,
               "createdAt": int((time.time() - 3600) * 1000)}
        self.assertFalse(qs.owner_session_alive(old, int(time.time() * 1000), self.root))

    def test_fresh_task_without_lease_keys_kept(self):
        # 刚写进去还没被认领：留着
        task = {"createdBySessionId": "someone", "createdInProject": self.root,
                "createdAt": int(time.time() * 1000)}
        self.assertTrue(qs.owner_session_alive(task, int(time.time() * 1000), self.root))

    def test_live_session_pids(self):
        qs.write_session_state(self.root, "sess-live",
                               {"pid": os.getpid(), "started": qs._proc_start_of(os.getpid())})
        self.assertIn(os.getpid(), qs.live_session_pids())


WORKER_SRC = r'''
import json, sys, time
sys.path.insert(0, sys.argv[1])
import quota_sentinel as q
root, sid, cron, gate = sys.argv[2], sys.argv[3], sys.argv[4], float(sys.argv[5])
while time.time() < gate:
    time.sleep(0.002)
action, tid = q.upsert_task(root, sid, cron, "并发用的提示")
print(json.dumps(tid))
'''


class ConcurrentUpsertTest(unittest.TestCase):
    """多个会话同时登记：不能互相覆盖掉对方的条目。"""

    def test_concurrent_upsert_keeps_one_task(self):
        tmp = tempfile.mkdtemp(prefix="quota-sentinel-race-")
        self.addCleanup(shutil.rmtree, tmp, True)
        root = os.path.join(tmp, "proj")
        os.makedirs(os.path.join(root, ".claude"), exist_ok=True)
        path = os.path.join(root, ".claude", "scheduled_tasks.json")
        cron = qs.build_cron(int((time.time() + 3600) * 1000))[0]
        gate = time.time() + 1.0
        env = dict(os.environ)
        env["QUOTA_SENTINEL_DATA_DIR"] = os.path.join(tmp, "data")
        procs = []
        for i in range(6):
            procs.append(subprocess.Popen(
                [sys.executable, "-c", WORKER_SRC, HERE, root, "sess-%d" % i, cron, str(gate)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env))
        ids = set()
        for p in procs:
            out, err = p.communicate()
            if out.strip():
                ids.add(json.loads(out.strip().splitlines()[-1]))
        self.assertEqual(len(ids), 1,
                         "并发登记时各进程拿到的任务 id 不一致：%s（%s）" % (ids, err[-300:]))
        with open(path, "r", encoding="utf-8") as fh:
            tasks = json.load(fh).get("tasks") or []
        self.assertEqual(len(tasks), 1, "任务文件里应该只剩一条，实际 %d 条" % len(tasks))


class HookMainTest(unittest.TestCase):
    """hook 入口：节流怎么算、接管之后记不记、额度恢复了撤不撤。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="quota-sentinel-hook-")
        self.root = os.path.join(self.tmp, "proj")
        os.makedirs(os.path.join(self.root, ".claude"), exist_ok=True)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.env_backup = dict(os.environ)
        os.environ["QUOTA_SENTINEL_DATA_DIR"] = os.path.join(self.tmp, "data")
        os.environ["QUOTA_SENTINEL_SNAPSHOT_PATH"] = os.path.join(self.tmp, "snapshot.json")
        os.environ["QUOTA_SENTINEL_NO_REFRERHER"] = "1"
        self.addCleanup(self._restore_env)
        self.quota_backup = qs.query_quota
        self.addCleanup(self._restore_quota)

    def _restore_env(self):
        os.environ.clear()
        os.environ.update(self.env_backup)

    def _restore_quota(self):
        qs.query_quota = self.quota_backup

    def fake_quota(self, remaining=5.0, reset_at=None, error=None,
                   weekly_remaining=80.0, weekly_exhausted=False,
                   weekly_reset_at=None):
        def _query(env):
            if error:
                return None, None, error
            reset = reset_at if reset_at is not None else int((time.time() + 3600) * 1000)
            weekly_reset = weekly_reset_at if weekly_reset_at is not None \
                else int((time.time() + 3 * 86400) * 1000)
            return ({"provider": "minimax", "label": "测试套餐",
                     "remaining_percent": remaining,
                     "exhausted": remaining <= 0,
                     "reset_at": reset,
                     "window_start": int((time.time() - 3600) * 1000),
                     "weekly_remaining_percent": weekly_remaining,
                     "weekly_reset_at": weekly_reset,
                     "weekly_exhausted": weekly_exhausted}, "minimax", None)
        return _query

    def run_hook(self, event, session_id, quota=None):
        flag = {"SessionStart": "--session-start",
                "UserPromptSubmit": "--prompt-submit",
                "Stop": "--stop"}[event]
        payload = {"hook_event_name": event, "session_id": session_id, "cwd": self.root}
        argv, stdin = sys.argv, sys.stdin
        out, err = io.StringIO(), io.StringIO()
        try:
            sys.argv = ["quota_sentinel.py", flag]
            sys.stdin = io.StringIO(json.dumps(payload))
            qs.query_quota = quota or self.fake_quota()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                qs.main()
        finally:
            sys.argv, sys.stdin = argv, stdin
        return out.getvalue(), err.getvalue()

    def session_state(self, session_id):
        return qs.read_session_state(self.root, session_id)

    def write_tasks(self, tasks):
        path = os.path.join(self.root, ".claude", "scheduled_tasks.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"tasks": tasks}, fh)

    def read_tasks(self):
        path = os.path.join(self.root, ".claude", "scheduled_tasks.json")
        try:
            with open(path, "r", encoding="utf-8") as fh:
                return json.load(fh).get("tasks") or []
        except Exception:
            return []

    def dead_task(self, cron, session_id="dead-session"):
        return {"id": "dead1234", "cron": cron, "prompt": "旧提示",
                "createdAt": int((time.time() - 600) * 1000),
                "createdInProject": self.root, "plugin": qs.PLUGIN_NAME,
                "createdBySessionId": session_id,
                "createdByPid": 99999, "createdByProcStart": "Sat Dec 19 13:12:28 2026"}

    def test_stop_checks_even_right_after_session_start(self):
        # 会话开始后的 30 分钟里 Stop 也要查：
        # 以前节流键全机一份，SessionStart 刚写上，Stop 就被挡掉了。
        self.run_hook("SessionStart", "sess-1")
        self.run_hook("Stop", "sess-1")
        checks = self.session_state("sess-1").get("checks") or {}
        self.assertIn("SessionStart", checks)
        self.assertIn("Stop", checks)

    def test_quota_error_does_not_silence_next_check(self):
        # 接口失败只挡一分钟，不该换来半小时静默
        self.run_hook("SessionStart", "sess-1", quota=self.fake_quota(error="接口挂了"))
        # 失败之后的这一分钟内，Stop 先不查（别去捶一个挂掉的接口）
        self.run_hook("Stop", "sess-1")
        checks = self.session_state("sess-1").get("checks") or {}
        self.assertNotIn("Stop", checks)
        # 失败时间挪到一分钟前，Stop 就该照常查了
        state = self.session_state("sess-1")
        state["error_at"] = time.time() - 120
        qs.write_session_state(self.root, "sess-1", state)
        self.run_hook("Stop", "sess-1")
        checks = self.session_state("sess-1").get("checks") or {}
        self.assertIn("Stop", checks)

    def test_takeover_is_recorded_for_new_owner(self):
        # 接管之后 owner 已经换成当前会话，这条任务要记下来，
        # 不然额度恢复时撤不掉，用户会在额度早就好了之后还被提醒一次。
        reset_at = int((time.time() + 3600) * 1000)
        cron = qs.build_cron(reset_at)[0]
        self.write_tasks([self.dead_task(cron)])

        self.run_hook("SessionStart", "sess-1", quota=self.fake_quota(reset_at=reset_at))

        self.assertEqual((self.session_state("sess-1").get("task") or {}).get("id"), "dead1234")
        self.assertEqual(self.read_tasks()[0].get("createdBySessionId"), "sess-1")

    def test_reusing_other_live_session_task_is_not_recorded(self):
        # 沿用别的活会话那条任务时不能记成自己的：
        # 记了的话额度一恢复，本会话的 Stop 会把对方还在等的提醒撤掉。
        reset_at = int((time.time() + 3600) * 1000)
        cron = qs.build_cron(reset_at)[0]
        task = self.dead_task(cron)
        task["createdByPid"] = os.getpid()
        self.write_tasks([task])

        self.run_hook("SessionStart", "sess-2", quota=self.fake_quota(reset_at=reset_at))

        self.assertIsNone(self.session_state("sess-2").get("task"))
        self.assertEqual(self.read_tasks()[0].get("createdBySessionId"), "dead-session")

    def test_quota_recovered_withdraws_task_of_dead_session(self):
        # 额度恢复了，别的死会话留下的提醒也一并撤掉——它没人认领也没人撤
        reset_at = int((time.time() + 3600) * 1000)
        cron = qs.build_cron(reset_at)[0]
        self.write_tasks([self.dead_task(cron)])

        self.run_hook("SessionStart", "sess-3",
                      quota=self.fake_quota(remaining=90.0, reset_at=reset_at))

        self.assertEqual(self.read_tasks(), [])

    def test_lead_too_short_tells_user_when_it_recovers(self):
        # 恢复就在眼前，登不上任务也无所谓，但要把「还有多久恢复」告诉用户
        reset_at = int((time.time() + 60) * 1000)
        out, _ = self.run_hook("SessionStart", "sess-4",
                               quota=self.fake_quota(reset_at=reset_at))
        self.assertIn("秒后恢复", out)

    def test_stop_registers_task_when_quota_dropped_mid_session(self):
        # workflow 跑到一半额度见底：Stop 也要把提醒登记上。
        # 这一场的调度器接不住（它只在会话启动时接管），但下一场会话会接过来。
        reset_at = int((time.time() + 3600) * 1000)
        out, _ = self.run_hook("Stop", "sess-9",
                               quota=self.fake_quota(reset_at=reset_at))
        tasks = self.read_tasks()
        self.assertEqual(len(tasks), 1, "Stop 之后任务文件里应该有提醒：%s" % tasks)
        self.assertEqual(tasks[0].get("createdBySessionId"), "sess-9")
        self.assertIn("已登记定时任务", out)

    def test_weekly_bucket_low_registers_task(self):
        # 周桶快用完也要登记提醒：周额度用完的话，用户会被拒到周窗口重置，
        # 最长好几天——光盯着 5 小时那个桶会以为一切正常。
        weekly_reset = int((time.time() + 3 * 86400) * 1000)
        out, _ = self.run_hook(
            "SessionStart", "sess-w1",
            quota=self.fake_quota(remaining=90.0, weekly_remaining=8.0,
                                  weekly_reset_at=weekly_reset))
        tasks = self.read_tasks()
        self.assertEqual(len(tasks), 1, "周桶快用完却没有登记提醒：%s" % tasks)
        # 登记的是周窗口的重置时刻，不是 5 小时那个
        self.assertEqual(tasks[0].get("cron"), qs.build_cron(weekly_reset)[0])
        self.assertIn("一周 限额接近耗尽", out)

    def test_weekly_bucket_exhausted_registers_task(self):
        weekly_reset = int((time.time() + 3 * 86400) * 1000)
        self.run_hook(
            "SessionStart", "sess-w2",
            quota=self.fake_quota(remaining=90.0, weekly_remaining=0.0,
                                  weekly_exhausted=True,
                                  weekly_reset_at=weekly_reset))
        tasks = self.read_tasks()
        self.assertEqual(len(tasks), 1, "周额度已耗尽却没有登记提醒：%s" % tasks)
        self.assertEqual(tasks[0].get("cron"), qs.build_cron(weekly_reset)[0])

    def test_both_buckets_healthy_registers_nothing(self):
        out, _ = self.run_hook(
            "SessionStart", "sess-w3",
            quota=self.fake_quota(remaining=90.0, weekly_remaining=80.0))
        self.assertEqual(self.read_tasks(), [])
        self.assertNotIn("限额接近耗尽", out)


class UpstreamLockTest(unittest.TestCase):
    """跟 Claude Code 抢任务文件时的两条规矩。

    Claude Code 自己写任务文件时持有 .claude/scheduled_tasks.lock，
    我们撞上了只能等；等的时候不能把它刚写进去的条目抹掉。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="quota-sentinel-lock-")
        self.root = os.path.join(self.tmp, "proj")
        self.path = os.path.join(self.root, ".claude", "scheduled_tasks.json")
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.lock_backup = qs.lock_is_held
        self.wait_backup = qs.LOCK_WAIT_SECONDS
        self.addCleanup(self._restore)

    def _restore(self):
        qs.lock_is_held = self.lock_backup
        qs.LOCK_WAIT_SECONDS = self.wait_backup

    def write_tasks(self, tasks):
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump({"tasks": tasks}, fh)

    def read_tasks(self):
        with open(self.path, "r", encoding="utf-8") as fh:
            return json.load(fh)["tasks"]

    def test_other_plugin_task_survives_upstream_write(self):
        # 模拟：上游在我们读完文件之后才把它的任务写进去。
        # 我们这一写是整份覆盖，写回去就把上游那条抹掉了——
        # 所以写之前要再看一眼上游的锁，占着就重读一遍再来。
        calls = {"n": 0}
        upstream_task = {"id": "bbbb", "cron": "1 1 1 1 *", "prompt": "上游写的",
                         "createdAt": int(time.time() * 1000), "plugin": "other@other",
                         "createdInProject": self.root}

        def fake_lock(path):
            calls["n"] += 1
            if calls["n"] == 2:  # 写之前那次检查：上游正在写
                self.write_tasks(self.read_tasks() + [upstream_task])
                return True
            return False

        qs.lock_is_held = fake_lock
        cron = qs.build_cron(int((time.time() + 3600) * 1000))[0]
        other = {"id": "aaaa", "cron": cron, "prompt": "别人的",
                 "createdAt": int(time.time() * 1000), "plugin": "other@other",
                 "createdInProject": self.root}
        self.write_tasks([other])

        action, _ = qs.upsert_task(self.root, "my-session", cron, "新提示")

        self.assertEqual(action, "created")
        ids = sorted(t.get("id") for t in self.read_tasks())
        self.assertIn("aaaa", ids, "原来那条被抹掉了：%s" % ids)
        self.assertIn("bbbb", ids, "上游刚写进去的那条被抹掉了：%s" % ids)

    def test_gives_up_and_reports_when_upstream_keeps_lock(self):
        # 上游一直持着锁：不能无限等，等不到就放弃并告诉用户提醒没登记上。
        qs.LOCK_WAIT_SECONDS = 0.3
        qs.lock_is_held = lambda path: True
        cron = qs.build_cron(int((time.time() + 3600) * 1000))[0]

        action, task_id = qs.upsert_task(self.root, "my-session", cron, "新提示")

        self.assertEqual(action, "failed")
        self.assertIsNone(task_id)


class PluginLockTest(unittest.TestCase):
    """插件自己的锁。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="quota-sentinel-plock-")
        self.root = os.path.join(self.tmp, "proj")
        os.makedirs(os.path.join(self.root, ".claude"), exist_ok=True)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_lock_has_pid_the_moment_it_appears(self):
        # 锁文件一建出来就该带着 pid。用 O_EXCL 建空文件再写 pid 中间有个空窗，
        # 那个窗口里另一个进程读到空文件会以为持锁者已死，把活着的锁删掉。
        path = os.path.join(self.root, ".claude", "scheduled_tasks.json")
        lock = qs._acquire_plugin_lock(path)
        self.assertIsNotNone(lock)
        self.addCleanup(qs._release_plugin_lock, lock)
        with open(lock, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read().strip(), str(os.getpid()))

    def test_second_acquire_fails_while_lock_held(self):
        path = os.path.join(self.root, ".claude", "scheduled_tasks.json")
        lock = qs._acquire_plugin_lock(path)
        self.assertIsNotNone(lock)
        self.addCleanup(qs._release_plugin_lock, lock)
        self.assertIsNone(qs._acquire_plugin_lock(path, timeout=0.2))


class RunLockTest(unittest.TestCase):
    """后台刷新进程的运行锁。

    几个会话同时启动时都去拉刷新进程，锁要能挡住多余的。锁文件一建出来就该
    带着 pid：空文件的那一瞬，另一个进程会以为持锁者已死，把锁删了自己拿一份，
    结果好几个刷新进程一起跑，抢同一个快照。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="quota-sentinel-runlock-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.lock = os.path.join(self.tmp, "refresher.pid.run")

    def test_lock_has_pid_the_moment_it_appears(self):
        self.assertTrue(qs._acquire_run_lock(self.lock))
        with open(self.lock, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read().strip(), str(os.getpid()))

    def test_second_acquire_fails_while_lock_held(self):
        self.assertTrue(qs._acquire_run_lock(self.lock))
        self.assertFalse(qs._acquire_run_lock(self.lock))

    def test_stale_lock_is_reclaimed(self):
        # 持锁的进程没了（被强杀留下的残留），锁要能被下一个进程接手
        with open(self.lock, "w", encoding="utf-8") as fh:
            fh.write("999999")
        self.assertTrue(qs._acquire_run_lock(self.lock))


class DecisionLogTest(unittest.TestCase):
    """判定日志：每次 hook 都留一条，事后查「为什么没登记」用。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="quota-sentinel-dec-")
        self.root = os.path.join(self.tmp, "proj")
        os.makedirs(os.path.join(self.root, ".claude"), exist_ok=True)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.env_backup = dict(os.environ)
        os.environ["QUOTA_SENTINEL_DATA_DIR"] = os.path.join(self.tmp, "data")
        os.environ["QUOTA_SENTINEL_SNAPSHOT_PATH"] = os.path.join(self.tmp, "snapshot.json")
        os.environ["QUOTA_SENTINEL_NO_REFRESHER"] = "1"
        self.addCleanup(self._restore_env)
        self.quota_backup = qs.query_quota
        self.addCleanup(self._restore_quota)

    def _restore_env(self):
        os.environ.clear()
        os.environ.update(self.env_backup)

    def _restore_quota(self):
        qs.query_quota = self.quota_backup

    def fake_quota(self, remaining=5.0, reset_at=None):
        def _query(env):
            reset = reset_at if reset_at is not None else int((time.time() + 3600) * 1000)
            return ({"provider": "minimax", "label": "测试套餐",
                     "remaining_percent": remaining, "exhausted": remaining <= 0,
                     "reset_at": reset,
                     "window_start": int((time.time() - 3600) * 1000),
                     "weekly_remaining_percent": 80.0,
                     "weekly_reset_at": int((time.time() + 3 * 86400) * 1000),
                     "weekly_exhausted": False}, "minimax", None)
        return _query

    def run_hook(self, event, session_id, quota=None):
        flag = {"SessionStart": "--session-start",
                "UserPromptSubmit": "--prompt-submit",
                "Stop": "--stop"}[event]
        payload = {"hook_event_name": event, "session_id": session_id, "cwd": self.root}
        argv, stdin = sys.argv, sys.stdin
        out, err = io.StringIO(), io.StringIO()
        try:
            sys.argv = ["quota_sentinel.py", flag]
            sys.stdin = io.StringIO(json.dumps(payload))
            qs.query_quota = quota or self.fake_quota()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                qs.main()
        finally:
            sys.argv, sys.stdin = argv, stdin
        return out.getvalue(), err.getvalue()

    def test_records_even_when_quota_is_fine(self):
        # 额度充足时也要记一条——「为什么这次没登记提醒」是最常问的问题
        self.run_hook("SessionStart", "sess-d1", quota=self.fake_quota(remaining=90.0))
        rows = qs.read_decisions()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row.get("event"), "SessionStart")
        self.assertEqual(row.get("session"), "sess-d1")
        self.assertEqual(row.get("action"), "额度充足，没登记提醒")
        self.assertEqual(row.get("quota", {}).get("five_hour_remaining"), 90.0)
        self.assertIn("rate", row)
        self.assertIn("prediction", row)
        self.assertEqual(row.get("project"), self.root)

    def test_records_when_task_registered(self):
        reset_at = int((time.time() + 3600) * 1000)
        self.run_hook("SessionStart", "sess-d2",
                      quota=self.fake_quota(remaining=5.0, reset_at=reset_at))
        row = qs.read_decisions()[-1]
        self.assertEqual(row.get("action"), "登记提醒")
        self.assertTrue(row.get("task", {}).get("id"))
        self.assertEqual(row.get("task", {}).get("cron"), qs.build_cron(reset_at)[0])

    def test_records_throttled_skip(self):
        # 被节流挡掉的那次也要有记录：省得查半天不知道它为什么没说话。
        # 节流按事件分开，所以要连着两次 Stop，第二次才会被挡。
        self.run_hook("Stop", "sess-d3")
        self.run_hook("Stop", "sess-d3")
        rows = qs.read_decisions()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1].get("action"), "跳过（节流）")
        self.assertIn("note", rows[1])

    def test_decisions_command_filters_by_session(self):
        self.run_hook("SessionStart", "sess-aaaa", quota=self.fake_quota(remaining=90.0))
        self.run_hook("SessionStart", "sess-bbbb", quota=self.fake_quota(remaining=90.0))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            qs.decisions_command(["--decisions", "--session", "sess-aaaa"])
        text = buf.getvalue()
        self.assertIn("sess=sess-aaa", text)
        self.assertNotIn("sess=sess-bbb", text)

    def test_log_rotates_when_too_big(self):
        backup = qs.DECISION_LOG_MAX_BYTES
        qs.DECISION_LOG_MAX_BYTES = 200
        try:
            for i in range(6):
                self.run_hook("SessionStart", "sess-r%d" % i,
                              quota=self.fake_quota(remaining=90.0))
        finally:
            qs.DECISION_LOG_MAX_BYTES = backup
        rotated = qs.decision_log_path() + ".1"
        self.assertTrue(os.path.exists(rotated), "日志超限该转存一份")
        self.assertLessEqual(os.path.getsize(qs.decision_log_path()),
                             backup + 400)

    def test_formatted_line_has_the_key_facts(self):
        self.run_hook("SessionStart", "sess-f1", quota=self.fake_quota(remaining=90.0))
        line = qs._fmt_decision(qs.read_decisions()[-1])
        self.assertIn("SessionStart", line)
        self.assertIn("5h=90", line)
        self.assertIn("动作=", line)
        self.assertIn("速率=", line)


class ResumedSessionTest(unittest.TestCase):
    """会话被恢复过之后的两种判定。

    恢复会起一个新进程，任务上记的那个租约进程号就过期了——
    光看它会把活着的会话当成死的，提醒就被当成孤儿撤掉了。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="quota-sentinel-resumed-")
        self.root = os.path.join(self.tmp, "proj")
        os.makedirs(os.path.join(self.root, ".claude"), exist_ok=True)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.env_backup = dict(os.environ)
        os.environ["QUOTA_SENTINEL_DATA_DIR"] = os.path.join(self.tmp, "data")
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        os.environ.clear()
        os.environ.update(self.env_backup)

    def task(self, pid, session_id):
        return {"id": "t1", "cron": "59 23 31 12 *", "prompt": "旧提示",
                "createdAt": int((time.time() - 600) * 1000),
                "createdInProject": self.root, "plugin": qs.PLUGIN_NAME,
                "createdBySessionId": session_id,
                "createdByPid": pid, "createdByProcStart": "Sat Dec 19 13:12:28 2026"}

    def test_live_session_with_stale_lease_is_not_dead(self):
        # 任务上的租约进程号没了，但会话自己记着的最新进程号还在 → 会话活着
        qs.write_session_state(self.root, "sess-live",
                               {"pid": os.getpid(), "started": qs._proc_start_of(os.getpid())})
        task = self.task(999999, "sess-live")
        self.assertTrue(qs.owner_session_alive(task, int(time.time() * 1000), self.root))

    def test_dead_session_with_stale_lease_is_dead(self):
        # 会话自己记着的进程号也没了 → 确实死了
        qs.write_session_state(self.root, "sess-dead", {"pid": 999998, "started": "x"})
        task = self.task(999999, "sess-dead")
        self.assertFalse(qs.owner_session_alive(task, int(time.time() * 1000), self.root))


class RecoveryNoticeTest(unittest.TestCase):
    """额度恢复时，本会话自己要把「可以继续了」说出来。

    上游可能把提醒投给别的会话去，也可能先把它消费掉了——
    不能只指望上游把提示送到对的人手里。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="quota-sentinel-notice-")
        self.root = os.path.join(self.tmp, "proj")
        os.makedirs(os.path.join(self.root, ".claude"), exist_ok=True)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.env_backup = dict(os.environ)
        os.environ["QUOTA_SENTINEL_DATA_DIR"] = os.path.join(self.tmp, "data")
        os.environ["QUOTA_SENTINEL_SNAPSHOT_PATH"] = os.path.join(self.tmp, "snapshot.json")
        os.environ["QUOTA_SENTINEL_NO_REFRESHER"] = "1"
        self.addCleanup(self._restore_env)
        self.quota_backup = qs.query_quota
        self.addCleanup(self._restore_quota)

    def _restore_env(self):
        os.environ.clear()
        os.environ.update(self.env_backup)

    def _restore_quota(self):
        qs.query_quota = self.quota_backup

    def fake_quota(self, remaining):
        def _query(env):
            return ({"provider": "minimax", "label": "测试套餐",
                     "remaining_percent": remaining, "exhausted": remaining <= 0,
                     "reset_at": int((time.time() + 3600) * 1000),
                     "window_start": int((time.time() - 3600) * 1000),
                     "weekly_remaining_percent": 80.0,
                     "weekly_reset_at": int((time.time() + 3 * 86400) * 1000),
                     "weekly_exhausted": False}, "minimax", None)
        return _query

    def run_hook(self, event, session_id, quota):
        flag = {"SessionStart": "--session-start",
                "UserPromptSubmit": "--prompt-submit",
                "Stop": "--stop"}[event]
        payload = {"hook_event_name": event, "session_id": session_id, "cwd": self.root}
        argv, stdin = sys.argv, sys.stdin
        out, err = io.StringIO(), io.StringIO()
        try:
            sys.argv = ["quota_sentinel.py", flag]
            sys.stdin = io.StringIO(json.dumps(payload))
            qs.query_quota = quota
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                qs.main()
        finally:
            sys.argv, sys.stdin = argv, stdin
        return out.getvalue(), err.getvalue()

    def test_notice_when_task_was_taken_by_someone_else(self):
        reset_at = int((time.time() + 3600) * 1000)
        self.run_hook("SessionStart", "sess-n1", self.fake_quota(5.0))
        state = qs.read_session_state(self.root, "sess-n1")
        self.assertTrue(state.get("reminded_cron"), "登记了提醒就该记下来")
        # 上游把任务消费掉了（或者投给了别的会话）：文件里没了
        path = os.path.join(self.root, ".claude", "scheduled_tasks.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"tasks": []}, fh)
        # 额度恢复了：本会话要自己说一声
        out, _ = self.run_hook("UserPromptSubmit", "sess-n1", self.fake_quota(95.0))
        self.assertIn("你之前登记过一条", out)
        # 说完就清掉标记，不重复说
        self.assertFalse(qs.read_session_state(self.root, "sess-n1").get("reminded_cron"))
        out2, _ = self.run_hook("UserPromptSubmit", "sess-n1", self.fake_quota(95.0))
        self.assertNotIn("你之前登记过一条", out2)

    def test_no_notice_without_registered_reminder(self):
        # 没登记过提醒就别啰嗦
        out, _ = self.run_hook("UserPromptSubmit", "sess-n2", self.fake_quota(95.0))
        self.assertNotIn("可以继续之前中断的任务", out)


class CommandLineTest(unittest.TestCase):
    """命令行参数：打错的参数不能掉进 hook 分支。

    掉进去的后果不只是「没输出」：hook 分支会把 stdin 读空当成一次 SessionStart，
    于是写状态、记采样、起后台刷新进程、可能还登记一条定时任务。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="quota-sentinel-cli-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.data_dir = os.path.join(self.tmp, "data")
        self.env_backup = dict(os.environ)
        os.environ["QUOTA_SENTINEL_DATA_DIR"] = self.data_dir
        os.environ["QUOTA_SENTINEL_SNAPSHOT_PATH"] = os.path.join(self.tmp, "snapshot.json")
        os.environ["QUOTA_SENTINEL_NO_REFRESHER"] = "1"
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        os.environ.clear()
        os.environ.update(self.env_backup)

    def run_cli(self, argv, stdin=None):
        argv_backup, stdin_backup = sys.argv, sys.stdin
        out, err = io.StringIO(), io.StringIO()
        try:
            sys.argv = ["quota_sentinel.py"] + argv
            sys.stdin = stdin if stdin is not None else io.StringIO("")
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = qs.main()
        finally:
            sys.argv, sys.stdin = argv_backup, stdin_backup
        return code, out.getvalue(), err.getvalue()

    def data_files(self):
        if not os.path.isdir(self.data_dir):
            return []
        return sorted(os.listdir(self.data_dir))

    def test_help_prints_usage_without_reading_stdin(self):
        class ExplodingStdin(io.StringIO):
            def read(self, *args, **kwargs):
                raise AssertionError("读了 stdin：--help 不该等输入")

        code, out, err = self.run_cli(["--help"], ExplodingStdin())
        self.assertEqual(code, 0)
        self.assertIn("--check", out)
        self.assertIn("--decisions", out)
        self.assertEqual(err, "")
        self.assertEqual(self.data_files(), [], "查用法不该留下任何状态")

    def test_unknown_flag_is_rejected_instead_of_running_the_hook(self):
        code, out, err = self.run_cli(["--nope"])
        self.assertEqual(code, 2)
        self.assertIn("--nope", err)
        self.assertEqual(self.data_files(), [], "认不出的参数不该跑 hook")

    def test_version_prints_the_plugin_version(self):
        code, out, err = self.run_cli(["--version"])
        self.assertEqual(code, 0)
        self.assertIn(qs.PLUGIN_NAME, out)

    def test_known_flags_still_work(self):
        # 加了参数校验之后，别把正常用法挡在门外。
        for flag in ("--quota-only", "--statusline"):
            code, out, err = self.run_cli([flag])
            self.assertEqual(code, 0, "%s 被当成未知参数挡掉了" % flag)
        code, out, err = self.run_cli(["--decisions", "--limit", "5"])
        self.assertEqual(code, 0)

    def test_check_command_still_works(self):
        # /quota 命令的入口。query_quota 换成假的，不联网；cwd 挪到临时目录，
        # 免得它去列本仓库的定时任务。
        backup = qs.query_quota
        self.addCleanup(setattr, qs, "query_quota", backup)
        qs.query_quota = lambda env: (
            {"provider": "minimax", "label": "测试套餐",
             "remaining_percent": 42.0, "exhausted": False,
             "reset_at": int((time.time() + 3600) * 1000),
             "weekly_remaining_percent": 80.0,
             "weekly_reset_at": int((time.time() + 3 * 86400) * 1000)},
            "minimax", None)
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(self.tmp)
        code, out, err = self.run_cli(["--check"])
        self.assertEqual(code, 0)
        self.assertIn("测试套餐", out)

    def test_decisions_filters_still_work(self):
        code, out, err = self.run_cli(
            ["--decisions", "--session", "x", "--project", "y", "--minutes", "5", "--json"])
        self.assertEqual(code, 0)

    def test_every_flag_the_plugin_passes_itself_is_known(self):
        # 插件自己调用自己时用的参数必须都在 KNOWN_FLAGS 里。漏一个，那条调用
        # 就被参数校验打成「未知参数」而静默失效：/quota 命令、状态栏、后台刷新、
        # 三个 hook 入口、判定日志的过滤参数。参数直接从调用处扫出来，
        # 以后新增调用用了没登记的参数，这里会红。
        root = os.path.dirname(HERE)
        used = set()
        for rel in ("hooks/hooks.json", "commands/quota.md", "scripts/statusline.sh"):
            with open(os.path.join(root, rel), "r", encoding="utf-8") as fh:
                used.update(re.findall(r"--[a-z][a-z0-9-]*", fh.read()))
        used.update(re.findall(r'"(--[a-z][a-z0-9-]*)"', inspect.getsource(qs.start_refresher)))
        used.update(re.findall(r'arg == "(--[a-z][a-z0-9-]*)"', inspect.getsource(qs.decisions_command)))
        self.assertIn("--check", used, "没扫到 /quota 的入口参数，扫描写错了")
        self.assertIn("--refresh-loop", used, "没扫到后台刷新的参数，扫描写错了")
        self.assertIn("--minutes", used, "没扫到判定日志的过滤参数，扫描写错了")
        for flag in sorted(used):
            self.assertIn(flag, qs.KNOWN_FLAGS, "%s 被插件自己调用，却不在 KNOWN_FLAGS 里" % flag)

    def test_single_dash_typo_is_rejected_too(self):
        # 只认 --xxx 的话，-help 这种笔误还是会掉进 hook 分支跑一遍 SessionStart。
        code, out, err = self.run_cli(["-help"])
        self.assertEqual(code, 2)
        self.assertIn("-help", err)
        self.assertEqual(self.data_files(), [], "单个横线的笔误也不该跑 hook")

    def test_numeric_value_is_not_mistaken_for_a_flag(self):
        # --minutes -5 的值是 -5，不是选项。
        code, out, err = self.run_cli(["--decisions", "--minutes", "-5"])
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
