# quota-sentinel

读取当前正在使用的 Claude Code 大模型套餐的 **5 小时限额**与**一周限额**，在状态栏显示额度，估算 5 小时窗口的恢复时刻，并在 Claude Code 的定时任务队列里自动登记一次性提醒。

## 它解决什么问题

Claude Code 在第三方套餐（MiniMax 编程套餐 / 智谱 GLM / Kimi For Coding）上跑到 5 小时限额时会被中断，但界面上不会告诉你「额度什么时候回来」。本插件做三件事：

1. **显示额度**：把 5 小时与一周的剩余额度显示在 Claude Code 状态栏。
2. **估算恢复时刻**：额度接近耗尽时，算出 5 小时窗口什么时候恢复。
3. **自动登记定时**：在当前项目的定时任务队列里登记一个一次性任务，到点提醒你确认额度是否恢复。

额度充裕时不产生任何定时任务、不弹任何提示，对日常使用无感。

## 安装

```bash
claude plugin marketplace add lidaye910416/quota-sentinel
claude plugin install quota-sentinel@quota-sentinel
```

装完在 Claude Code 里用 `/quota-sentinel:quota` 查当前额度。

<details>
<summary>从 quota-guard 迁移（2025-12 之前用的是旧名字）</summary>

插件从 `quota-guard` 改名成 `quota-sentinel`，插件 id、数据目录、环境变量都跟着变了：

```bash
# 先卸载旧的，再装新的（顺序反了卸载会找不到）
claude plugin uninstall quota-guard@jasonlee-plugins
claude plugin marketplace add lidaye910416/quota-sentinel
claude plugin install quota-sentinel@quota-sentinel

# 数据目录搬家，否则 claude-hud 读不到快照
mv ~/.claude/plugin-data/quota-guard ~/.claude/plugin-data/quota-sentinel
```

还要手工改两处配置，否则会静默失效：

- `~/.claude/settings.json` 的 `statusLine.command`：里面的绝对路径要改到新仓库的 `scripts/statusline.sh`
- `~/.claude/plugins/claude-hud/config.json` 的 `display.externalUsagePath`：改成 `~/.claude/plugin-data/quota-sentinel/usage-snapshot.json`

环境变量前缀也从 `QUOTA_GUARD_*` 变成了 `QUOTA_SENTINEL_*`。

</details>

## 一、状态栏显示额度

### 方式 A：独立状态栏脚本（推荐）

把本插件的脚本设为状态栏，各 session 显示的数字完全一致。写进 `~/.claude/settings.json`：

```json
{
  "statusLine": {
    "type": "command",
    "command": "bash \"/绝对路径/scripts/statusline.sh\"",
    "refreshInterval": 60
  }
}
```

必须写**绝对路径**：`${CLAUDE_PLUGIN_ROOT}` 只在插件自己的 settings.json 提供的命令里可用，用户 settings.json 里引用它不会展开。

`refreshInterval`（秒）让状态栏定时重跑。Claude Code 默认只在会话有新动静（发消息、/compact、模式切换）时重绘状态栏，挂机不动的 session 会一直显示旧数字——加上它，倒计时和配额才会自己走。

效果：

```
[Opus | MiniMax]
Context █████░░░░░ 45% │ 配额 5h ████░░░░░░ 41% (3h57m) | 1周 ███████░░░ 66% (4d15h)
1 CLAUDE.md | 1 MCPs │ 17 hooks
```

claude-hud 的信息全保留，配额进度条接在它原来放 Usage 的位置。

进度条的填充部分是**已消耗**的额度，后面跟已用百分比，括号里是恢复倒计时。颜色随用量变化：低于 50% 绿色，过半黄色，80% 以上红色（跟插件登记定时任务的阈值一致）。

脚本只读本地快照、不联网，界面刷新不会卡顿。

**需要把 claude-hud 的 Usage 行关掉**，否则配额会显示两遍。改 `~/.claude/plugins/claude-hud/config.json`：

```json
{
  "display": {
    "showUsage": false
  }
}
```

它那行取的是 Claude Code 自己缓存的官方额度（各 session 还不一样），插件这行才是真实套餐配额。

claude-hud 找不到时（没装或启动器不在）自动退化成只显示配额。

### 方式 B：只接入 claude-hud（不抢状态栏，但 5 小时数字各 session 不一致）

claude-hud 提供 `display.externalUsagePath`，会读取一个标准 rate-limit 快照文件来显示 5 小时与 7 天窗口。本插件会自动维护这个快照文件。

