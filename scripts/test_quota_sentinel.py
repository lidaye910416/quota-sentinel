#!/usr/bin/env python3
"""quota-sentinel 的自检：消耗速率计算与耗尽预测。

纯 stdlib，不联网。跑法：python3 scripts/test_quota_sentinel.py
"""
import importlib.util
import json
import os
import shutil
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
