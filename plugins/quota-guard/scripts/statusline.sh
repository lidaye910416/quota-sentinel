#!/usr/bin/env bash
# quota-guard 独立状态栏：显示 5 小时与一周配额。
#
# 用法（写进 ~/.claude/settings.json）：
#   "statusLine": {
#     "type": "command",
#     "command": "bash \"/绝对路径/plugins/quota-guard/scripts/statusline.sh\""
#   }
#
# 注意：
# - 必须写绝对路径。${CLAUDE_PLUGIN_ROOT} 只在插件自己的 settings.json 提供的
#   命令里可用，用户 settings.json 里引用它不会展开。
# - 只读本地缓存快照，不联网，保证界面刷新不卡顿。
# - 快照由后台刷新进程（quota_guard.py --refresh-loop）持续更新。
# - 状态栏槽位全局唯一：设成本脚本后 claude-hud 不再生效。

set -uo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
python3 "${script_dir}/quota_guard.py" --statusline