在 `~/.claude/plugins/claude-hud/config.json` 的 `display` 段加上：

```json
{
  "display": {
    "showUsage": true,
    "externalUsagePath": "~/.claude/plugin-data/quota-sentinel/usage-snapshot.json",
    "externalUsageFreshnessMs": 900000,
    "sevenDayThreshold": 0
  }
}
```

三个配置项的作用：

- `externalUsagePath`：指向本插件写的快照文件。这个路径必须与本插件实际写入的位置一致，否则状态栏不显示配额。
- `externalUsageFreshnessMs`：快照有效期（毫秒）。claude-hud 默认只有 5 分钟，快照过期就不显示；这里放宽到 15 分钟，与本插件的刷新间隔匹配。
- `sevenDayThreshold`：周窗口的显示阈值。claude-hud 默认只在周用量 ≥80% 时才显示 7 天窗口，设为 `0` 表示始终显示。

注意这套配置里的 `showUsage: true` 与方式 A 要求的 `showUsage: false` 是**互斥**的：用了方式 A 就把它关掉，否则配额显示两遍；用方式 B 就开着。

效果：

```
Usage 5h ░░░░░░░░░░ 2% (resets in 4h 7m) | Weekly ██████░░░░ 56% (resets in 4d 20h)
```

**5 小时窗口的数字各 session 不一致**，这不是本插件的问题：claude-hud 的 `resolveUsage` 让 stdin 的 5 小时窗口优先于外部快照，而 stdin 里的 `rate_limits` 是 Claude Code 自己缓存的 Anthropic 官方额度——每个 session 各自缓存一份（有效期 1 小时），刷新时刻不同，数字自然不同，跟 MiniMax 的真实配额无关。

外部快照在这个模式下只能补 7 天窗口（stdin 缺 7 天时才用），管不了 5 小时。第三方套餐下想要各 session 一致的 5 小时数字，只能用方式 A。

## 二、手动查询

在 Claude Code 里：

```
/quota-sentinel:quota
```

插件命令带命名空间，需要写全 `/quota-sentinel:quota`。输出示例：

```
MiniMax 编程套餐（国内）：

- 5 小时限额剩余 96.0%（正常），预计恢复时刻 2026-12-13 21:09:01
- 周限额剩余 44.0%，重置时刻 2026-12-18 13:58:56
```

也可以在任意终端直接跑：

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/quota_sentinel.py" --check
```

脚本的全部选项：

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/quota_sentinel.py" --help
```

## 二之二、判定日志：查「这次为什么没登记提醒」

插件每跑一次 hook，就把这一次的判定过程记一条：额度多少、速率怎么算的、预测会不会耗尽、
最后是登记了提醒还是没登记。**没登记的那些也记**——「为什么这次没说话」是最常问的问题。

日志在 `~/.claude/plugin-data/quota-sentinel/decisions.jsonl`，一行一条 JSON，只追加，
超过 2 MB 转存成 `.1`（只留最近两段）。

```bash
# 最近 20 条判定
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/quota_sentinel.py" --decisions

# 只看某个会话（不同 session 的判定能横向比）
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/quota_sentinel.py" --decisions --session 9868c66a

# 只看某个项目
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/quota_sentinel.py" --decisions --project dengdeng

# 只看最近两小时
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/quota_sentinel.py" --decisions --minutes 120

# 原样输出 JSON，方便再加工
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/quota_sentinel.py" --decisions --json
```

输出长这样，一行一次判定：

```
12-30 10:37:58  SessionStart  sess=demo-ses  5h=46.0% 周=68.0%  速率=0.29%/分  依据=窗口平均速率（窗口已过 172 分钟）  判定=不会耗尽  动作=额度充足，没登记提醒  项目=/Users/jasonlee/dengdeng-three-end  说明=不会耗尽（…）：按此速率还需 300 分钟，窗口 108 分钟后重置
```

字段说明：

