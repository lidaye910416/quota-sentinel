#!/usr/bin/env python3
"""quota-sentinel：读取当前大模型的 5 小时限额，估算恢复时刻并在 Claude Code 定时任务队列里登记一次性提醒。

机制依据（claude.exe v2.1.337 逐字核实）：
- 定时任务落盘在 <projectRoot>/.claude/scheduled_tasks.json；运行中的 Claude Code 用 chokidar 监听该文件，
  写入后会自动重载，无需重启会话（无感）。
  但监听器只在「会话启动时该文件里已有任务」的情况下才挂上——所以本插件的 SessionStart hook
  必须在调度器启动之前写任务（本插件正是这样做的），中途新写的任务要等下一次会话才被接管。
- 一次性任务用 5 段 cron 表达，one-shot 命中判定要求「月/日/时/分」四项同时精确匹配，
  因此统一写成 "分 时 日 月 *"，并避开分钟数为 30 的倍数（那会引入最多 90 秒提前触发）。
- 任务字段白名单：id / cron / prompt / createdAt 必填；可选 lastFiredAt / recurring / permanent /
  createdBySessionId / createdByPid / createdByProcStart / createdInProject / createdUnderSignIn /
  plugin / maxAgeMs。绝不写 createdUnderSignIn——写了会被判为「其他登录态」而永不执行。
- createdBySessionId 必须等于当前会话 session id（hook stdin 的 session_id），任务才会在本会话被认领执行。
  缺这个字段时归属判定直接返回 false，任务永远不触发。Claude Code 认领后会补上 createdByPid
  与 createdByProcStart（自己的进程号与启动时刻）。
- plugin 字段必须满足「非空字符串、长度 ≤ 256、无控制字符」，否则整条任务被跳过。
"""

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

