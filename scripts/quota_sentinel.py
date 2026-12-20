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
  没有租约进程号（还没被认领）时判不出来，按活着处理、不碰；那种任务到期时会被撤掉并告知用户。
- 「createdByPid 一直是 null」是复核里的观察，不是定论（null 也可能只是还没被认领），
  复核一第 3 问未验证——代码里按「未验证的观察」标注，别当结论用。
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
DEFAULT_RECHECK_INTERVAL = 1800  # hook 复查节流间隔（秒）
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
    """后台刷新进程写的配额状态。

    与 hook 侧的状态分开存：两边原来共用一个文件整体覆盖写，后台进程会用
    旧副本把 hook 刚写的字段（节流键、任务记录）抹掉。分成两个文件就没有
    这个竞争了。
    """
    return os.path.join(plugin_data_dir(), "quota-state.json")


def hook_state_path():
    """hook 侧的状态：节流键与已登记的任务记录。"""
    return os.path.join(plugin_data_dir(), "hook-state.json")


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


def read_hook_state():
    try:
        with open(hook_state_path(), "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def write_hook_state(state):
    try:
        with open(hook_state_path(), "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=2)
    except Exception:
        pass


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
    1. 同一窗口内跨度 ≥ MIN_RATE_SPAN_SECONDS 的采样差值——实测消耗速率，最准
    2. 窗口平均速率——(100 - 剩余) / 窗口已过时长，只有 MiniMax 给了 window_start 算得出来
    3. 算不出来 → (None, 说明)

    返回 None 表示算不出速率（消耗为 0，或样本不足且没有窗口起点）。
    """
    usable = [s for s in samples
              if isinstance(s, dict) and isinstance(s.get("t"), (int, float))]
    if len(usable) >= 2:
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
    current = out.stdout.strip()
    if not current:
        return None
    return current == recorded.strip()


def owner_session_alive(task, now_ms=None):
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

    没有进程号（上游还没认领过）：判不出来。如果这条任务已经存在超过
    ORPHAN_TASK_MS，那个会话多半在调度器认领它之前就死了 —— 这恰好是最常见的死法，
    按死了处理、接过来。owner 活着却一直没被认领，最多也就几秒
    （调度器一起来就认领），所以这个阈值取几分钟是安全的。
    """
    pid = task.get("createdByPid")
    if not isinstance(pid, int) or isinstance(pid, bool):
        # 还没被认领过：存在够久就当 owner 已经死了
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
        return False  # 进程确实没了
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
    幂等规则：
    - 本会话已登记过同一 cron → 保持不变（unchanged）。
    - 本会话的旧任务（cron 不同）→ 重建。
    - 别的会话留下的同插件任务按 cron 到期时刻处理：到期的整条丢弃（一次性任务过期
      不补跑，留着只是死条目）；没到期的接管——createdBySessionId 改成当前会话 id，
      去掉上游认领时补的租约键。接管后 cron 与本次相同就直接用这条（unchanged），
      避免同一个提醒响两次；cron 不同视为过期窗口，丢弃，由本次登记的那条取代。
    """
    path = tasks_file(project_root)
    now_ms = int(time.time() * 1000)
    for attempt in range(5):
        if lock_is_held(path):
            time.sleep(0.3 * (attempt + 1))
            continue
        tasks = read_tasks(path)
        keep = []
        others = []
        dirty = False
        unchanged_id = None
        for task in tasks:
            if not (isinstance(task, dict) and task.get("plugin") == PLUGIN_NAME):
                keep.append(task)
                continue
            owner = task.get("createdBySessionId")
            same_owner = (owner == session_id) or (not session_id and not owner)
            if same_owner:
                if (task.get("cron") == cron and not task.get("recurring")
                        and unchanged_id is None):
                    unchanged_id = task.get("id")
                    keep.append(task)
                else:
                    dirty = True  # 本会话的旧任务（或重复），重建
                continue
            others.append(task)
        for task in others:
            if cron_is_expired(task.get("cron"), task.get("createdAt"), now_ms):
                dirty = True  # 已到期：过期不补跑，留着只是死条目
                continue
            if owner_session_alive(task, now_ms):
                # 登记它的会话还活着，它自己的调度器会认领并投递 —— 不抢。
                if task.get("cron") != cron or not session_id:
                    # cron 不同 = 过期窗口；没有 session id = 接不了管（认领要看会话 id）。
                    # 两种都由本次登记的那条取代。
                    dirty = True
                    continue
                if unchanged_id is not None:
                    dirty = True  # 同 cron 已有，别让同一个提醒响两次
                    continue
                keep.append(task)  # 同 cron、归属还活着：沿用它，不再登记第二条
                unchanged_id = task.get("id")
                continue
            # 登记它的会话已经结束，没人能投递给 —— 接过来。到期时刻还没到，
            # 接过来才有机会响。
            if task.get("cron") != cron or not session_id:
                # cron 不同 = 过期窗口（窗口重置时刻挪了）；没有 session id = 接不了管
                #（上游认领看的是会话 id）。两种都由本次登记的那条取代。
                dirty = True
                continue
            if unchanged_id is not None:
                dirty = True  # 同 cron 已有，别让同一个提醒响两次
                continue
            # 接管：createdBySessionId 换成当前会话（上游认领的第一条件），
            # 删掉上游认领时补的租约键——那是它自己的凭据，留着会让「谁持有租约」变含糊。
            task = dict(task)
            task["createdBySessionId"] = session_id
            task.pop("createdByPid", None)
            task.pop("createdByProcStart", None)
            keep.append(task)
            unchanged_id = task.get("id")
            dirty = True
        if unchanged_id is not None:
            # 本会话已登记过同一 cron（或是刚接管的）：不新建，只在必要时把文件落盘。
            if dirty:
                try:
                    write_tasks(path, keep)
                except Exception:
                    time.sleep(0.3)
                    continue
            return "unchanged", unchanged_id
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

    两层分组是必要的：hook-state.json 是全局单份，多项目共用。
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
    """撤销本插件登记的提醒任务，返回是否真的删掉了。

    只删本插件的：plugin 字段必须是 PLUGIN_NAME。

    owner 不按 session id 严查：额度恢复往往是在**下一个**会话里被发现的，
    而新会话的 id 不同——按 id 严查就撤不掉上一会话登记的任务，那个任务到点
    还会触发，提醒用户「额度可以恢复了」，而额度早就好了。
    改用 createdInProject 限定范围：只撤当前项目下本插件登记的任务。
    任务 id 对不上就不动（别误删别的任务）。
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
                    and _same_project(task.get("createdInProject"), project_root)):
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
    for attempt in range(2):
        try:
            lock_fd = os.open(run_lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            # 把自己的 pid 写进锁文件：下次遇到残留锁时才能判断持锁进程死活。
            os.write(lock_fd, str(os.getpid()).encode("utf-8"))
            os.close(lock_fd)
            break
        except FileExistsError:
            if attempt == 0 and _lock_holder_alive(run_lock):
                sys.stderr.write("%s 已有刷新进程在跑，本进程退出\n" % MARKER)
                return 0
            # 锁里的进程已经死了（上次被强杀留下的残留），清掉再来一次
            try:
                os.remove(run_lock)
            except Exception:
                pass
        except Exception:
            break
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


def build_prompt(info, remaining, reset_text):
    """定时任务触发时交给 Claude 的提示。

    这里不能写死脚本的绝对路径：插件装在 ~/.claude/plugins/cache/<市场>/<插件>/<版本>/
    scripts/ 下，版本号一变（0.4.0 → 0.5.0）旧路径就不存在了，而这条任务是之前登记的。
    所以改用插件命令——命令由 Claude Code 解析，指向当前装着的版本。
    """
    return (
        "%s %s 的 5 小时限额预计已于 %s 恢复（登记时剩余额度 %.1f%%）。"
        "请用 `/quota-sentinel:quota` 命令重新查询当前额度："
        "若 5 小时桶已恢复（剩余百分比高于阈值且状态正常），提示用户可以继续此前因限额中断的任务；"
        "若仍处于耗尽状态，说明当前剩余百分比与下一次恢复时间，不要擅自重跑用户的任务。"
        % (MARKER, info["label"], reset_text, remaining)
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
    hook_state = read_hook_state()
    now = time.time()
    if _prune_session_tasks(hook_state, project_root):
        write_hook_state(hook_state)
    interval = float(os.environ.get("QUOTA_SENTINEL_RECHECK_INTERVAL", DEFAULT_RECHECK_INTERVAL))
    threshold = float(os.environ.get("QUOTA_SENTINEL_THRESHOLD", DEFAULT_THRESHOLD_PERCENT))

    # UserPromptSubmit 与 Stop 做节流，避免每次提问/每轮回答都打一次配额接口。
    # 节流键存在 hook 自己的状态文件里——后台刷新进程写的是另一份文件，
    # 共用一个文件时后台会用旧副本把这里刚写的节流键抹掉。
    if event in ("UserPromptSubmit", "Stop"):
        last = float(hook_state.get("last_hook_check_at") or 0)
        if now - last < interval:
            return 0

    env = load_settings()
    info, provider, error = query_quota(env)
    if error:
        state["last_check_at"] = now
        state["last_error"] = error
        write_state(state)
        hook_state["last_hook_check_at"] = now
        write_hook_state(hook_state)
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
    hook_state["last_hook_check_at"] = now
    write_hook_state(hook_state)
    write_snapshot(info)
    samples = record_sample(info, now)

    # 判定：优先用预测（「这个窗口重置前会不会耗尽」），剩余百分比阈值兜底。
    will_exhaust, reason = predict_exhaustion(samples, info, now)
    near_limit = will_exhaust or remaining <= threshold or info.get("exhausted")

    if not near_limit:
        # 额度不会耗尽（或已恢复）。先撤掉已经到期的同插件任务：一次性任务过期不补跑，
        # 留着只是死条目，而且用户等的那条提醒永远不会有——所以撤掉时要把当前额度告诉他。
        stale = withdraw_expired_tasks(project_root, session_id)
        # 本会话登记的提醒任务同样撤销。不撤销的话，那个任务到点还会触发，
        # 提醒用户「额度可以恢复了」——而额度早就好了。
        mine = _session_task(hook_state, project_root, session_id)
        if mine:
            withdraw_task(project_root, session_id, mine.get("id"))
            _forget_session_task(hook_state, project_root, session_id)
            write_hook_state(hook_state)
        if stale:
            message = ("%s %s。之前登记的定时提醒已过期未触发，已撤销；"
                       "额度现在可用，可以继续之前中断的任务。"
                       % (MARKER, describe_quota(info)))
            sys.stderr.write(message + "\n")
            emit_hook_message(message)
        elif mine and event == "Stop":
            message = "%s %s。%s" % (MARKER, describe_quota(info), reason)
            sys.stderr.write(message + "\n")
            emit_hook_message(message)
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
    mine = _session_task(hook_state, project_root, session_id)

    if event == "Stop":
        # Stop 跑在会话运行中，此时写进任务文件的任务接不住：Claude Code 的调度器
        # 只在会话启动时任务文件非空才挂上，运行中写入的任务不会被接管。
        # 「createdByPid 一直是 null」只是复核里的观察，不是定论（null 也可能只是还没被认领），
        # 复核一第 3 问尚未验证——这里按观察处理，不当结论用。
        # 所以这里只提示，登记留到下一次会话开始——那时调度器会读到这个任务。
        if mine:
            # 本会话已经登记过任务了（SessionStart 时登记的），那条会被调度器接管，
            # 不用重复提示。只在恢复时刻变了时才需要动它。
            if mine.get("cron") == cron:
                return 0
        message = (
            "%s 5 小时限额接近耗尽：%s（%s）。%s"
            % (MARKER, describe_quota(info), reason,
               ("已登记定时任务 %s，将于 %s 提醒你确认额度是否恢复。"
                % (mine.get("id"), target.strftime("%Y-%m-%d %H:%M:%S"))
                if mine else
                "本会话已在运行中，此时登记的定时任务不会被调度器接管，"
                "提醒将在你下次开始会话时登记。"))
        )
        sys.stderr.write(message + "\n")
        emit_hook_message(message)
        return 0

    if event == "UserPromptSubmit":
        # 同样跑在会话运行中，新写的任务接不住。但本会话若已登记过任务，
        # 而窗口重置时刻变了（服务商调整了窗口），那条已有任务的 cron 要跟着改——
        # 改的是已存在的任务文件内容，不是新增，调度器仍会认领。
        if not mine:
            message = (
                "%s 5 小时限额接近耗尽：%s（%s）。"
                "本会话已在运行中，此时登记的定时任务不会被调度器接管，"
                "提醒将在你下次开始会话时登记。"
                % (MARKER, describe_quota(info), reason)
            )
            sys.stderr.write(message + "\n")
            emit_hook_message(message)
            return 0
        if mine.get("cron") == cron:
            return 0
        # cron 变了：替换掉已有那条
        withdraw_task(project_root, session_id, mine.get("id"))

    action, task_id = upsert_task(project_root, session_id, cron, prompt)
    if action in ("created", "unchanged"):
        # unchanged 也要记：接管走的是 unchanged，不记进 hook-state 的话，
        # 额度恢复时 withdraw_task 找不到这条，用户会在额度早就好了之后还被提醒一次。
        _remember_session_task(hook_state, project_root, session_id, task_id, cron)
        write_hook_state(hook_state)
    if action == "created":
        message = (
            "%s 5 小时限额接近耗尽：%s（%s）。已登记定时任务 %s，将于 %s 自动提醒你确认额度是否恢复。"
            % (MARKER, describe_quota(info), reason, task_id, target.strftime("%Y-%m-%d %H:%M:%S"))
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
