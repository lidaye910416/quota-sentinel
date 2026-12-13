#!/usr/bin/env bash
# quota-sentinel 状态栏：claude-hud 的信息 + 套餐配额进度条。
#
# 用法（写进 ~/.claude/settings.json）：
#   "statusLine": {
#     "type": "command",
#     "command": "bash \"/绝对路径/plugins/quota-sentinel/scripts/statusline.sh\""
#   }
#
# 注意：
# - 必须写绝对路径。${CLAUDE_PLUGIN_ROOT} 只在插件自己的 settings.json 提供的
#   命令里可用，用户 settings.json 里引用它不会展开。
# - 配额只读本地缓存快照，不联网，保证界面刷新不卡顿。
#   快照由后台刷新进程（quota_sentinel.py --refresh-loop）持续更新。
# - claude-hud 的 Usage 行要关掉（display.showUsage = false），否则配额会显示两遍：
#   它那行取的是 Claude Code 自己缓存的官方额度，各 session 还不一致。
#
# 找不到 claude-hud 时退化成只显示配额。

set -uo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# claude-hud 的启动器：优先用它自己装时复制到 config 目录里的那份，
# 没有就挑插件缓存里版本号最高的一份（跟它自己启动器的选版逻辑一致）。
hud_launcher="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/plugins/claude-hud/statusline.mjs"
if [ ! -f "$hud_launcher" ]; then
  hud_launcher="$(python3 - <<'PY'
import glob, os, re

base = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"),
                    "plugins", "cache", "*", "claude-hud", "*", "scripts", "statusline.mjs")
best = None
best_key = None
for path in glob.glob(base):
    # 路径形如 .../cache/<市场>/claude-hud/<版本>/scripts/statusline.mjs
    version = os.path.basename(os.path.dirname(os.path.dirname(path)))
    key = tuple(int(x) if x.isdigit() else 0 for x in re.split(r"[.\-+]", version))
    if best_key is None or key > best_key:
        best, best_key = path, key
print(best or "")
PY
)"
fi

if [ -n "$hud_launcher" ] && [ -f "$hud_launcher" ] && command -v node >/dev/null 2>&1; then
  node "$hud_launcher" 2>/dev/null
else
  echo ""
fi | QUOTA_SCRIPT="${script_dir}/quota_sentinel.py" python3 -c '
import os, subprocess, sys

hud = [l for l in sys.stdin.read().split("\n") if l.strip()]
script = os.environ.get("QUOTA_SCRIPT", "")
quota = ""
if script:
    quota = subprocess.run([sys.executable, script, "--quota-only"],
                           capture_output=True, text=True).stdout.strip()

if not hud:
    if quota:
        print("配额 " + quota)
    raise SystemExit(0)

# claude-hud 输出三行：标题 / 上下文那行 / 工具计数那行。
# 配额接在第二行末尾，跟它原来放 Usage 的位置一致。
if quota:
    if len(hud) >= 2:
        hud[1] = hud[1] + " │ 配额 " + quota
    else:
        hud.append("配额 " + quota)

print("\n".join(hud))
'