DEFAULT_THRESHOLD_PERCENT = 20.0  # 5 小时桶剩余百分比 ≤ 该值即判定「快到期」
DEFAULT_MIN_LEAD_SECONDS = 180  # 距恢复时刻不足该秒数则本轮不登记
DEFAULT_RECHECK_INTERVAL = 1800  # UserPromptSubmit 复查节流间隔（秒）
DEFAULT_REFRESH_INTERVAL = 60  # 后台刷新循环间隔（秒）。与状态栏的 refreshInterval 对齐：
# 间隔越短，各 session 读到同一份快照的机会越大（读到不同快照就会显示差几个百分点）
DEFAULT_REFRESH_IDLE_TIMEOUT = 7200  # 后台刷新进程空闲退出阈值（秒）
STALE_TASK_MS = 24 * 3600 * 1000  # 其它会话遗留任务的清理阈值（24 小时）
HTTP_TIMEOUT = 8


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
    """
    base = os.path.join(os.path.expanduser("~"), ".claude", "plugin-data", "quota-sentinel")
    try:
        os.makedirs(base, exist_ok=True)
    except Exception:
        pass
    return base


def state_path():
    return os.path.join(plugin_data_dir(), "state.json")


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
    """Claude Code 写任务文件时会持有 .claude/scheduled_tasks.lock，锁里带 pid。"""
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


def upsert_task(project_root, session_id, cron, prompt):
    """登记本插件的一次性任务，返回 (动作, 任务id)。

    动作取值：created / unchanged / failed。
    幂等规则：本会话已登记过同一 cron 则保持不变；本会话的旧任务会被替换掉；
    其它会话登记的任务只在明显过期后清理，避免影响仍在运行的会话。
    """
    path = tasks_file(project_root)
    now_ms = int(time.time() * 1000)
    for attempt in range(5):
        if lock_is_held(path):
            time.sleep(0.3 * (attempt + 1))
            continue
        tasks = read_tasks(path)
        keep = []
        for task in tasks:
            if not (isinstance(task, dict) and task.get("plugin") == PLUGIN_NAME):
                keep.append(task)
                continue
            owner = task.get("createdBySessionId")
            same_owner = (owner == session_id) or (not session_id and not owner)
            if same_owner:
                if task.get("cron") == cron and not task.get("recurring"):
                    return "unchanged", task.get("id")
                continue  # 本会话的旧任务，重建
            created = task.get("createdAt")
            if isinstance(created, (int, float)) and now_ms - created > STALE_TASK_MS:
                continue  # 别的会话留下的过期任务
            keep.append(task)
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
        keep.append(task)
        try:
            write_tasks(path, keep)
        except Exception:
            time.sleep(0.3)
            continue
        return "created", task["id"]
    return "failed", None


def _session_tasks(state, project_root):
    """state 里某个项目下按会话记录的任务表。

    两层分组是必要的：state.json 是全局单份，多项目共用。
    只按会话分组的话，一个项目的清理会误删另一个项目的记录。
    """
    tasks = state.get("tasks")
    if not isinstance(tasks, dict):
        tasks = {}
        state["tasks"] = tasks
    per_project = tasks.get(project_root)
    if not isinstance(per_project, dict):
        per_project = {}
        tasks[project_root] = per_project
    return per_project


def _session_task(state, project_root, session_id):
    """本会话登记的任务记录，没有就返回 None。"""
    if not session_id:
        return None
    entry = _session_tasks(state, project_root).get(session_id)
    return entry if isinstance(entry, dict) else None


def _remember_session_task(state, project_root, session_id, task_id, cron):
    if not session_id:
        return
    _session_tasks(state, project_root)[session_id] = {"id": task_id, "cron": cron}


def _forget_session_task(state, project_root, session_id):
    if not session_id:
        return
    _session_tasks(state, project_root).pop(session_id, None)


def _prune_session_tasks(state, project_root):
    """清掉 state 里那些任务文件里已经不存在的记录。

    任务被 Claude Code 触发后会自动从文件里删掉，state 里的记录就成了过期的，
    留着会让撤销逻辑去找一个不存在的任务。

    只清当前项目的——别的项目的任务文件不在这个路径下，清了就是误删。
    """
    tasks = _session_tasks(state, project_root)
    if not tasks:
        return False
    alive = set(t.get("id") for t in read_tasks(tasks_file(project_root))
                if isinstance(t, dict))
    stale = [sid for sid, entry in tasks.items()
             if isinstance(entry, dict) and entry.get("id") not in alive]
    for sid in stale:
        tasks.pop(sid, None)
    return bool(stale)


def withdraw_task(project_root, session_id, task_id):
    """撤销本会话登记的提醒任务，返回是否真的删掉了。

    只删自己登记的：id 要匹配，且 createdBySessionId 等于本会话。
    没有 owner 的任务不删——那是别处登记的，动了是越权。
    """
    path = tasks_file(project_root)
    for _ in range(5):
        if lock_is_held(path):
            time.sleep(0.3)
            continue
        tasks = read_tasks(path)
        keep = []
        removed = False
        for task in tasks:
            if (isinstance(task, dict) and task.get("id") == task_id
                    and task.get("plugin") == PLUGIN_NAME
                    and task.get("createdBySessionId") == session_id):
                removed = True
                continue
            keep.append(task)
        if not removed:
            return False
        try:
            write_tasks(path, keep)
        except Exception:
            time.sleep(0.3)
            continue
        return True
    return False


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
    run_lock = refresher_pid_path() + ".run"
    try:
        lock_fd = os.open(run_lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(lock_fd)
    except FileExistsError:
        sys.stderr.write("%s 已有刷新进程在跑，本进程退出\n" % MARKER)
        return 0
    except Exception:
        pass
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
    while True:
        if idle_seconds() > idle_timeout:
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
                state = read_state()
                state.update({
                    "last_check_at": time.time(),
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


def build_prompt(info, remaining, reset_text):
    script = os.path.abspath(__file__)
    return (
        "%s %s 的 5 小时限额预计已于 %s 恢复（登记时剩余额度 %.1f%%）。"
        "请运行 `python3 \"%s\" --check` 重新查询当前额度："
        "若 5 小时桶已恢复（剩余百分比高于阈值且状态正常），提示用户可以继续此前因限额中断的任务；"
        "若仍处于耗尽状态，说明当前剩余百分比与下一次恢复时间，不要擅自重跑用户的任务。"
        % (MARKER, info["label"], reset_text, remaining, script)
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


def main():
    if "--check" in sys.argv:
        return check_command()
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
    if event not in ("SessionStart", "UserPromptSubmit"):
        return 0

    session_id = payload.get("session_id") or ""
    project_root = project_root_from_hook(payload)

    # 打心跳并确保后台刷新进程在跑，让 claude-hud 状态栏的配额持续保持新鲜。
    touch_heartbeat()
    start_refresher()

    state = read_state()
    now = time.time()
    if _prune_session_tasks(state, project_root):
        write_state(state)
    interval = float(os.environ.get("QUOTA_SENTINEL_RECHECK_INTERVAL", DEFAULT_RECHECK_INTERVAL))
    threshold = float(os.environ.get("QUOTA_SENTINEL_THRESHOLD", DEFAULT_THRESHOLD_PERCENT))

    # UserPromptSubmit 做节流，避免每次提问都打一次配额接口。
    if event == "UserPromptSubmit":
        last = float(state.get("last_check_at") or 0)
        if now - last < interval:
            return 0

    env = load_settings()
    info, provider, error = query_quota(env)
    if error:
        state["last_check_at"] = now
        state["last_error"] = error
        write_state(state)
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
    write_snapshot(info)

    near_limit = remaining <= threshold or info.get("exhausted")
    if not near_limit:
        # 额度已恢复：撤销本会话登记的提醒任务，并清掉 state 里的记录。
        # 不撤销的话，那个任务到点还会触发，提醒用户「额度可以恢复了」——而额度早就好了。
        mine = _session_task(state, project_root, session_id)
        if mine:
            withdraw_task(project_root, session_id, mine.get("id"))
            _forget_session_task(state, project_root, session_id)
            write_state(state)
        return 0

    if not reset_at:
        sys.stderr.write("[quota-sentinel] 额度接近上限但接口未给出恢复时刻，无法登记定时任务\n")
        return 0

    lead = reset_at / 1000.0 - now
    if lead < DEFAULT_MIN_LEAD_SECONDS:
        sys.stderr.write("[quota-sentinel] 距离恢复仅 %.0f 秒，本轮不登记定时任务\n" % lead)
        return 0

    cron, target = build_cron(reset_at)
    if cron is None:
        return 0

    prompt = build_prompt(info, remaining, format_reset(info))
    action, task_id = upsert_task(project_root, session_id, cron, prompt)
    if action == "created":
        _remember_session_task(state, project_root, session_id, task_id, cron)
        write_state(state)
        message = (
            "%s 5 小时限额接近耗尽：%s。已登记定时任务 %s，将于 %s 自动提醒你确认额度是否恢复。"
            % (MARKER, describe_quota(info), task_id, target.strftime("%Y-%m-%d %H:%M:%S"))
        )
        sys.stderr.write(message + "\n")
        emit_hook_message(message)
    elif action == "failed":
        sys.stderr.write("[quota-sentinel] 写入定时任务失败\n")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # 插件不得打断会话
        sys.stderr.write("[quota-sentinel] 未处理异常：%s\n" % exc)
        sys.exit(0)