| 字段 | 含义 |
| --- | --- |
| `action` | 这一次的动作：登记提醒 / 沿用已登记的提醒 / 沿用别的会话的提醒（没抢）/ 额度充足，没登记提醒 / 没登记（马上就恢复了）/ 跳过（节流）/ 查询失败 / 登记失败（任务文件被占） |
| `quota` | 5 小时与周桶的剩余百分比、两个窗口的重置时刻、是否已耗尽 |
| `rate` | 算出来的消耗速率（%/分钟）和依据（近期速率 / 实测速率 / 窗口平均速率） |
| `prediction` | 会不会在窗口重置前耗尽 |
| `reason` | 判定理由的原文 |
| `task` | 关联的任务：id、cron、归属哪个会话、哪个窗口 |
| `session` / `project` / `pid` / `transcript` | 这次判定属于哪场会话、哪个项目、哪个进程、哪个转录文件 |

## 三、自动登记定时任务

判定不是「等额度掉到阈值才反应」，而是**预测这个窗口会不会耗尽额度**。

插件自己记历史采样（`~/.claude/plugin-data/quota-sentinel/samples.json`），算出消耗速率，推算「按这速度多久会用完」，再跟窗口重置时刻比：

- 耗尽早于重置 → 会耗尽，登记一次性提醒任务
- 耗尽晚于重置 → 不会耗尽，不登记

举个例子：窗口 08:46→13:46 共 300 分钟，已用 16%，平均速率 0.053%/分钟 → 按这速率还要 258 分钟，但窗口 236 分钟后就重置 → **不会耗尽**，不登记任务。这种情况要等剩余掉到 20% 才会被旧逻辑发现，而它根本不会发生。

速率有三个来源，优先用最近的：

1. **近期速率**：只看最近 5 分钟的采样差值。只看这一段是因为 workflow 这类长跑场景下，全程平均会把突发消耗摊平——跑两小时、最后五分钟烧掉四成额度，全程平均算出来是「不会耗尽」，实际一刻钟就见底。窗口再长就又摊平了：十分钟窗口里前几分钟不消耗、后面几分钟猛烧，算出来仍是平均值，比真值差一倍。
2. **实测速率**：近期样本不够新时（后台刷新进程刚死、采样太稀）退回同一窗口内跨度 ≥ 5 分钟的采样差值。额度按请求量扣、不连续消耗，跨度太短算出来是噪声，会把「不会耗尽」误判成「会耗尽」。
3. **窗口平均速率**：样本不足时退回。`(100 - 剩余) / 窗口已过时长`，只有 MiniMax 给了 `window_start` 算得出来。

剩余百分比 ≤ **20%** 或状态为「已耗尽」仍然会触发登记，作为兜底。

**5 小时和一周两个桶都参与判定。** 周额度用完的话，请求会被拒到周窗口重置（最长好几天）——光盯着 5 小时那个桶会以为一切正常，什么提醒都不登记。周桶也接近用完或者已经耗尽时，照样登记提醒，登记的是**周窗口**的重置时刻，消息里也会说清是哪个窗口。

登记动作：

- 把一次性任务写进 `<项目根>/.claude/scheduled_tasks.json`，cron 指向窗口重置时刻
- 登记成功时在会话里弹一条提醒（Claude Code hook 契约里的 `systemMessage`，官方语义是「Display a message to the user」）
- 触发时向会话投喂一条提示，让 Claude 重新查一次额度并告知是否可以继续此前中断的任务（不会擅自重跑用户任务）

三个 hook 的分工：

| hook | 触发时机 | 做什么 |
| --- | --- | --- |
| `SessionStart` | 会话启动 | 判定并登记定时任务。**登记的任务要等下一场会话接手才被调度**——见下面的限制 |
| `UserPromptSubmit` | 每次发消息 | 复查（默认每 30 分钟最多一次），更新判定。节流按「事件 + 会话」各自计，别的一场会话不会让这一场闭嘴 |
| `Stop` | 每轮回答结束 | 复查，额度跌下去时当场提示，并把提醒登记上（这一场接不住，下一场会话接手后送达） |

### Claude Code 的限制：会话中途耗尽无法自动提醒

机制决定的，插件侧绕不开：

- 调度器**只在会话启动时任务文件非空才启动**（debug 日志：`[ScheduledTasks] scheduler start() — hasTasks=false` 对比 `hasTasks=true`）。
- 上游认领任务的条件是：`createdBySessionId` 等于**当前活跃会话**的 id。别的真实存在的会话 id 同样不被认领。
- **hook 与调度器启动的先后顺序没有定论**，取决于启动速度。所以不能指望「本场会话接住自己写的任务」。
- **一次性任务过期后不补跑**。到点那一刻项目里没有活着的会话，提醒就永远发不出来。

