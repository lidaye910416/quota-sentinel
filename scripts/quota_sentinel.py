#!/usr/bin/env python3
"""quota-sentinel：读取当前大模型的 5 小时限额，预测它会不会耗尽，并在 Claude Code 定时任务队列里登记一次性提醒。

机制依据（2026-12-18/19 两轮复核 claude.exe v2.1.352，不是文档推断）：
- 定时任务落盘在 <projectRoot>/.claude/scheduled_tasks.json。
- **调度器只在会话启动时该文件里已有任务时才启动**（debug 日志：
  "[ScheduledTasks] scheduler start() — enabled=false, hasTasks=false" 对比 "hasTasks=true"）。
- **上游认领任务的条件**：createdBySessionId 等于当前活跃会话的 id。
  对照实验：等于当前会话 → 认领；不存在的 id → 不认领；另一个真实存在的会话 id → 也不认领。
  「租约已释放且项目匹配也能认领」这句没有对照实验支撑，代码里也不依赖它，别当依据。
- **hook 与调度器启动的先后顺序没有定论**——复核一测到 hook 先跑完，复核二测到调度器先起，
  取决于启动速度。所以链路不能建立在「本场会话接住自己写的任务」上：别的会话留下的未到期任务
  由下一场会话接管（改 createdBySessionId、去掉上游认领时写的租约键）。
  **只接管登记它的会话确实已经结束的那条**——判断依据是上游认领时写的租约进程号还在不在：
  进程还在说明那个会话活着，它自己的调度器会认领并投递，不抢；进程没了才接过来。
  没有租约进程号时（还没被认领，或者租约键被抹掉了）先查那个会话自己记下的主进程还在不在：
  还在就不抢——把活人当死人的误判会让两边对同一条任务各执一词，谁也发不出去。
  cron 变了就地改那条任务的 cron，不换任务：换 id 的新任务是会话运行中写进去的，
  调度器不认领，永远投递不了。
- 「createdByPid 一直是 null」是复核里的观察，不是定论（null 也可能只是还没被认领），
  复核一第 3 问未验证——代码里按「未验证的观察」标注，别当结论用。
- **子代理不触发 SessionStart / UserPromptSubmit / Stop**，只有 SubagentStop 会触发，
  而本插件没订阅它。所以 workflow 跑起来之后插件「听不见动静」：心跳会停，
  节流与判定都靠 hook 事件驱动。这决定了下面两条设计：
  - 后台刷新进程判断「还有会话在用」不能只看心跳，要看各会话状态文件里记的
    Claude Code 主进程号；只看心跳的话 workflow 跑过两小时它就误退出，
    状态栏的数字和消耗速率的采样一起断掉。
  - hook 侧的状态按会话分开存（sessions/<项目哈希>/<会话 id>.json），
    节流键按「事件 + 会话」计：全机共用一份的话，任意一场会话启动会让别的项目
    也闭嘴半小时。
- **一次性 claude -p 批处理不会排期**：调试日志里只有 scheduler start → acquired
  scheduler lock → released scheduler lock，没有 scheduled 那一行。交互式会话和
  长会话（--input-format stream-json，stdin 不关）才会排期并投递。
- **一次性任务过期后不补跑**（官方文档）：到点的时刻没有活着的会话，提醒就永远发不出来。
  判定过期一律按 cron 的到期时刻算，不按任务年龄算。
- 一次性任务用 5 段 cron 表达，one-shot 命中判定要求「月/日/时/分」四项同时精确匹配，
  因此统一写成 "分 时 日 月 *"，并避开分钟数为 30 的倍数（官方文档：只有 :00 和 :30
  这两个整点/半点会提前最多 90 秒，不是所有 30 的倍数）。
- 任务字段白名单：id / cron / prompt / createdAt 必填；可选 lastFiredAt / recurring /
  createdBySessionId / createdByPid / createdByProcStart / createdInProject / createdUnderSignIn /
  plugin / maxAgeMs。绝不写 createdUnderSignIn——写了会被判为「其他登录态」而永不执行。
  也不写 createdByPid / createdByProcStart——那是 Claude Code 认领时补的自己的凭据。
- plugin 字段必须满足「非空字符串、长度 ≤ 256、无控制字符」，否则整条任务被跳过。
"""

import hashlib
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta

PLUGIN_NAME = "quota-sentinel@quota-sentinel"
MARKER = "[quota-sentinel]"

# 命令行用法。hook 入口那几个是 Claude Code 调的，用户一般用不到。
USAGE = """\
用法：quota_sentinel.py [选项]

  --check              查一次额度并打印（5 小时窗口与一周窗口）
  --decisions          打印判定日志（可搭配 --limit/--session/--project/--minutes/--json）
  --statusline         打印状态栏用的配额串
  --quota-only         同 --statusline
  --refresh-loop       前台跑刷新循环（插件内部用）
  --session-start      SessionStart hook 入口
  --prompt-submit      UserPromptSubmit hook 入口
  --stop               Stop hook 入口
  -h, --help           打印这段用法
      --version        打印插件版本
"""

# 认识的参数。不在这里面的、长得像选项的参数一律当错处理：
# 掉进 hook 分支会把 stdin 读空、把判定当 SessionStart 跑一遍，
# 顺带写状态、记采样、登记定时任务——一个打错的参数不该有这些副作用。
KNOWN_FLAGS = frozenset({
    "--check", "--decisions", "--statusline", "--quota-only", "--refresh-loop",
    "--session-start", "--prompt-submit", "--stop",
    "--limit", "--session", "--project", "--minutes", "--json",
    "-h", "--help", "--version",
})


def _looks_like_flag(arg):
    """这个参数是不是「用户想写选项」：以 - 开头，又不是数字。

    只认 --xxx 的话，-help 这种单个横线的笔误还是会掉进 hook 分支，
    照样跑一遍 SessionStart。数字要放行：--minutes -5 的值是 -5，不是选项。
    """
    if not arg.startswith("-") or arg == "-":
        return False
    try:
        float(arg)
        return False
    except ValueError:
        return True

DEFAULT_THRESHOLD_PERCENT = 20.0  # 5 小时桶剩余百分比 ≤ 该值即判定「快到期」
DEFAULT_MIN_LEAD_SECONDS = 180  # 距恢复时刻不足该秒数则本轮不登记
DEFAULT_RECHECK_INTERVAL = 1800  # hook 复查节流间隔（秒）
ERROR_RETRY_INTERVAL = 60  # 配额接口失败后的重试间隔（秒）。一次接口抖动不该换来半小时静默。
SESSION_STATE_MAX_AGE_DAYS = 7  # 会话状态文件保留多久（天）
LOCK_WAIT_SECONDS = 10.0  # 等 Claude Code 放任务文件的锁，最多等多久（秒）
LOCK_STALE_SECONDS = 30.0  # 上游的锁多久没更新就当残留（秒）
DECISION_LOG_MAX_BYTES = 2 * 1024 * 1024  # 判定日志超过这个大小就转存（字节）
DEFAULT_REFRESH_INTERVAL = 60  # 后台刷新循环间隔（秒）。与状态栏的 refreshInterval 对齐：
# 间隔越短，各 session 读到同一份快照的机会越大（读到不同快照就会显示差几个百分点）
DEFAULT_REFRESH_IDLE_TIMEOUT = 7200  # 后台刷新进程空闲退出阈值（秒）
CRON_EXPIRE_GRACE_MS = 5 * 60 * 1000  # cron 命中后上游才投递，可能晚 60–90 秒，
#                                       到期判定留五分钟宽限，免得把正在到点的任务当成死条目删掉
ORPHAN_TASK_MS = 5 * 60 * 1000  # 还没被上游认领过（没有租约进程号）的任务，存在超过
#                                  这这么久就当它的会话已经死了。owner 活着却一直没被认领
#                                  最多也就几秒（调度器一起来就认领），所以这个阈值取几分钟是安全的
HTTP_TIMEOUT = 8

# 采样序列
MAX_SAMPLES = 240  # 采样序列上限（条）。按 60 秒一条算，够覆盖 4 小时。
MIN_RATE_SPAN_SECONDS = 300  # 算速率所需的最短采样跨度（秒）。
# 额度按请求量扣，不连续消耗：20 秒间隔的两次采样可能都是 0 消耗，
# 跨度太短算出来的速率是噪声，会把「不会耗尽」误判成「会耗尽」。
SAMPLE_SPAN_MS = 3600 * 1000  # 采样序列只保留同一窗口内的（1 小时足够覆盖 5 小时窗口的判定）
RECENT_RATE_SPAN_SECONDS = 300  # 算「近期速率」的窗口（秒）。
# 速率只取全程平均会把长跑的消耗摊平：workflow 跑两小时、最后十分钟烧掉四成额度，
# 全程平均算出来是「不会耗尽」，实际一刻钟就见底。只看最近这一段才看得出突发消耗。
# 窗口再长就又摊平了：实测十分钟窗口里前几分钟不消耗、后面几分钟猛烧，算出来的
# 还是平均值，比真值差一倍。
RECENT_MIN_SPAN_SECONDS = 180  # 近期速率最少要跨多久（秒）。
# 比全程实测要求的 5 分钟松一点：窗口只有 5 分钟，采样又是 60 秒一条，
# 窗口里的样本通常只跨得到 4 分钟左右，卡在 5 分钟上会让这一路常年用不上。


# --------------------------------------------------------------------------- 配置与状态


def load_settings():
    """合并 settings.json 的 env 段：进程环境变量优先，其次 ~/.claude/settings.json。"""
    env = dict(os.environ)
    settings_path = os.path.join(os.path.expanduser("~"), ".claude", "settings.json")
    try:
        with open(settings_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        data = {}
    file_env = data.get("env") or {}
    for key, value in file_env.items():
        env.setdefault(key, value)
    return env


def plugin_data_dir():
    """插件数据目录：状态文件、心跳、pid、快照都放这里。

    固定路径，不跟 CLAUDE_PLUGIN_DATA 走。原因有两个：
    - 快照要靠配置里的字面路径被 claude-hud 读到，那个路径不带市场名；
    - 手动跑 --check / statusline 时环境里没有 CLAUDE_PLUGIN_DATA，
      跟着它走会写到另一个目录，读不到 hook 写的状态。

    QUOTA_SENTINEL_DATA_DIR 只给自检用：测试不能在用户真实的数据目录里写东西。
    """
    base = os.environ.get("QUOTA_SENTINEL_DATA_DIR") or os.path.join(
        os.path.expanduser("~"), ".claude", "plugin-data", "quota-sentinel")
    try:
        os.makedirs(base, exist_ok=True)
    except Exception:
        pass
    return base


def state_path():
    """后台刷新进程写的配额状态。

    与 hook 侧的状态分开存：两边原来共用一个文件整体覆盖写，后台进程会用
    旧副本把 hook 刚写的字段（节流键、任务记录）抹掉。分成两个文件就没有
    这个竞争了。
    """
    return os.path.join(plugin_data_dir(), "quota-state.json")


def read_state():
    try:
        with open(state_path(), "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def write_state(state):
    try:
        with open(state_path(), "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=2)
    except Exception:
        pass


# --------------------------------------------------------------------------- 每会话一份的状态


def session_state_dir(project_root):
    """某个项目下各会话的状态目录。

    以前所有会话共用 hook-state.json 一个文件，任意两个会话同时写就会互相抹掉记录：
    一个会话登记的任务 id 被另一个会话整份覆盖，额度恢复时就撤不掉了。
    分成每会话一份之后，并发会话各写各的。
    """
    digest = hashlib.sha1((project_root or "").encode("utf-8")).hexdigest()[:12]
    return os.path.join(plugin_data_dir(), "sessions", digest)


def session_state_path(project_root, session_id):
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id or "") or "unknown"
    return os.path.join(session_state_dir(project_root), name + ".json")


def read_session_state(project_root, session_id):
    """本会话的状态：节流时间、登记过的任务、Claude Code 主进程号。"""
    try:
        with open(session_state_path(project_root, session_id), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_session_state(project_root, session_id, state):
    state = dict(state or {})
    state["updated_at"] = time.time()
    try:
        path = session_state_path(project_root, session_id)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=2)
    except Exception:
        pass


def _proc_start_of(pid):
    """进程的启动时刻（UTC，形如 "Sat Dec 19 13:12:28 2026"），读不到返回 None。"""
    try:
        out = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="],
            capture_output=True, text=True,
            env={**os.environ, "TZ": "UTC"},
        )
    except Exception:
        return None
    if out.returncode != 0:
        return None
    return out.stdout.strip() or None


def _pid_alive(pid, started=None):
    """进程还在不在。给了启动时刻就一起比——进程号被系统回收复用时要认出来。"""
    if not isinstance(pid, int) or isinstance(pid, bool):
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # 在，只是没权限看
    except OSError:
        return True
    if started:
        current = _proc_start_of(pid)
        if current is None:
            return True  # 读不到启动时刻，按活着处理
        return current == started
    return True


def session_alive(project_root, session_id):
    """这个会话还在不在：看它自己记下的 Claude Code 主进程号。

    hook 是 Claude Code 直接拉起来的（不套 shell），所以 hook 的父进程就是
    Claude Code 主进程；记下它的进程号和启动时刻，就能判断会话是死是活。
    """
    if not session_id:
        return False
    state = read_session_state(project_root, session_id)
    return _pid_alive(state.get("pid"), state.get("started"))


def live_session_pids():
    """所有还活着的会话进程号。

    workflow 跑很久的时候没有任何 hook 事件，心跳会停；后台刷新进程靠这个判断
    「还有会话在用这个插件」，不至于两小时后自己退出、把状态栏的数字和采样一起丢掉。
    """
    out = []
    base = os.path.join(plugin_data_dir(), "sessions")
    for root, _dirs, files in os.walk(base):
        for name in files:
            if not name.endswith(".json"):
                continue
            try:
                with open(os.path.join(root, name), "r", encoding="utf-8") as fh:
                    data = json.load(fh)
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            pid = data.get("pid")
            if _pid_alive(pid, data.get("started")):
                out.append(pid)
    return out


def prune_session_states(max_age_days=SESSION_STATE_MAX_AGE_DAYS):
    """删掉太久以前的会话状态文件。

    每个会话一份文件，会攒下不少；后台刷新进程每分钟要遍历一遍找活着的会话，
    攒太多既费事又没必要——一周前的会话肯定已经结束了。
    """
    cutoff = time.time() - max_age_days * 86400
    base = os.path.join(plugin_data_dir(), "sessions")
    for root, _dirs, files in os.walk(base):
        for name in files:
            if not name.endswith(".json"):
                continue
            path = os.path.join(root, name)
            try:
                if os.path.getmtime(path) < cutoff:
                    os.remove(path)
            except OSError:
                pass


# --------------------------------------------------------------------------- 判定日志


def decision_log_path():
    """判定日志的位置：每行一条 JSON，只追加。

    记的是「每一次 hook 判定发生了什么」：额度多少、速率怎么算的、预测结果、
    最后登记还是没登记。事后查「这个会话为什么没登记提醒」全靠它。
    """
    return os.path.join(plugin_data_dir(), "decisions.jsonl")


def append_decision(record):
    """往判定日志追加一条记录。

    只追加，不改写。文件超过上限就转存成 .1，只留最近两段。
    多个 hook 进程同时写也不会串行：一行一条 JSON，一次 write 写完。
    """
    path = decision_log_path()
    try:
        if os.path.exists(path) and os.path.getsize(path) > DECISION_LOG_MAX_BYTES:
            os.replace(path, path + ".1")
    except OSError:
        pass
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        pass


def read_decisions(path=None):
    """读判定日志，最新的在后。日志不存在就返回空列表。"""
    path = path or decision_log_path()
    out = []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                if isinstance(row, dict):
                    out.append(row)
    except Exception:
        return []
    return out


def _fmt_decision(row):
    """把一条判定记录压成一行，方便 grep 和肉眼看。"""
    quota = row.get("quota") or {}
    rate = row.get("rate") or {}
    task = row.get("task") or {}
    bits = [
        row.get("time") or "",
        row.get("event") or "",
        "sess=%s" % (row.get("session") or "-")[:8],
    ]
    if quota:
        bits.append("5h=%s%%" % quota.get("five_hour_remaining"))
        if quota.get("weekly_remaining") is not None:
            bits.append("周=%s%%" % quota.get("weekly_remaining"))
    if rate:
        value = rate.get("value")
        bits.append("速率=%s" % ("-" if value is None else "%.2f%%/分" % value))
        if rate.get("basis"):
            bits.append("依据=%s" % rate.get("basis"))
    if row.get("prediction") is not None:
        bits.append("判定=%s" % ("会耗尽" if row.get("prediction") else "不会耗尽"))
    bits.append("动作=%s" % (row.get("action") or "-"))
    if task.get("id"):
        bits.append("task=%s" % task.get("id"))
    if task.get("cron"):
        bits.append("cron=%s" % task.get("cron"))
    if task.get("owner"):
        bits.append("归属=%s" % str(task.get("owner"))[:8])
    if task.get("window"):
        bits.append("窗口=%s" % task.get("window"))
    if row.get("project"):
        bits.append("项目=%s" % row.get("project"))
    note = row.get("note") or row.get("reason")
    if note:
        bits.append("说明=%s" % note)
    return "  ".join(bits)


def decisions_command(argv):
    """把判定日志打出来。

    查「这次为什么没登记提醒」「哪个会话登记过又撤了」用这个：
      --decisions                    最近 20 条
      --decisions --limit 50        最近 50 条
      --decisions --session <id>    只看某个会话
      --decisions --project <片段>  只看某个项目
      --decisions --minutes 120     只看最近两小时
      --decisions --json            原样输出 JSON（方便再加工）
    """
    limit = 20
    session = None
    project = None
    minutes = None
    as_json = False
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--limit" and i + 1 < len(argv):
            i += 1
            limit = int(argv[i])
        elif arg == "--session" and i + 1 < len(argv):
            i += 1
            session = argv[i]
        elif arg == "--project" and i + 1 < len(argv):
            i += 1
            project = argv[i]
        elif arg == "--minutes" and i + 1 < len(argv):
            i += 1
            minutes = float(argv[i])
        elif arg == "--json":
            as_json = True
        i += 1

    rows = read_decisions()
    if minutes:
        cutoff = time.time() - minutes * 60
        rows = [r for r in rows if float(r.get("ts") or 0) >= cutoff]
    if session:
        rows = [r for r in rows if (r.get("session") or "").startswith(session)]
    if project:
        rows = [r for r in rows if project in (r.get("project") or "")]
    rows = rows[-limit:] if limit > 0 else rows

    if as_json:
        for row in rows:
            print(json.dumps(row, ensure_ascii=False))
        return 0
    if not rows:
        print("没有匹配的判定记录（日志在 %s）" % decision_log_path())
        return 0
    for row in rows:
        print(_fmt_decision(row))
    return 0


# --------------------------------------------------------------------------- 采样序列与消耗速率


def samples_path():
    return os.path.join(plugin_data_dir(), "samples.json")


def read_samples():
    try:
        with open(samples_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return []
    samples = data.get("samples")
    return samples if isinstance(samples, list) else []


def record_sample(info, now):
    """记一条采样，并丢掉不属于当前窗口的旧样本。

    跨窗口的样本不能用来算速率——上个窗口的消耗跟这个窗口的额度没关系，
    混进来算出来的速率是错的，会把判定带偏。
    """
    remaining = info.get("remaining_percent")
    reset_at = info.get("reset_at")
    if remaining is None:
        return []
    window_start = info.get("window_start")
    samples = read_samples()
    # window_start 是 epoch 毫秒，用 is not None 判断——0 虽不合法但不能被当成「没有」
    if window_start is not None:
        samples = [s for s in samples
                   if isinstance(s, dict)
                   and s.get("reset_at") == reset_at
                   and s.get("window_start") == window_start]
    else:
        # 接口没给窗口起点（智谱、Kimi），只能靠 reset_at 对齐窗口。
        samples = [s for s in samples
                   if isinstance(s, dict) and s.get("reset_at") == reset_at]
    samples.append({
        "t": now,
        "remaining": remaining,
        "reset_at": reset_at,
        "window_start": window_start,
    })
    samples.sort(key=lambda s: s.get("t") or 0)
    if len(samples) > MAX_SAMPLES:
        samples = samples[-MAX_SAMPLES:]
    try:
        with open(samples_path(), "w", encoding="utf-8") as fh:
            json.dump({"samples": samples}, fh, ensure_ascii=False, indent=2)
    except Exception:
        pass
    return samples


def consumption_rate(samples, now):
    """算消耗速率（%/分钟），返回 (速率, 依据说明)。

    依据优先级：
    1. 最近十分钟的实测速率——只看最近的消耗。workflow 这类长跑场景下，
       全程平均会把突发消耗摊平：跑两小时、最后十分钟烧掉四成额度，
       全程平均算出来是「不会耗尽」，实际一刻钟就见底。
    2. 同一窗口内跨度 ≥ MIN_RATE_SPAN_SECONDS 的采样差值——近期样本不够新时用这条
    3. 窗口平均速率——(100 - 剩余) / 窗口已过时长，只有 MiniMax 给了 window_start 算得出来
    4. 算不出来 → (None, 说明)

    返回 None 表示算不出速率（消耗为 0，或样本不足且没有窗口起点）。
    """
    usable = [s for s in samples
              if isinstance(s, dict) and isinstance(s.get("t"), (int, float))]
    if len(usable) >= 2:
        cutoff = now - RECENT_RATE_SPAN_SECONDS
        recent = [s for s in usable if s["t"] >= cutoff]
        if len(recent) >= 2:
            span = recent[-1]["t"] - recent[0]["t"]
            if span >= RECENT_MIN_SPAN_SECONDS:
                used = recent[0].get("remaining", 0) - recent[-1].get("remaining", 0)
                rate = used / (span / 60.0)
                if rate > 0:
                    return rate, "近期速率（最近 %.0f 分钟）" % (span / 60.0)
                # 近期确实没消耗：这段时间不会再耗尽，别退回全程平均去吓唬人
                return 0.0, "近期速率（最近 %.0f 分钟，期间无消耗）" % (span / 60.0)
        # 近期样本不够新（刷新进程刚死、或者采样太稀）→ 退回全程实测速率
        first = usable[0]
        last = usable[-1]
        span = last["t"] - first["t"]
        if span >= MIN_RATE_SPAN_SECONDS:
            used = first.get("remaining", 0) - last.get("remaining", 0)
            rate = used / (span / 60.0)
            if rate > 0:
                return rate, "实测速率（跨度 %.0f 分钟）" % (span / 60.0)
            # 跨度够但消耗为 0：这段时间真的没消耗，不该当成「算不出」
            return 0.0, "实测速率（跨度 %.0f 分钟，期间无消耗）" % (span / 60.0)

    # 退到窗口平均速率
    window_start = usable[-1].get("window_start") if usable else None
    reset_at = usable[-1].get("reset_at") if usable else None
    remaining = usable[-1].get("remaining") if usable else None
    # window_start 是 epoch 毫秒，用 is not None 判断——0 虽不合法但不能被当成「没有」
    if window_start is not None and reset_at is not None and remaining is not None:
        elapsed = (now - window_start / 1000.0) / 60.0
        if elapsed > 0:
            rate = (100.0 - remaining) / elapsed
            if rate > 0:
                return rate, "窗口平均速率（窗口已过 %.0f 分钟）" % elapsed
            return 0.0, "窗口平均速率（窗口已过 %.0f 分钟，期间无消耗）" % elapsed
    return None, "样本不足，无法计算速率"


def predict_exhaustion(samples, info, now):
    """预测「这个窗口重置前会不会耗尽」。

    返回 (will_exhaust, 说明文字)。判断依据是消耗速率推算出的耗尽时刻，
    与窗口重置时刻比较：耗尽早于重置才会真的用光额度。

    这比「剩余百分比掉到阈值才反应」早——额度快用完时就能提前登记提醒，
    而不是等到只剩 20% 才反应过来。
    """
    reset_at = info.get("reset_at")
    remaining = info.get("remaining_percent")
    if remaining is None:
        return False, "接口未返回剩余额度"
    if remaining <= 0:
        return True, "额度已耗尽"
    if not reset_at:
        # 没有窗口重置时刻就没法比较「耗尽 vs 重置」，预测不了
        return False, "接口未给出窗口重置时刻，无法预测"

    rate, basis = consumption_rate(samples, now)
    if rate is None:
        # 算不出速率时无法预测，退回「不预测」，由剩余百分比阈值兜底。
        return False, "无法计算消耗速率（%s）" % basis
    if rate <= 0:
        return False, "不会耗尽（%s）" % basis

    minutes_left = remaining / rate
    minutes_to_reset = (reset_at / 1000.0 - now) / 60.0
    if minutes_left <= minutes_to_reset:
        return True, ("按 %s 推算 %.0f 分钟后耗尽，早于窗口重置（还有 %.0f 分钟）"
                      % (basis, minutes_left, minutes_to_reset))
    return False, ("不会耗尽（%s）：按此速率还需 %.0f 分钟，窗口 %.0f 分钟后重置"
                   % (basis, minutes_left, minutes_to_reset))


# --------------------------------------------------------------------------- provider 识别（移植自 CC Switch 的 detect_provider）


def url_path(base_url):
    rest = re.sub(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", "", base_url.strip().lower())
    rest = rest.split("?", 1)[0].split("#", 1)[0]
    path = rest[rest.find("/"):] if "/" in rest else ""
    return path.split("?", 1)[0].split("#", 1)[0]


def detect_provider(base_url):
    """返回 (provider_id, 说明)，无法识别时返回 (None, '')。"""
    if not base_url:
        return None, ""
    low = base_url.strip().lower()
    path = url_path(low)

    def host_in(hosts):
        return any(h in low for h in hosts)

    def path_starts(prefixes):
        return any(path.startswith(p) for p in prefixes)

    if host_in(["api.kimi.com", "api.kimi.ai"]) and path_starts(["/coding"]):
        if "api.kimi.ai" in low:
            return "kimi_en", "Kimi For Coding（海外）"
        return "kimi_cn", "Kimi For Coding（国内）"
    if host_in(["bigmodel.cn"]):
        return "zhipu_cn", "智谱 GLM（国内）"
    if host_in(["api.z.ai"]):
        return "zhipu_en", "智谱 GLM（国际）"
    if host_in(["api.minimaxi.com", "api.minimax.cn"]):
        return "minimax_cn", "MiniMax 编程套餐（国内）"
    if host_in(["api.minimax.io"]):
        return "minimax_en", "MiniMax 编程套餐（国际）"
    return None, ""


# --------------------------------------------------------------------------- 配额查询


def http_get_json(url, headers, timeout=HTTP_TIMEOUT):
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")
    return json.loads(raw)


def provider_query(provider, token, timeout=HTTP_TIMEOUT):
    if provider == "minimax_cn":
        return query_minimax(token, True, timeout)
    if provider == "minimax_en":
        return query_minimax(token, False, timeout)
    if provider == "zhipu_cn":
        return query_zhipu(token, True, timeout)
    if provider == "zhipu_en":
        return query_zhipu(token, False, timeout)
    return query_kimi(token, provider == "kimi_en", timeout)


def to_float(value, default=None):
    """把接口返回的数字字段转成 float。

    各家可能返回数字、纯数字字符串，个别字段偶尔返回非数字文本。
    解析不出来时返回 default，不抛异常——一个字段坏掉不该让整份配额都读不到。
    """
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default


def to_millis(value):
    """归一化各家的时间字段到毫秒时间戳。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        if number <= 0:
            return None
        return int(number if number >= 1e12 else number * 1000)
    text = str(value).strip()
    if not text:
        return None
    if re.fullmatch(r"-?\d+(\.\d+)?", text):
        return to_millis(float(text))
    try:
        return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp() * 1000)
    except Exception:
        return None


def query_minimax(token, is_cn, timeout=HTTP_TIMEOUT):
    domain = "api.minimaxi.com" if is_cn else "api.minimax.io"
    url = "https://%s/v1/api/openplatform/coding_plan/remains" % domain
    headers = {"Authorization": "Bearer %s" % token, "Content-Type": "application/json"}
    body = http_get_json(url, headers, timeout)
    base_resp = body.get("base_resp") or {}
    code = base_resp.get("status_code", -1)
    if code != 0:
        raise RuntimeError("接口返回错误 code=%s msg=%s" % (code, base_resp.get("status_msg")))
    for item in body.get("model_remains") or []:
        if item.get("model_name") != "general":
            continue
        remaining = to_float(item.get("current_interval_remaining_percent"))
        status = item.get("current_interval_status")
        reset_at = to_millis(item.get("end_time"))
        start_at = to_millis(item.get("start_time"))
        if remaining is None:
            raise RuntimeError("响应缺少 current_interval_remaining_percent")
        # 周限额并非所有套餐都有：current_weekly_status 1=正常计时，2=周额度已耗尽（照常展示），
        # 3=该套餐无周限额（此时 remaining 恒为 100，展示出来是个假的「周剩余 100%」）。
        weekly_status = item.get("current_weekly_status")
        weekly = None
        if weekly_status in (1, 2):
            weekly = to_float(item.get("current_weekly_remaining_percent"))
        return {
            "provider": "minimax",
            "label": "MiniMax 编程套餐（%s）" % ("国内" if is_cn else "国际"),
            "remaining_percent": remaining,
            "exhausted": status == 2,
            "reset_at": reset_at,
            "window_start": start_at,
            "weekly_remaining_percent": weekly,
            "weekly_reset_at": to_millis(item.get("weekly_end_time")) if weekly is not None else None,
            "weekly_exhausted": weekly_status == 2,
        }
    raise RuntimeError("响应中找不到 model_name=general 的额度条目")


def query_zhipu(token, is_cn, timeout=HTTP_TIMEOUT):
    base = "https://open.bigmodel.cn" if is_cn else "https://api.z.ai"
    url = base + "/api/monitor/usage/quota/limit"
    headers = {
        "Authorization": token,  # 智谱接口不加 Bearer
        "Content-Type": "application/json",
        "Accept-Language": "en-US,en",
    }
    body = http_get_json(url, headers, timeout)
    if body.get("success") is False:
        raise RuntimeError("接口返回错误 msg=%s" % body.get("msg"))
    data = body.get("data") or {}
    five_hour = None
    weekly = None
    unclassified = []
    for item in data.get("limits") or []:
        kind = item.get("type")
        if not isinstance(kind, str):
            continue  # type 不是字符串就当空串处理，跳过该条目
        if kind.upper() not in ("TOKENS_LIMIT", "CREDIT_LIMIT"):
            continue
        entry = {
            "used_percent": to_float(item.get("percentage"), 0.0),
            "reset_at": to_millis(item.get("nextResetTime")),
        }
        # unit 是唯一的分桶依据：3=5 小时窗口，6=每周窗口。
        # 不能改成按 nextResetTime 排序分桶——周期末尾每周窗口会先于 5 小时窗口重置，
        # 那样排会把两桶标反（CC Switch 踩过这个坑）。
        unit = item.get("unit")
        if unit == 3 and five_hour is None:
            five_hour = entry
        elif unit == 6 and weekly is None:
            weekly = entry
        else:
            unclassified.append(entry)
    # unit 缺失或不认识时的兜底：无 reset 时刻的条目归 5 小时桶（该桶在 0% 时可能不给 reset），
    # 其余按 reset 升序填进仍空着的槽位。
    if five_hour is None or weekly is None:
        unclassified.sort(key=lambda e: (e["reset_at"] is not None, e["reset_at"] or 0))
        if five_hour is None and unclassified:
            five_hour = unclassified.pop(0)
        if weekly is None and unclassified:
            weekly = unclassified.pop(0)
    if five_hour is None:
        raise RuntimeError("响应中找不到 5 小时限额条目")
    return {
        "provider": "zhipu",
        "label": "智谱 GLM（%s）" % ("国内" if is_cn else "国际"),
        "remaining_percent": max(0.0, 100.0 - five_hour["used_percent"]),
        "exhausted": five_hour["used_percent"] >= 100.0,
        "reset_at": five_hour["reset_at"],
        "window_start": None,
        "weekly_remaining_percent": None if weekly is None else max(0.0, 100.0 - weekly["used_percent"]),
        "weekly_reset_at": None if weekly is None else weekly["reset_at"],
        "weekly_exhausted": weekly is not None and weekly["used_percent"] >= 100.0,
    }


def query_kimi(token, is_en, timeout=HTTP_TIMEOUT):
    base = "https://api.kimi.ai/coding/v1" if is_en else "https://api.kimi.com/coding/v1"
    url = base + "/usages"
    headers = {"Authorization": "Bearer %s" % token, "Accept": "application/json"}
    body = http_get_json(url, headers, timeout)
    usages = body.get("usages") or {}
    five_hour = None
    for item in body.get("limits") or []:
        detail = item.get("detail")
        if not detail:
            continue
        limit = to_float(detail.get("limit"), 0.0)
        remaining = to_float(detail.get("remaining"), 0.0)
        reset_at = to_millis(detail.get("resetTime"))
        if limit <= 0:
            continue
        used = max(0.0, limit - remaining)
        five_hour = {
            "remaining_percent": max(0.0, (limit - used) / limit * 100.0),
            "used_percent": used / limit * 100.0,
            "reset_at": reset_at,
        }
        break
    if five_hour is None:
        # 新套餐只回比例字段，没有 limits[].detail。used_ratio 是已用比例。
        entry = usages.get("limit_5h") or {}
        ratio = to_float(entry.get("used_ratio"))
        if ratio is None:
            raise RuntimeError("响应中找不到 5 小时限额条目")
        five_hour = {
            "remaining_percent": max(0.0, (1.0 - ratio) * 100.0),
            "used_percent": max(0.0, ratio * 100.0),
            "reset_at": to_millis(entry.get("reset_time")),
        }
    usage = body.get("usage") or {}
    weekly_remaining = None
    weekly_reset_at = None
    weekly_limit = to_float(usage.get("limit"), 0.0)
    if weekly_limit > 0:
        weekly_remaining = max(0.0, to_float(usage.get("remaining"), 0.0) / weekly_limit * 100.0)
        weekly_reset_at = to_millis(usage.get("resetTime"))
    else:
        # 老计数字段缺失时回退到比例字段。
        entry = usages.get("limit_7d") or {}
        ratio = to_float(entry.get("used_ratio"))
        if ratio is not None:
            weekly_remaining = max(0.0, (1.0 - ratio) * 100.0)
            weekly_reset_at = to_millis(entry.get("reset_time"))
    return {
        "provider": "kimi",
        "label": "Kimi For Coding（%s）" % ("海外" if is_en else "国内"),
        "remaining_percent": five_hour["remaining_percent"],
        "exhausted": five_hour["used_percent"] >= 99.999,
        "reset_at": five_hour["reset_at"],
        "window_start": None,
        "weekly_remaining_percent": weekly_remaining,
        "weekly_reset_at": weekly_reset_at,
        "weekly_exhausted": weekly_remaining is not None and weekly_remaining <= 0.0,
    }


def query_quota(env):
    base_url = env.get("ANTHROPIC_BASE_URL") or ""
    token = env.get("ANTHROPIC_AUTH_TOKEN") or env.get("ANTHROPIC_API_KEY") or ""
    provider, label = detect_provider(base_url)
    if provider is None:
        return None, None, "未能识别的 provider 地址：%s" % (base_url or "(未设置)")
    if not token:
        return None, None, "未找到 ANTHROPIC_AUTH_TOKEN / ANTHROPIC_API_KEY"
    try:
        info = provider_query(provider, token)
    except urllib.error.HTTPError as exc:
        return None, None, "配额接口 HTTP %s" % exc.code
    except Exception as exc:
        return None, None, "配额查询失败：%s" % exc
    return info, provider, None


# --------------------------------------------------------------------------- cron 计算


def build_cron(reset_at_ms):
    """把恢复时刻转成一次性任务的 5 段 cron。

    - 必须写全「分 时 日 月」才能让 one-shot 精确命中（命中判定要求四项同时匹配）。
    - 向上取整到下一分钟，保证触发时刻不早于实际恢复时刻（cron 精度只到分）。
    - 分钟数是 30 的倍数时，Claude Code 会给一次性任务引入最多 90 秒的提前抖动，
      这里再往后推一分钟避开。
    """
    if not reset_at_ms:
        return None, None
    target = datetime.fromtimestamp(reset_at_ms / 1000.0)
    target = target.replace(second=0, microsecond=0) + timedelta(minutes=1)
    if target.minute % 30 == 0:
        target = target + timedelta(minutes=1)
    cron = "%d %d %d %d *" % (target.minute, target.hour, target.day, target.month)
    return cron, target


def cron_fire_at_ms(cron, created_at_ms):
    """算一次性 cron 的到期时刻（epoch 毫秒）。

    cron 形如 "分 时 日 月 *"，只有月/日/时/分四项，没有年份。年份从 createdAt 推：
    先按 createdAt 所在的年拼出该时刻，若拼出来的时间早于 createdAt，说明这条任务
    指向的是下一年（跨年登记），就顺延一年。

    按本地时区解析，和 build_cron 里 datetime.fromtimestamp 的口径一致。
    cron 解析不出来（不是五段、字段非数字、日期不存在）返回 None。
    """
    parts = str(cron or "").split()
    if len(parts) != 5:
        return None
    try:
        minute, hour, day, month = (int(p) for p in parts[:4])
    except (TypeError, ValueError):
        return None
    if not (0 <= minute <= 59 and 0 <= hour <= 23 and 1 <= day <= 31 and 1 <= month <= 12):
        return None
    if not isinstance(created_at_ms, (int, float)) or isinstance(created_at_ms, bool):
        return None
    created = datetime.fromtimestamp(created_at_ms / 1000.0)
    # 比较按分钟：cron 只精确到分，createdAt 里多出来的秒数不该影响年份归属
    created_minute = created.replace(second=0, microsecond=0)
    try:
        fire = datetime(created.year, month, day, hour, minute)
        if fire <= created_minute:
            # 跨年：cron 指向的月/日在 createdAt 之前，说明它在下一年的同一天
            fire = datetime(created.year + 1, month, day, hour, minute)
    except ValueError:
        return None
    return int(fire.timestamp() * 1000)


def _proc_start_matches(pid, recorded):
    """进程号还在，但它的启动时刻跟任务里记的对不上 → 进程号被系统回收后复用了。

    上游记的 createdByProcStart 形如 "Sat Dec 19 13:12:28 2026"，是 UTC。
    ps 的 lstart 默认本地时区，要用 TZ=UTC 才是同一个口径。
    读不到就返回 None（判不出来，按「活着」处理）。
    """
    if not isinstance(recorded, str) or not recorded.strip():
        return None
    current = _proc_start_of(pid)
    if not current:
        return None
    return current == recorded.strip()


def owner_session_alive(task, now_ms=None, project_root=None):
    """登记这条任务的会话是不是还活着。

    上游认领任务时会补上自己的进程号（createdByPid）与那个进程的启动时刻
    （createdByProcStart，UTC，形如 "Sat Dec 19 13:12:28 2026"）。
    两个字段一起才能判准：
    - 进程号还在 **且** 启动时刻对得上 → 那个会话还活着，它的调度器会认领并投递，
      不能抢。
    - 进程号没了 → 会话已经结束，接过来。
    - 进程号还在但启动时刻对不上 → 进程号被系统回收后复用给别的进程了，那个会话
      其实早就结束了 → 按死了处理，接过来。
    - 别的用户的进程 os.kill 会抛 PermissionError，那是「进程在、只是没权限」，
      不能当成「进程没了」（那会往抢别人任务的方向偏）。

    没有进程号：可能是上游还没认领，也可能是租约键被抹掉了。这时先查那个会话
    自己记下的主进程还在不在——owner 活着就不能抢它的任务（把活人当死人的
    误判会让两边对同一条任务各执一词，提醒谁也发不出去）。
    查不出来才退回时间阈值：存在超过 ORPHAN_TASK_MS 就按 owner 已经死了处理。
    """
    pid = task.get("createdByPid")
    if not isinstance(pid, int) or isinstance(pid, bool):
        owner = task.get("createdBySessionId")
        proj = project_root or task.get("createdInProject")
        if owner and proj:
            state = read_session_state(proj, owner)
            if state.get("pid"):
                # 会话自己记着主进程号：它在就活着，它没了就是没了。
                # 判出来「没了」就别再退回时间阈值——任务刚登记不到五分钟，
                # 阈值会说「还活着」，于是死会话的任务没人接，提醒就丢了。
                return _pid_alive(state.get("pid"), state.get("started"))
        # 查不出来（会话没留状态）：存在够久就当 owner 已经死了
        if now_ms is None:
            now_ms = int(time.time() * 1000)
        created = task.get("createdAt")
        if not isinstance(created, (int, float)) or isinstance(created, bool):
            return True  # 连创建时间都读不出来，判不了，按活着处理
        # 存在超过阈值 → owner 大概已经死了（返回 False = 不活着）
        return now_ms - created <= ORPHAN_TASK_MS
    if pid == os.getpid():
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        # 进程没了。但会话可能只是被恢复过：恢复会起一个新进程，任务上记的
        # 那个进程号就过期了。先看会话自己记着的最新进程号——会话还活着就不能
        # 把它的任务当孤儿撤掉（撤了提醒就丢了）。
        owner = task.get("createdBySessionId")
        proj = project_root or task.get("createdInProject")
        if owner and proj and session_alive(proj, owner):
            return True
        return False  # 会话确实也没了
    except PermissionError:
        return True   # 进程在，只是没权限看
    except OSError:
        return True
    # 进程在，但启动时刻对不上 → 进程号被回收后复用了
    started = _proc_start_matches(pid, task.get("createdByProcStart"))
    if started is None:
        return True  # 读不到启动时刻，按活着处理（保守）
    return started


def cron_is_expired(cron, created_at_ms, now_ms):
    """一次性 cron 是否已经过期（过期后上游不补跑，这条就是死条目）。

    cron 命中的那一分钟内上游才可能投递，所以到期判定留一分钟宽限，
    免得把正在到点的任务当成死条目删掉。
    """
    fire_at = cron_fire_at_ms(cron, created_at_ms)
    if fire_at is None:
        # 解析不出来不等于过期：没看懂它的到期时刻就别动它。
        # （以前这里返回 True，会把看不懂 cron 的任务直接删掉。）
        return False
    return now_ms > fire_at + CRON_EXPIRE_GRACE_MS


# --------------------------------------------------------------------------- 定时任务读写


def tasks_file(project_root):
    return os.path.join(project_root, ".claude", "scheduled_tasks.json")


def read_tasks(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return []
    tasks = data.get("tasks")
    return tasks if isinstance(tasks, list) else []


def lock_is_held(path):
    """Claude Code 写任务文件时会持有 .claude/scheduled_tasks.lock，锁里带 pid。

    锁文件放了很久没人动、里面的进程号又是僵尸没被回收的时候，它其实早就不算
    持锁了。分不清「上游还在写」和「上游的 pid 没被回收」的话，就会一直干等到
    超时，这次提醒就彻底登记不上。
    """
    lock = os.path.join(os.path.dirname(path), "scheduled_tasks.lock")
    try:
        with open(lock, "r", encoding="utf-8") as fh:
            info = json.load(fh)
    except Exception:
        return False
    pid = info.get("pid")
    if not isinstance(pid, int):
        return False
    if pid == os.getpid():
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:
        if time.time() - os.path.getmtime(lock) > LOCK_STALE_SECONDS:
            return False  # 锁很久没更新了，当残留处理
    except OSError:
        return False
    return True


def write_tasks(path, tasks):
    """原子写：先写临时文件再 rename，避免 Claude Code 读到半截 JSON。"""
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    payload = json.dumps({"tasks": tasks}, ensure_ascii=False, indent=2) + "\n"
    tmp = os.path.join(directory, ".scheduled_tasks.json.%d.tmp" % os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _plugin_lock_path(path):
    return os.path.join(os.path.dirname(path), ".quota-sentinel.lock")


def _acquire_plugin_lock(path, timeout=4.0):
    """插件自己的写锁。

    Claude Code 那个 scheduled_tasks.lock 只挡它自己，挡不住两个插件进程同时改
    任务文件：两边都读完再各自整份写回去，后写的把先写的覆盖掉，被覆盖的那条
    提醒就没人能撤了，到点还会误报一次「额度已经恢复」。
    """
    lock = _plugin_lock_path(path)
    deadline = time.time() + timeout
    tmp = "%s.%d.tmp" % (lock, os.getpid())
    while True:
        try:
            # 先把 pid 写进临时文件，再用 link 原子地建锁：
            # 用 O_EXCL 建空文件再写 pid，中间有个空窗——那个窗口里另一个进程读到
            # 空文件会以为持锁者已死，把活着的锁删掉，两边一起进临界区。
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(str(os.getpid()))
            try:
                os.link(tmp, lock)
            finally:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            return lock
        except FileExistsError:
            if not _lock_holder_alive(lock):
                # 持锁的进程没了（被强杀留下的残留），清掉再来
                try:
                    os.remove(lock)
                except Exception:
                    pass
                continue
            if time.time() > deadline:
                return None
            time.sleep(0.1)
        except Exception:
            return None


def _release_plugin_lock(lock):
    if not lock:
        return
    try:
        os.remove(lock)
    except Exception:
        pass


def _wait_for_upstream(path, deadline):
    """等 Claude Code 写完任务文件。

    它写的时候持有 .claude/scheduled_tasks.lock，我们撞上了只能等。
    等不到就放弃——放弃的那次要让用户知道提醒没登记上。
    """
    delay = 0.2
    while lock_is_held(path):
        if time.time() > deadline:
            return False
        time.sleep(delay)
        delay = min(delay * 1.5, 1.0)
    return True


def upsert_task(project_root, session_id, cron, prompt):
    """登记本插件的一次性任务，返回 (动作, 任务id)。

    动作取值：created / unchanged / failed。
    幂等规则：
    - 本会话已登记过同一 cron → 保持不变（unchanged）。
    - 本会话的旧任务（cron 不同）→ 就地改那条任务的 cron，不换任务。
    - 别的会话留下的同插件任务按 cron 到期时刻处理：到期的整条丢弃（一次性任务过期
      不补跑，留着只是死条目）；没到期的接管——createdBySessionId 改成当前会话 id，
      去掉上游认领时补的租约键。接管后 cron 与本次相同就直接用这条（unchanged），
      避免同一个提醒响两次；cron 不同视为过期窗口，丢弃，由本次登记的那条取代。
    """
    path = tasks_file(project_root)
    now_ms = int(time.time() * 1000)
    deadline = time.time() + LOCK_WAIT_SECONDS
    while True:
        if not _wait_for_upstream(path, deadline):
            return "failed", None
        lock = _acquire_plugin_lock(path, timeout=max(0.5, deadline - time.time()))
        if lock is None:
            time.sleep(0.2)
            continue
        try:
            tasks = read_tasks(path)
            keep_tasks = {}    # 原样保留的插件任务（写回时用上游那一版，保住它补的租约）
            ours = []          # 我们新建或改过的插件任务（写回时用我们这一版）
            unchanged_id = None
            for task in tasks:
                if not (isinstance(task, dict) and task.get("plugin") == PLUGIN_NAME):
                    continue
                owner = task.get("createdBySessionId")
                same_owner = (owner == session_id) or (not session_id and not owner)
                if same_owner:
                    if (task.get("cron") == cron and not task.get("recurring")
                            and unchanged_id is None):
                        unchanged_id = task.get("id")
                        keep_tasks[unchanged_id] = task
                    elif unchanged_id is None and not task.get("recurring"):
                        # cron 变了：就地改这条任务的 cron，别撤掉重建。
                        # 重建会换 id，而运行中写进去的新任务调度器不认领，
                        # 永远投递不了；改 cron 还能保住调度器已经认领的租约。
                        changed = dict(task)
                        changed["cron"] = cron
                        changed["prompt"] = prompt
                        unchanged_id = changed.get("id")
                        ours.append(changed)
                    continue  # 重复条目（或循环任务）：丢掉
                # 别的会话留下的
                if cron_is_expired(task.get("cron"), task.get("createdAt"), now_ms):
                    continue  # 已到期：过期不补跑，留着只是死条目
                if owner_session_alive(task, now_ms, project_root):
                    # 登记它的会话还活着，它自己的调度器会认领并投递 —— 不抢。
                    if task.get("cron") != cron or not session_id:
                        # cron 不同 = 过期窗口；没有 session id = 接不了管（认领要看会话 id）。
                        continue
                    if unchanged_id is not None:
                        continue  # 同 cron 已有，别让同一个提醒响两次
                    unchanged_id = task.get("id")
                    keep_tasks[unchanged_id] = task
                    continue
                # 登记它的会话已经结束，没人能投递给 —— 接过来。到期时刻还没到，
                # 接过来才有机会响。
                if task.get("cron") != cron or not session_id:
                    # cron 不同 = 过期窗口（窗口重置时刻挪了）；没有 session id = 接不了管
                    #（上游认领看的是会话 id）。
                    continue
                if unchanged_id is not None:
                    continue  # 同 cron 已有，别让同一个提醒响两次
                # 接管：createdBySessionId 换成当前会话（上游认领的第一条件），
                # 删掉上游认领时补的租约键——那是它自己的凭据，留着会让「谁持有租约」变含糊。
                taken = dict(task)
                taken["createdBySessionId"] = session_id
                taken.pop("createdByPid", None)
                taken.pop("createdByProcStart", None)
                unchanged_id = taken.get("id")
                ours.append(taken)

            created_new = False
            if unchanged_id is None:
                task = {
                    "id": secrets.token_hex(4),
                    "cron": cron,
                    "prompt": prompt,
                    "createdAt": now_ms,
                    "createdInProject": project_root,
                    "plugin": PLUGIN_NAME,
                }
                # createdBySessionId 必须是当前会话，任务才会在本会话被认领执行；
                # 取不到 session id 时直接省略，交给租约判定兜底，避免任务永远不触发。
                #
                # 不写 createdByPid / createdByProcStart：那是 Claude Code 认领任务时补的
                # （记的是它自己的进程号与启动时刻），写了我们的进程号会把它冲掉，
                # 认领就失效了。
                if session_id:
                    task["createdBySessionId"] = session_id
                ours.append(task)
                unchanged_id = task.get("id")
                created_new = True

            # 写之前重读一遍：上游可能在我们读完之后又写进了别的任务。
            # 我们这一写是整份覆盖，不带上人家刚写的，那条就没了——
            # 用户在 Claude Code 里排的其它定时任务会被悄悄删掉。
            fresh = read_tasks(path)
            out = []
            for t in fresh:
                if isinstance(t, dict) and t.get("plugin") == PLUGIN_NAME:
                    continue  # 插件任务由下面统一放
                out.append(t)  # 上游的条目原样带上
            out.extend(ours)
            for tid, original in keep_tasks.items():
                # 用上游那一版：它可能刚给这条补上租约（认领），我们手上是旧的。
                # 上游已经把它删掉了的话就用我们读到的那版，别写出个只剩 id 的空壳。
                picked = None
                for t in fresh:
                    if isinstance(t, dict) and t.get("id") == tid:
                        picked = t
                        break
                out.append(picked if picked is not None else original)
            try:
                if lock_is_held(path):
                    continue  # 上游正持锁（可能正在写），重来一遍
                write_tasks(path, out)
            except Exception:
                time.sleep(0.3)
                continue
            return ("created" if created_new else "unchanged"), unchanged_id
        finally:
            _release_plugin_lock(lock)


def _session_task(state):
    """本会话登记的任务记录，没有就返回 None。"""
    entry = (state or {}).get("task")
    return entry if isinstance(entry, dict) else None


def _remember_session_task(state, task_id, cron):
    state["task"] = {"id": task_id, "cron": cron}
    # 记下「这个会话登记过提醒」。
    # 上游可能把提醒投给别的会话去（同项目根目录下几个会话共用一个任务文件），
    # 也可能先把它消费掉——不管怎样，额度恢复时本会话要自己把这句话说出来，
    # 不能指望上游把提示送到对的人手里。
    state["reminded_cron"] = cron


def _forget_session_task(state):
    state.pop("task", None)
    state.pop("reminded_cron", None)


def _prune_session_task(state, project_root):
    """清掉「任务文件里已经不存在」的那条记录。

    任务被 Claude Code 触发后会自动从文件里删掉，记录就成了过期的，
    留着会让撤销逻辑去找一个不存在的任务。
    """
    entry = _session_task(state)
    if not entry:
        return False
    alive = set(t.get("id") for t in read_tasks(tasks_file(project_root))
                if isinstance(t, dict))
    if entry.get("id") in alive:
        return False
    # 只清任务记录。「登记过提醒」那个标记要留着：任务被上游消费掉或者投给别的
    # 会话去了，正是最需要本会话自己说一声的时候。
    state.pop("task", None)
    return True


def _task_owner(project_root, task_id):
    """这条任务现在归谁（createdBySessionId）。"""
    for task in read_tasks(tasks_file(project_root)):
        if isinstance(task, dict) and task.get("id") == task_id:
            return task.get("createdBySessionId")
    return None


def _withdraw_dead_owners(project_root, session_id=""):
    """撤掉本项目里「登记它的会话已经结束」的任务，返回撤掉了几条。

    额度恢复时，这些任务既没人会认领（会话没了），也没人会撤（它属于别的会话），
    留着就是过时的死条目，到点了还会响一声「额度已经恢复」。
    别的会话还活着的任务不动——那是它在等的提醒。
    """
    path = tasks_file(project_root)
    now_ms = int(time.time() * 1000)
    targets = []
    for task in read_tasks(path):
        if not (isinstance(task, dict) and task.get("plugin") == PLUGIN_NAME):
            continue
        if task.get("createdBySessionId") == session_id:
            continue
        if owner_session_alive(task, now_ms, project_root):
            continue
        targets.append(task.get("id"))
    removed = 0
    for task_id in targets:
        if task_id and withdraw_task(project_root, session_id, task_id):
            removed += 1
    return removed


def withdraw_task(project_root, session_id, task_id):
    """撤销本插件登记的提醒任务，返回是否真的删掉了。

    只删本插件的：plugin 字段必须是 PLUGIN_NAME。

    owner 不按 session id 严查：额度恢复往往是在**下一个**会话里被发现的，
    而新会话的 id 不同——按 id 严查就撤不掉上一会话登记的任务，那个任务到点
    还会触发，提醒用户「额度可以恢复了」，而额度早就好了。
    改用 createdInProject 限定范围：只撤当前项目下本插件登记的任务。
    任务 id 对不上就不动（别误删别的任务）。
    """
    path = tasks_file(project_root)
    deadline = time.time() + LOCK_WAIT_SECONDS
    while True:
        if not _wait_for_upstream(path, deadline):
            return False
        lock = _acquire_plugin_lock(path, timeout=max(0.5, deadline - time.time()))
        if lock is None:
            time.sleep(0.2)
            continue
        try:
            # 写之前才读文件：上游可能在我们读完之后又写进了别的任务，
            # 我们这一写是整份覆盖，不带上人家刚写的，那条就没了。
            fresh = read_tasks(path)
            removed = False
            out = []
            for task in fresh:
                if (isinstance(task, dict) and task.get("id") == task_id
                        and task.get("plugin") == PLUGIN_NAME
                        and _same_project(task.get("createdInProject"), project_root)):
                    removed = True
                    continue
                out.append(task)
            if not removed:
                return False
            try:
                if lock_is_held(path):
                    continue
                write_tasks(path, out)
            except Exception:
                time.sleep(0.3)
                continue
            return True
        finally:
            _release_plugin_lock(lock)


def withdraw_expired_tasks(project_root, session_id=""):
    """撤掉本项目里已经到期的同插件任务，返回撤掉了几条。

    一次性任务过了点上游不补跑（官方文档），这些条目留着只是死条目。
    只动 plugin == PLUGIN_NAME 的任务，别人的任务不碰。
    """
    path = tasks_file(project_root)
    now_ms = int(time.time() * 1000)
    try:
        expired = [t.get("id") for t in read_tasks(path)
                   if isinstance(t, dict)
                   and t.get("plugin") == PLUGIN_NAME
                   and cron_is_expired(t.get("cron"), t.get("createdAt"), now_ms)]
    except Exception:
        return 0
    removed = 0
    for task_id in expired:
        if withdraw_task(project_root, session_id, task_id):
            removed += 1
    return removed


def _same_project(created_in, project_root):
    """任务记录的创建项目是否就是当前项目。

    Claude Code 判定 createdInProject 用的是路径字符串归一化比较
    （统一分隔符 + 大小写），这里照同样的口径来。
    """
    if not created_in:
        return False
    return _norm_path(created_in) == _norm_path(project_root)


def _norm_path(path):
    return str(path).replace("\\", "/").rstrip("/").lower()


# --------------------------------------------------------------------------- 主流程


def project_root_from_hook(payload):
    """定时任务落盘在 projectRoot/.claude 下，与 Claude Code 内部 pr() 保持一致。

    CLAUDE_PROJECT_DIR 由 Claude Code 注入，取值就是 projectRoot（或
    --project-config-root 指定的配置根），因此优先使用它，其次才是 hook
    传入的 cwd。这里只做绝对化，不做 realpath：Claude Code 判定
    createdInProject 是否属于当前项目时用的是路径字符串归一化比较
    （统一分隔符 + 大小写），realpath 反而可能与之不一致。
    """
    root = os.environ.get("CLAUDE_PROJECT_DIR")
    if not root:
        root = payload.get("cwd")
    if not root:
        root = os.getcwd()
    return os.path.abspath(root)


def format_reset(info):
    reset_at = info.get("reset_at")
    if not reset_at:
        return "未知"
    return datetime.fromtimestamp(reset_at / 1000.0).strftime("%Y-%m-%d %H:%M:%S")


def format_weekly_reset(info):
    reset_at = info.get("weekly_reset_at")
    if not reset_at:
        return "未知"
    return datetime.fromtimestamp(reset_at / 1000.0).strftime("%Y-%m-%d %H:%M:%S")


def describe_quota(info):
    """把额度信息拼成一行人类可读文本。"""
    parts = ["5h 剩余 %.0f%%" % info["remaining_percent"]]
    if info.get("exhausted"):
        parts[0] += "（已耗尽）"
    if info.get("weekly_remaining_percent") is not None:
        parts.append("1周 剩余 %.0f%%" % info["weekly_remaining_percent"])
    return "　".join(parts)


def snapshot_path():
    """rate-limit 快照文件路径，供 claude-hud 的 display.externalUsagePath 读取。"""
    override = os.environ.get("QUOTA_SENTINEL_SNAPSHOT_PATH")
    if override:
        return os.path.abspath(os.path.expanduser(override))
    return os.path.join(plugin_data_dir(), "usage-snapshot.json")


def write_snapshot(info):
    """写标准 rate-limit 快照：{"updated_at", "five_hour", "seven_day"}。

    字段口径与 Claude Code 的 rate_limits 一致，claude-hud 的
    display.externalUsagePath 直接读这个文件来显示 5 小时与 7 天窗口。
    """
    five_hour = {
        "used_percentage": round(100.0 - info["remaining_percent"], 1),
        "resets_at": _iso(info.get("reset_at")),
    }
    weekly_remaining = info.get("weekly_remaining_percent")
    seven_day = {
        "used_percentage": None if weekly_remaining is None else round(100.0 - weekly_remaining, 1),
        "resets_at": _iso(info.get("weekly_reset_at")),
    }
    payload = {
        "updated_at": datetime.now().astimezone().isoformat(),
        "five_hour": five_hour,
        "seven_day": seven_day,
    }
    path = snapshot_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = "%s.%d.tmp" % (path, os.getpid())
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception as exc:
        sys.stderr.write("%s 快照写入失败：%s\n" % (MARKER, exc))
        return None
    return path


def _iso(millis):
    if not millis:
        return None
    return datetime.fromtimestamp(millis / 1000.0).astimezone().isoformat()


def heartbeat_path():
    return os.path.join(plugin_data_dir(), "heartbeat")


def touch_heartbeat():
    """hook 每次运行时打一个心跳，后台刷新进程据此判断是否还有会话在用。"""
    try:
        with open(heartbeat_path(), "w", encoding="utf-8") as fh:
            fh.write(str(time.time()))
    except Exception:
        pass


def idle_seconds():
    """距离上一次 hook 活动过去了多少秒；没有心跳文件时返回 0。"""
    try:
        with open(heartbeat_path(), "r", encoding="utf-8") as fh:
            return max(0.0, time.time() - float(fh.read().strip()))
    except Exception:
        return 0.0


def _lock_holder_alive(run_lock):
    """运行锁里记录的进程是否还活着。

    锁文件里存的是持锁进程自己的 pid。进程被强杀（SIGKILL）时信号处理跑不到，
    锁和 pid 文件都会留下——只看「锁在不在」会把这种残留当成「有进程在跑」，
    于是后台刷新进程永远起不来。
    """
    try:
        with open(run_lock, "r", encoding="utf-8") as fh:
            pid = int(fh.read().strip())
    except Exception:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _acquire_run_lock(run_lock):
    """抢后台刷新进程的运行锁。抢不到返回 False（已经有别的刷新进程在跑）。

    先把 pid 写进临时文件，再用 link 原子地建锁：用 O_EXCL 建空文件再写 pid
    中间有个空窗，那个窗口里另一个进程读到空文件会以为持锁者已死，把锁删掉
    自己拿一份——几个会话同时启动就会一起拉起好几个刷新进程，抢同一个快照、
    抢同一个采样文件。
    """
    for attempt in range(2):
        tmp = "%s.%d.tmp" % (run_lock, os.getpid())
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(str(os.getpid()))
            try:
                os.link(tmp, run_lock)
            finally:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            return True
        except FileExistsError:
            if attempt == 0 and _lock_holder_alive(run_lock):
                return False
            # 锁里的进程已经死了（上次被强杀留下的残留），清掉再来一次
            try:
                os.remove(run_lock)
            except Exception:
                pass
        except Exception:
            return False
    return False


def refresh_loop():
    """后台守护循环：定期刷新快照，供 claude-hud 的 externalUsagePath 读取。

    claude-hud 的 externalUsageFreshnessMs 默认 5 分钟，快照过期就不再显示，
    因此需要一个持续刷新的进程。用法：quota_sentinel.py --refresh-loop

    空闲超过 idle_timeout 秒没有任何 hook 活动就自行退出，避免插件停用后进程残留。
    """
    interval = float(os.environ.get("QUOTA_SENTINEL_REFRESH_INTERVAL", DEFAULT_REFRESH_INTERVAL))
    idle_timeout = float(os.environ.get("QUOTA_SENTINEL_REFRESH_IDLE_TIMEOUT", DEFAULT_REFRESH_IDLE_TIMEOUT))
    # 独占一个运行锁：多个 session 同时启动时，可能有多个刷新进程被拉起来。
    # O_EXCL 保证只有一个能拿到锁，其余立刻退出——否则几个进程一起打配额接口，
    # 白白多花配额还抢同一个快照文件。
    #
    # 进程被强杀（SIGKILL）时信号处理跑不到，锁文件会留下，之后再也起不来。
    # 所以拿不到锁时先看锁里的 pid 还活着没有：死了就清掉锁再来一次。
    run_lock = refresher_pid_path() + ".run"
    if not _acquire_run_lock(run_lock):
        sys.stderr.write("%s 已有刷新进程在跑，本进程退出\n" % MARKER)
        return 0
    # 自己登记 pid：手动起这个进程时也要能被下次 hook 认出来，
    # 否则 hook 看到旧 pid 已死会再拉一个，变成两个刷新进程。
    try:
        with open(refresher_pid_path(), "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()))
    except Exception:
        pass

    # 进程被杀时锁文件会留下，下次就再也起不来。退出时清掉。
    def _cleanup(*_args):
        for path in (refresher_pid_path(), run_lock):
            try:
                os.remove(path)
            except Exception:
                pass
        os._exit(0)

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        try:
            signal.signal(sig, _cleanup)
        except Exception:
            pass
    ticks = 0
    while True:
        ticks += 1
        if ticks % 60 == 0:  # 大约一小时清一次过期的会话状态
            prune_session_states()
        # 退出条件：既没有 hook 活动，也没有活着的会话。
        # 只看心跳的话，workflow 跑超过两小时（期间没有任何 hook 事件）就会误退出，
        # 状态栏的额度数字不再更新，采样也断了，消耗速率就预测不出来。
        if idle_seconds() > idle_timeout and not live_session_pids():
            sys.stderr.write("%s 长时间空闲，后台刷新进程退出\n" % MARKER)
            try:
                os.remove(refresher_pid_path())
            except Exception:
                pass
            try:
                os.remove(run_lock)
            except Exception:
                pass
            return 0
        try:
            env = load_settings()
            info, provider, error = query_quota(env)
            if error:
                sys.stderr.write("%s 刷新失败：%s\n" % (MARKER, error))
            else:
                write_snapshot(info)
                now = time.time()
                # 后台进程是最稳定的采样源：每 refresh_interval 秒一条，
                # 速率预测靠这些样本算历史消耗。
                record_sample(info, now)
                state = read_state()
                state.update({
                    "last_check_at": now,
                    "last_provider": provider,
                    "last_remaining_percent": info["remaining_percent"],
                    "last_reset_at": info.get("reset_at"),
                    "last_weekly_remaining_percent": info.get("weekly_remaining_percent"),
                    "last_weekly_reset_at": info.get("weekly_reset_at"),
                    "last_label": info.get("label"),
                    "last_error": None,
                })
                write_state(state)
        except Exception as exc:
            sys.stderr.write("%s 刷新异常：%s\n" % (MARKER, exc))
        time.sleep(interval)


def statusline_command(quota_only=False):
    """给 statusLine 用：读缓存快照输出一行，不联网，保证渲染不卡顿。

    statusLine 每次刷新界面都会执行，不能在这里发网络请求；
    数据由 hook 定期写入快照文件。

    每个窗口画一条进度条，填充部分 = 已消耗的额度，配上已用百分比。
    光看「剩 92%」不容易判断消耗了多少，条形一眼能看出用了多少。

    quota_only=True 时只输出配额片段（不带「配额」前缀），供 statusline.sh
    拼进 claude-hud 的输出行里。
    """
    path = snapshot_path()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return 0
    five = data.get("five_hour") or {}
    seven = data.get("seven_day") or {}
    five_used = five.get("used_percentage")
    seven_used = seven.get("used_percentage")
    if five_used is None and seven_used is None:
        return 0
    chunks = []
    if five_used is not None:
        chunks.append("5h %s %.0f%%%s" % (
            _bar(five_used), five_used, _reset_hint(five.get("resets_at"))))
    if seven_used is not None:
        chunks.append("1周 %s %.0f%%%s" % (
            _bar(seven_used), seven_used, _reset_hint(seven.get("resets_at"))))
    age = _snapshot_age(data)
    if age is not None:
        hint = _age_hint(age)
        if hint:
            chunks.append(hint)
    text = " | ".join(chunks)
    print(text if quota_only else "配额 " + text)
    return 0


def _snapshot_age(data):
    """快照写了多久以前（秒）。读不出返回 None。"""
    updated = data.get("updated_at")
    if not updated:
        return None
    try:
        target = datetime.fromisoformat(str(updated).replace("Z", "+00:00"))
    except Exception:
        return None
    return max(0, int(time.time() - target.timestamp()))


def _age_hint(age_seconds):
    """快照年龄的提示。数据旧了就标出来，免得看着像实时值。"""
    if age_seconds < 120:
        return ""
    if age_seconds < 300:
        return "\033[33m(%d 秒前)\033[0m" % age_seconds
    return "\033[31m(%d 分钟前)\033[0m" % (age_seconds // 60)


BAR_WIDTH = 10


def _bar(used_percent):
    """画一条进度条：填充部分 = 已消耗的额度，按用量着色。

    用量低时绿色，接近上限变黄，接近耗尽变红——颜色本身就是一眼能看的信号。
    """
    try:
        used = float(used_percent)
    except (TypeError, ValueError):
        return ""
    used = max(0.0, min(100.0, used))
    filled = int(round(used / 100.0 * BAR_WIDTH))
    if used >= 80.0:
        color = "\033[31m"   # 红：接近耗尽
    elif used >= 50.0:
        color = "\033[33m"   # 黄：过半
    else:
        color = "\033[32m"   # 绿：宽裕
    return "%s%s%s%s" % (color, "█" * filled, "░" * (BAR_WIDTH - filled), "\033[0m")


def _reset_hint(resets_at):
    """恢复时刻的紧凑写法：3h20m / 2d4h。读不出就不显示。"""
    if not resets_at:
        return ""
    try:
        target = datetime.fromisoformat(str(resets_at).replace("Z", "+00:00"))
    except Exception:
        return ""
    seconds = target.timestamp() - time.time()
    if seconds <= 0:
        return " (已恢复)"
    minutes = int(seconds // 60)
    if minutes < 60:
        return " (%dm)" % minutes
    hours, rest = divmod(minutes, 60)
    if hours < 24:
        return " (%dh%dm)" % (hours, rest)
    days, rest_hours = divmod(hours, 24)
    return " (%dd%dh)" % (days, rest_hours)


def check_command():
    """手动查询当前额度并打印结果。"""
    env = load_settings()
    info, provider, error = query_quota(env)
    if error:
        print("[quota-sentinel] %s" % error)
        return 1
    print("[quota-sentinel] %s" % info["label"])
    print("  5 小时限额剩余：%.1f%%（%s）" % (
        info["remaining_percent"],
        "已耗尽" if info.get("exhausted") else "正常",
    ))
    print("  预计恢复时刻：%s" % format_reset(info))
    weekly = info.get("weekly_remaining_percent")
    if weekly is not None:
        print("  周限额剩余：%.1f%%" % weekly)
        print("  周限额重置：%s" % format_weekly_reset(info))
    else:
        print("  周限额剩余：接口未提供")
    write_snapshot(info)
    print_registered_tasks()
    return 0


def print_registered_tasks():
    """列出本插件已登记的定时任务。

    命令说明里承诺了「已登记的配额恢复定时任务」，这里把它兑现。
    只列本插件的；别的插件或用户自己登记的任务不关我们的事。

    任务文件在项目根下。这里按当前目录定位项目根，不用 state 里记的那个——
    state.json 是全局单份，多项目共用，里面记的 project_root 会被最后写入的
    会话覆盖，在 A 项目里跑就会列出 B 项目的任务。
    """
    root = project_root_from_hook({})
    path = tasks_file(root)
    tasks = [t for t in read_tasks(path) if isinstance(t, dict) and t.get("plugin") == PLUGIN_NAME]
    if not tasks:
        return
    print("  已登记的定时任务：")
    for task in tasks:
        cron = task.get("cron") or "?"
        print("    %s（cron %s）" % (task.get("id") or "?", cron))


def build_prompt(info, remaining, reset_text, window_name="5 小时"):
    """定时任务触发时交给 Claude 的提示。

    这里不能写死脚本的绝对路径：插件装在 ~/.claude/plugins/cache/<市场>/<插件>/<版本>/
    scripts/ 下，版本号一变（0.4.0 → 0.5.0）旧路径就不存在了，而这条任务是之前登记的。
    所以改用插件命令——命令由 Claude Code 解析，指向当前装着的版本。
    """
    return (
        "%s %s 的 %s 限额预计已于 %s 恢复（登记时剩余额度 %.1f%%）。"
        "请用 `/quota-sentinel:quota` 命令重新查询当前额度："
        "若该额度已恢复（剩余百分比高于阈值且状态正常），提示用户可以继续此前因限额中断的任务；"
        "若仍处于耗尽状态，说明当前剩余百分比与下一次恢复时间，不要擅自重跑用户的任务。"
        % (MARKER, info["label"], window_name, reset_text, remaining)
    )


def emit_hook_message(text):
    """通过 hook 的 systemMessage 字段把提醒直接显示给用户。

    Claude Code 的 hook 契约里 systemMessage 是「Display a message to the user」，
    SessionStart / UserPromptSubmit 都会在会话里直接显示。
    """
    try:
        sys.stdout.write(json.dumps({"systemMessage": text}, ensure_ascii=False))
        sys.stdout.flush()
    except Exception:
        pass


def refresher_pid_path():
    return os.path.join(plugin_data_dir(), "refresher.pid")


def refresher_running():
    """后台刷新进程是否还活着。"""
    try:
        with open(refresher_pid_path(), "r", encoding="utf-8") as fh:
            pid = int(fh.read().strip())
    except Exception:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def start_refresher():
    """拉起后台刷新进程，让快照持续更新（供 claude-hud 状态栏显示）。

    用法：python3 quota_sentinel.py --refresh-loop
    已在运行则不重复拉起。

    pid 文件由子进程自己写（refresh_loop 启动时登记），父进程不写——
    两边都写会互相覆盖，pid 文件里的 pid 就不一定是真正在跑的那个。

    多个 session 同时启动时，hook 会并发跑。单纯「读 pid 文件判断」有竞态：
    两个 hook 都读到「没在跑」就都去拉一个进程。这里用 O_EXCL 原子创建锁文件互斥。
    """
    if os.environ.get("QUOTA_SENTINEL_NO_REFRESHER"):
        return None
    if refresher_running():
        return None
    script = os.path.abspath(__file__)
    # 子进程用 O_EXCL 抢 .run 锁。上次进程被强杀时这个锁会残留，
    # 子进程就永远抢不到——这里先看锁里的 pid 死没死，死了就清掉。
    run_lock = refresher_pid_path() + ".run"
    if os.path.exists(run_lock) and not _lock_holder_alive(run_lock):
        try:
            os.remove(run_lock)
        except Exception:
            pass
    # 抢锁：O_EXCL 保证只有一个进程能创建成功。
    lock_path = refresher_pid_path() + ".lock"
    try:
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return None  # 别的 hook 正在拉起
    except Exception:
        lock_fd = None
    try:
        if refresher_running():
            return None
        try:
            proc = subprocess.Popen(
                [sys.executable, script, "--refresh-loop"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                start_new_session=True,  # 脱离 hook 进程的生命周期
            )
        except Exception as exc:
            sys.stderr.write("%s 后台刷新进程启动失败：%s\n" % (MARKER, exc))
            return None
        # 等子进程自己登记 pid，否则紧接着来的下一个 hook 会看不到「已在跑」而重复拉起。
        for _ in range(20):
            if refresher_running():
                break
            time.sleep(0.1)
        return proc.pid
    finally:
        # 锁只保护「拉起」这一小段，拉完就放。
        if lock_fd is not None:
            try:
                os.close(lock_fd)
                os.remove(lock_path)
            except Exception:
                pass


def plugin_version():
    """从插件清单读版本号；读不到就当未知。"""
    manifest = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            ".claude-plugin", "plugin.json")
    try:
        with open(manifest, "r", encoding="utf-8") as fh:
            return json.load(fh).get("version") or "unknown"
    except Exception:
        return "unknown"


def main():
    if "-h" in sys.argv or "--help" in sys.argv:
        # 用法得先打出来再谈别的：help 不该去读 stdin，更不该跑一遍 hook。
        sys.stdout.write(USAGE)
        return 0
    if "--version" in sys.argv:
        sys.stdout.write("%s %s\n" % (PLUGIN_NAME, plugin_version()))
        return 0
    unknown = [arg for arg in sys.argv[1:]
               if _looks_like_flag(arg) and arg not in KNOWN_FLAGS]
    if unknown:
        sys.stderr.write("未知参数：%s\n\n" % " ".join(unknown))
        sys.stderr.write(USAGE)
        return 2
    if "--check" in sys.argv:
        return check_command()
    if "--decisions" in sys.argv:
        return decisions_command(sys.argv)
    if "--statusline" in sys.argv or "--quota-only" in sys.argv:
        return statusline_command(quota_only="--quota-only" in sys.argv)
    if "--refresh-loop" in sys.argv:
        refresh_loop()
        return 0

    event = None
    if "--session-start" in sys.argv:
        event = "SessionStart"
    elif "--prompt-submit" in sys.argv:
        event = "UserPromptSubmit"
    elif "--stop" in sys.argv:
        event = "Stop"

    try:
        raw = sys.stdin.read()
    except Exception:
        raw = ""
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        payload = {}

    if event is None:
        event = payload.get("hook_event_name") or "SessionStart"
    if event not in ("SessionStart", "UserPromptSubmit", "Stop"):
        return 0

    session_id = payload.get("session_id") or ""
    project_root = project_root_from_hook(payload)

    # 打心跳并确保后台刷新进程在跑，让 claude-hud 状态栏的配额持续保持新鲜。
    touch_heartbeat()
    start_refresher()

    state = read_state()
    session_state = read_session_state(project_root, session_id)
    now = time.time()

    def record(**fields):
        """把这一次的判定写进日志。

        事后查「这个会话为什么没登记提醒」「它登记过又为什么撤了」全靠这条日志。
        """
        entry = {
            "ts": now,
            "time": datetime.fromtimestamp(now).astimezone().strftime("%m-%d %H:%M:%S"),
            "event": event,
            "session": session_id,
            "project": project_root,
            "pid": os.getpid(),
            "transcript": payload.get("transcript_path"),
        }
        entry.update(fields)
        append_decision(entry)

    # 记下这次会话的 Claude Code 主进程号（hook 是 Claude Code 直接拉起来的，
    # 父进程就是它自己）。workflow 跑很久没有 hook 事件时，后台刷新进程靠它判断
    # 「还有会话在用」；判断别的会话是死是活也靠它。
    session_state["pid"] = os.getppid()
    session_state["started"] = _proc_start_of(os.getppid())
    session_state["session_id"] = session_id
    write_session_state(project_root, session_id, session_state)

    if _prune_session_task(session_state, project_root):
        write_session_state(project_root, session_id, session_state)
    interval = float(os.environ.get("QUOTA_SENTINEL_RECHECK_INTERVAL", DEFAULT_RECHECK_INTERVAL))
    threshold = float(os.environ.get("QUOTA_SENTINEL_THRESHOLD", DEFAULT_THRESHOLD_PERCENT))

    # UserPromptSubmit 与 Stop 做节流，避免每次提问/每轮回答都打一次配额接口。
    # 节流键按「事件 + 会话」分开存在本会话自己的状态文件里。以前全机共用一个键，
    # 三个后果：会话开始后的 30 分钟里 Stop 一句话都不说（SessionStart 刚写上这个键）；
    # 任意一场会话启动会让别的项目也闭嘴半小时；接口失败一次也写这个键，
    # 等于一次抖动换 30 分钟静默。
    checks = session_state.get("checks") or {}
    if event in ("UserPromptSubmit", "Stop"):
        last = float(checks.get(event) or 0)
        if now - last < interval:
            record(action="跳过（节流）",
                   note="距上次检查 %.0f 秒，节流窗口 %d 秒" % (now - last, interval))
            return 0
        # 接口刚失败过：只挡一分钟，别把正常路径也堵上
        failed_at = float(session_state.get("error_at") or 0)
        if now - failed_at < ERROR_RETRY_INTERVAL:
            record(action="跳过（接口刚失败）",
                   note="距上次接口失败 %.0f 秒" % (now - failed_at))
            return 0

    env = load_settings()
    info, provider, error = query_quota(env)
    if error:
        state["last_check_at"] = now
        state["last_error"] = error
        write_state(state)
        # 接口失败只记一个短窗口的错，别写进正常节流键：
        # 一次抖动换来半小时静默，比再查一次接口亏得多。
        session_state["error_at"] = now
        write_session_state(project_root, session_id, session_state)
        record(action="查询失败", note=error)
        sys.stderr.write("[quota-sentinel] %s\n" % error)
        return 0

    reset_at = info.get("reset_at")
    remaining = info["remaining_percent"]
    state.update({
        "last_check_at": now,
        "last_provider": provider,
        "last_remaining_percent": remaining,
        "last_reset_at": reset_at,
        "last_weekly_remaining_percent": info.get("weekly_remaining_percent"),
        "last_weekly_reset_at": info.get("weekly_reset_at"),
        "last_label": info.get("label"),
        "last_error": None,
    })
    write_state(state)
    checks = session_state.get("checks") or {}
    checks[event] = now
    session_state["checks"] = checks
    write_session_state(project_root, session_id, session_state)
    write_snapshot(info)
    samples = record_sample(info, now)

    # 判定：优先用预测（「这个窗口重置前会不会耗尽」），剩余百分比阈值兜底。
    will_exhaust, reason = predict_exhaustion(samples, info, now)
    five_hour_low = will_exhaust or remaining <= threshold or info.get("exhausted")
    # 周桶也要参与判定。周额度用完的话，用户会被拒到周窗口重置（最长好几天），
    # 光盯着 5 小时那个桶会以为一切正常——什么提醒都不登记，什么话都不说。
    weekly_remaining = info.get("weekly_remaining_percent")
    weekly_low = bool(info.get("weekly_exhausted")) or (
        weekly_remaining is not None and weekly_remaining <= threshold)
    near_limit = five_hour_low or weekly_low

    # 判定日志里要有的公共部分：额度、速率、预测。
    rate_value, rate_basis = consumption_rate(samples, now)
    quota_info = {
        "five_hour_remaining": remaining,
        "weekly_remaining": weekly_remaining,
        "exhausted": bool(info.get("exhausted")),
        "weekly_exhausted": bool(info.get("weekly_exhausted")),
        "reset_at": reset_at,
        "weekly_reset_at": info.get("weekly_reset_at"),
    }
    rate_info = {"value": rate_value, "basis": rate_basis}

    if not near_limit:
        # 额度不会耗尽（或已恢复）。先撤掉已经到期的同插件任务：一次性任务过期不补跑，
        # 留着只是死条目，而且用户等的那条提醒永远不会有——所以撤掉时要把当前额度告诉他。
        stale = withdraw_expired_tasks(project_root, session_id)
        # 本会话登记的提醒任务同样撤销。不撤销的话，那个任务到点还会触发，
        # 提醒用户「额度可以恢复了」——而额度早就好了。
        mine = _session_task(session_state)
        # 本会话登记过提醒没有：上游可能已经把提醒投给别的会话，也可能先把它
        # 消费掉了。额度恢复时本会话要自己说一声，不能指望上游送到对的人手里。
        had_reminder = bool(session_state.get("reminded_cron"))
        if mine:
            withdraw_task(project_root, session_id, mine.get("id"))
        if mine or had_reminder:
            _forget_session_task(session_state)
        # 别的会话留下、而那个会话已经结束的任务：没人会认领它，也没人会撤它。
        # 额度都恢复了，这些就是过时的死条目，一并撤掉。
        orphans = _withdraw_dead_owners(project_root, session_id)
        write_session_state(project_root, session_id, session_state)
        record(action="额度充足，没登记提醒", quota=quota_info, rate=rate_info,
               prediction=will_exhaust, reason=reason,
               withdrawn={"过期": stale, "死会话的": orphans, "本会话登记过": had_reminder},
               task={"id": (mine or {}).get("id")})
        if had_reminder:
            message = ("%s %s。你之前登记过一条「额度恢复」的提醒，现在额度已经恢复，"
                       "可以继续之前中断的任务。"
                       % (MARKER, describe_quota(info)))
            sys.stderr.write(message + "\n")
            emit_hook_message(message)
        elif stale or orphans:
            message = ("%s %s。之前的定时提醒已经用不上了（过期未触发，或者登记它的会话"
                       "已经结束），已撤销；额度现在可用，可以继续之前中断的任务。"
                       % (MARKER, describe_quota(info)))
            sys.stderr.write(message + "\n")
            emit_hook_message(message)
        elif mine and event == "Stop":
            message = "%s %s。%s" % (MARKER, describe_quota(info), reason)
            sys.stderr.write(message + "\n")
            emit_hook_message(message)
        return 0

    # 登记到哪个窗口的重置时刻：5 小时优先（它先恢复）。
    if five_hour_low:
        target_reset_at = reset_at
        window_name = "5 小时"
        window_remaining = remaining
        window_reset_text = format_reset(info)
    else:
        target_reset_at = info.get("weekly_reset_at")
        window_name = "一周"
        window_remaining = weekly_remaining
        window_reset_text = format_weekly_reset(info)

    if not target_reset_at:
        record(action="没登记（接口没给恢复时刻）", quota=quota_info, rate=rate_info,
               prediction=will_exhaust, reason=reason, window=window_name)
        sys.stderr.write("[quota-sentinel] 额度接近上限但接口未给出恢复时刻，无法登记定时任务\n")
        return 0

    lead = target_reset_at / 1000.0 - now
    if lead < DEFAULT_MIN_LEAD_SECONDS:
        # 恢复就在眼前，登不上任务也无所谓——但要把「还有多久恢复」告诉用户，
        # 别让他干等着。
        message = ("%s %s。%s 额度 %.0f 秒后恢复，本轮不再登记定时任务。"
                   % (MARKER, describe_quota(info), window_name, lead))
        record(action="没登记（马上就恢复了）", quota=quota_info, rate=rate_info,
               prediction=will_exhaust, reason=reason, window=window_name,
               note="%.0f 秒后恢复" % lead)
        sys.stderr.write(message + "\n")
        emit_hook_message(message)
        return 0

    cron, target = build_cron(target_reset_at)
    if cron is None:
        record(action="没登记（cron 算不出来）", quota=quota_info, rate=rate_info,
               prediction=will_exhaust, reason=reason, window=window_name)
        return 0

    prompt = build_prompt(info, window_remaining, window_reset_text, window_name)
    mine = _session_task(session_state)

    if event == "Stop":
        # Stop 跑在会话运行中，这一轮结束后会话就结束了。
        # 现在写进任务文件的任务，这一场的调度器接不住（它只在会话启动时接管），
        # 但下一场会话会把它接过来——所以照样登记，别让提醒就这么丢了。
        # 会话开始时就登记过、恢复时刻也没变的，那条不用再动。
        if mine and mine.get("cron") == cron:
            record(action="沿用已登记的提醒", quota=quota_info, rate=rate_info,
                   prediction=will_exhaust, reason=reason, window=window_name,
                   task={"id": mine.get("id"), "cron": cron,
                         "owner": session_id, "window": window_name})
            return 0
        action, task_id = upsert_task(project_root, session_id, cron, prompt)
        if action in ("created", "unchanged"):
            if _task_owner(project_root, task_id) == session_id:
                _remember_session_task(session_state, task_id, cron)
                write_session_state(project_root, session_id, session_state)
        if action == "failed":
            message = (
                "%s %s 限额接近耗尽：%s（%s）。任务文件正被别的地方占用，"
                "提醒这次没能登记上；下次开始会话时会再试一次。"
                % (MARKER, window_name, describe_quota(info), reason)
            )
        else:
            message = (
                "%s %s 限额接近耗尽：%s（%s）。已登记定时任务 %s，将于 %s 提醒你"
                "确认额度是否恢复；这一场会话结束后由下一场接手，到点会送达。"
                % (MARKER, window_name, describe_quota(info), reason, task_id,
                   target.strftime("%Y-%m-%d %H:%M:%S"))
            )
        record(action="登记失败（任务文件被占）" if action == "failed" else "登记提醒（Stop）",
               quota=quota_info, rate=rate_info, prediction=will_exhaust, reason=reason,
               window=window_name,
               task={"id": task_id, "cron": cron, "owner": session_id,
                     "window": window_name},
               note="这一场接不住，下一场会话接手后送达")
        sys.stderr.write(message + "\n")
        emit_hook_message(message)
        return 0

    if event == "UserPromptSubmit":
        # 同样跑在会话运行中，新写的任务接不住。但本会话若已登记过任务，
        # 而窗口重置时刻变了（服务商调整了窗口），那条已有任务的 cron 要跟着改——
        # 改的是已存在的任务文件内容，不是新增，调度器仍会认领。
        if not mine:
            message = (
                "%s %s 限额接近耗尽：%s（%s）。"
                "本会话已在运行中，此时登记的定时任务不会被调度器接管，"
                "提醒将在你下次开始会话时登记。"
                % (MARKER, window_name, describe_quota(info), reason)
            )
            record(action="只提示（等下一场会话登记）", quota=quota_info, rate=rate_info,
                   prediction=will_exhaust, reason=reason, window=window_name)
            sys.stderr.write(message + "\n")
            emit_hook_message(message)
            return 0
        if mine.get("cron") == cron:
            record(action="沿用已登记的提醒", quota=quota_info, rate=rate_info,
                   prediction=will_exhaust, reason=reason, window=window_name,
                   task={"id": mine.get("id"), "cron": cron,
                         "owner": session_id, "window": window_name})
            return 0
        # cron 变了：交给下面 upsert_task 就地改那条任务的 cron。
        # 这里不能先撤掉重建——换 id 的新任务是运行中写进去的，调度器不认领，
        # 永远投递不了。

    action, task_id = upsert_task(project_root, session_id, cron, prompt)
    owner_now = _task_owner(project_root, task_id) if task_id else None
    if action in ("created", "unchanged"):
        # 只记自己真拥有的那条：
        # - 接管走的是 unchanged，接管之后 owner 已经换成当前会话，要记
        #   （不记的话额度恢复时撤不掉，用户会在额度早就好了之后还被提醒一次）；
        # - 沿用别的活会话那条任务时不能记成自己的，不然额度一恢复，本会话的 Stop
        #   会把对方还在等的提醒撤掉。
        if owner_now == session_id:
            _remember_session_task(session_state, task_id, cron)
            write_session_state(project_root, session_id, session_state)
    if action == "created":
        record(action="登记提醒", quota=quota_info, rate=rate_info,
               prediction=will_exhaust, reason=reason, window=window_name,
               task={"id": task_id, "cron": cron, "owner": owner_now,
                     "window": window_name})
    elif action == "unchanged":
        record(action="沿用本会话已登记的提醒" if owner_now == session_id
               else "沿用别的会话的提醒（没抢）",
               quota=quota_info, rate=rate_info, prediction=will_exhaust,
               reason=reason, window=window_name,
               task={"id": task_id, "cron": cron, "owner": owner_now,
                     "window": window_name})
    if action == "created":
        message = (
            "%s %s 限额接近耗尽：%s（%s）。已登记定时任务 %s，将于 %s 自动提醒你确认额度是否恢复。"
            % (MARKER, window_name, describe_quota(info), reason, task_id,
               target.strftime("%Y-%m-%d %H:%M:%S"))
        )
        sys.stderr.write(message + "\n")
        emit_hook_message(message)
    elif action == "failed":
        # 没登记上要说一声：用户等着那条提醒，悄悄失败他只会以为插件坏了。
        message = ("%s 任务文件正被别的地方占用，提醒这次没能登记上；"
                   "下次开始会话时会再试一次。" % MARKER)
        record(action="登记失败（任务文件被占）", quota=quota_info, rate=rate_info,
               prediction=will_exhaust, reason=reason, window=window_name)
        sys.stderr.write(message + "\n")
        emit_hook_message(message)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # 插件不得打断会话
        sys.stderr.write("[quota-sentinel] 未处理异常：%s\n" % exc)
        sys.exit(0)