插件的应对：任务登记在文件里就留着（不清空——调度器只在文件非空时才起来），下一场会话启动时把别的会话留下的**未到期**任务接过来（`createdBySessionId` 改成当前会话 id、去掉上游认领时补的租约键），到点由那一场会话投递。

  只接**登记它的会话确实已经结束**的那条：判断依据是上游认领时写的租约进程号还在不在——进程还在说明那个会话活着，它自己的调度器会认领并投递，不抢；进程没了才接过来。
  租约进程号不在了（上游还没认领，或者租约键被抹掉）时，先查那个会话自己记下的主进程还在不在：还在就不抢，把活人当死人的误判会让两边对同一条任务各执一词，谁也发不出去。
  cron 变了（窗口重置时刻挪了）就地改那条任务的 cron，不换任务——换 id 的新任务是会话运行中写进去的，调度器不认领，永远投递不了。
  额度恢复了，本项目里属于别人的、登记它的会话已经结束的任务也一并撤掉：那些任务既没人认领也没人撤，留着就是过时的死条目。

额度已经恢复但提醒没响时，下一次开会话会收到一条说明当前额度的消息——提醒虽然没响，结论不会丢。

会话运行中额度掉下来时，`Stop` 那一轮也会把提醒登记上。**这一场会话的调度器接不住**（它只在会话启动时接管），但下一场会话会把这条接过来并在自己的调度器里投递——所以提醒不会就这么丢掉。

跟 Claude Code 抢任务文件时有两处讲究：我们读文件到写回去之间，上游可能正好写进别的任务，所以**写之前重读一遍**，把上游这段时间写的条目原样带上；上游持着锁的时候我们等它，锁放久了没更新就当残留，不再干等到超时。

## 四、支持的服务商

| 服务商 | 判定依据（`ANTHROPIC_BASE_URL`） | 余量接口 |
| --- | --- | --- |
| MiniMax 编程套餐（国内） | `api.minimaxi.com` / `api.minimax.cn` | `GET /v1/api/openplatform/coding_plan/remains` |
| MiniMax 编程套餐（国际） | `api.minimax.io` | 同上 |
| 智谱 GLM（国内） | `bigmodel.cn` | `GET /api/monitor/usage/quota/limit` |
| 智谱 GLM（国际） | `api.z.ai` | 同上 |
| Kimi For Coding（国内） | `api.kimi.com` + 路径前缀 `/coding` | `GET {base}/usages` |
| Kimi For Coding（海外） | `api.kimi.ai` + 路径前缀 `/coding` | 同上 |

接口与字段口径参照 CC Switch（`src-tauri/src/services/coding_plan.rs`）的实现。5 小时与一周两个窗口都取：

- MiniMax：`current_interval_remaining_percent` / `end_time`；周桶取 `current_weekly_remaining_percent` / `weekly_end_time`，仅在 `current_weekly_status` 为 1（正常计时）或 2（周额度已耗尽）时展示——状态为 3 表示该套餐没有周限额
- 智谱：`unit == 3` 是 5 小时窗口，`unit == 6` 是每周窗口；`percentage` 是已用百分比，`nextResetTime` 是重置时刻。分桶只认 `unit`，不按重置时刻排序——周期末尾每周窗口会先于 5 小时窗口重置，那样排会把两桶标反
- Kimi：5 小时桶取 `limits[].detail` 的 `limit` / `remaining` / `resetTime`；每周桶取 `usage.limit` / `usage.remaining` / `usage.resetTime`。新套餐只回比例字段时，改从 `usages.limit_5h` / `usages.limit_7d` 的 `used_ratio` 取

## 五、配置

全部通过环境变量覆盖，缺省值已适合绝大多数情况：

| 变量 | 默认值 | 含义 |
| --- | --- | --- |
| `QUOTA_SENTINEL_THRESHOLD` | `20` | 5 小时桶剩余百分比 ≤ 该值即判定「快到期」。这是预测之外的兜底 |
| `QUOTA_SENTINEL_RECHECK_INTERVAL` | `1800` | `UserPromptSubmit` 与 `Stop` 复查节流间隔（秒） |
| `QUOTA_SENTINEL_REFRESH_INTERVAL` | `60` | 后台刷新循环间隔（秒）。与状态栏的 `refreshInterval` 对齐，间隔越短，各 session 读到同一份快照的机会越大 |
| `QUOTA_SENTINEL_REFRESH_IDLE_TIMEOUT` | `7200` | 后台刷新进程空闲退出阈值（秒） |
| `QUOTA_SENTINEL_SNAPSHOT_PATH` | `~/.claude/plugin-data/quota-sentinel/usage-snapshot.json` | 快照文件路径 |
| `QUOTA_SENTINEL_NO_REFRESHER` | 未设置 | 设为任意值可禁用后台刷新进程 |

凭据来源：进程环境变量优先，其次 `~/.claude/settings.json` 的 `env` 段（`ANTHROPIC_BASE_URL`、`ANTHROPIC_AUTH_TOKEN` / `ANTHROPIC_API_KEY`）。

## 六、实现要点

- 一次性任务的 cron 写成 `分 时 日 月 *` 五段。Claude Code 的一次性任务命中判定要求月、日、时、分四项同时精确匹配，缺一不可。
- cron 分钟取「恢复时刻向上取整到下一分钟」，并避开 30 的倍数（Claude Code 对整 30 分钟的一次性任务会引入最多 90 秒提前抖动）。官方文档的说法更准确：只有 `:00` 和 `:30` 这两个整点/半点会提前，不是所有 30 的倍数。
- 任务字段严格落在 Claude Code 的白名单内，且**不写** `createdUnderSignIn`——写了这个字段，在真实组织登录态下任务会被判定为「其他登录态创建」而永不执行。也不写 `createdByPid` / `createdByProcStart`：那是 Claude Code 认领任务时补的自己的凭据，写了会被覆盖。
- 写入前检测 `<项目根>/.claude/scheduled_tasks.lock`，避免与 Claude Code 自身写盘竞争；写入采用临时文件 + `os.replace` 原子替换。
- 重复登记保持幂等：同一个 cron 只会有一条任务，旧任务被替换而不是堆积。
- 后台刷新进程用心跳文件判断空闲：超过 2 小时没有任何 hook 活动就自行退出，避免插件停用后进程残留。运行锁里记持锁进程的 pid，进程被强杀留下的残留锁会被识别并清掉——否则后台进程永远起不来。
- 后台刷新进程只负责写快照和记采样，**不做任务判定**：它没有会话 id，写不出能被认领的任务。
- 采样序列只保留与当前窗口同一 `reset_at` 的样本。跨窗口的样本混进来算速率会错。
- 定时任务的 prompt 用 `/quota-sentinel:quota` 命令而不是脚本绝对路径——脚本装在带版本号的缓存目录下，插件升级后旧路径就不存在了。

## 七、目录结构

```
quota-sentinel/
├── .claude-plugin/
│   ├── marketplace.json         # 市场清单
│   └── plugin.json              # 插件清单
├── hooks/hooks.json             # SessionStart + UserPromptSubmit + Stop
├── commands/quota.md            # /quota-sentinel:quota 命令
├── scripts/quota_sentinel.py    # 插件核心
├── scripts/test_quota_sentinel.py # 速率计算与耗尽预测的自检
├── scripts/statusline.sh        # 独立状态栏脚本
├── README.md
└── CHANGELOG.md
```

运行时数据在 `~/.claude/plugin-data/quota-sentinel/`：

```
├── quota-state.json    # 最后一次查询结果（后台刷新进程与 hook 都写）
├── sessions/           # 每个会话一份：节流时间、登记过的任务、Claude Code 主进程号
├── samples.json        # 历史采样序列，算消耗速率用
├── usage-snapshot.json # 给 claude-hud 读的快照
├── refresher.pid       # 后台刷新进程的 pid
└── heartbeat           # hook 活动的时间戳，后台进程靠它判断空闲
```

配额状态与 hook 状态分成两个地方：两边原来共用一个文件整体覆盖写，后台进程会用旧副本把 hook 刚写的节流键和任务记录抹掉。

hook 侧的状态按会话分开存（`sessions/<项目哈希>/<会话 id>.json`）。以前全机共用一个 `hook-state.json`，两个会话同时写就互相抹记录：一个会话登记的任务 id 被另一个整份覆盖，额度恢复时就撤不掉了。分开之后并发会话各写各的。

每个会话的文件里还记着它自己的 Claude Code 主进程号（hook 是 Claude Code 直接拉起来的，父进程就是它）。这个进程号有两个用处：判断别的会话是死是活（owner 活着就不能抢它的任务），以及让后台刷新进程知道「还有会话在用这个插件」——workflow 跑很久没有任何 hook 事件时，光看心跳会让它两小时后误退出，状态栏的数字和采样一起断掉。
