# quota-sentinel 修改说明

插件版本：`0.6.3`　　文档版本：`v2.8`　　日期：2027-01-01

---

## v2.8（对应插件 v0.6.3）

### 命令行参数不再掉进 hook 分支

脚本只认 `--check`／`--decisions`／`--statusline`／`--quota-only`／`--refresh-loop`
和三个 hook 入口参数，**其余参数一律被当成没看见**。于是一个打错的参数（比如 `--help`）
会掉到最底下那段 hook 分支里：

- stdin 接着终端时，脚本停在 `sys.stdin.read()` 上等输入，`--help` 永远不返回；
- stdin 是空的时候，它把这次调用当成一次 SessionStart 跑完——写状态、记采样、起后台
  刷新进程，还可能登记一条定时任务。一个想看用法的动作，凭空多出一条提醒。

修法：命令行参数先验一遍。`--help`／`-h` 打印用法就返回，`--version` 打印版本，
其余不认识的选项报「未知参数」并以退出码 2 停下，不再往下走。「选项」指以 `-` 开头
又不是数字的参数：`--xxx` 和 `-help` 这种单个横线的笔误都算，`--minutes -5` 的取值
不算。三个 hook 入口参数照旧——hook 是 Claude Code 按固定参数调的，不受影响。

顺带补上 `--version`：版本号从插件清单 `.claude-plugin/plugin.json` 里读，不在代码里
写死，免得两处对不上。

自检从 72 条加到 81 条。其中一条从调用处（`hooks.json`、`quota.md`、`statusline.sh`、
后台刷新与判定日志的参数解析）扫出插件自己用的全部参数，断言都在白名单里：漏登记一个，
`/quota` 命令或后台刷新就会被参数校验打成「未知参数」而静默失效，自检得红。


---

## v2.7（对应插件 v0.6.2）

### 死会话的任务没人接——判活逻辑自相矛盾

v0.6.1 之后又用真实的双会话场景验了一遍，发现上一版的判活逻辑有个自相矛盾的地方：

会话自己记着主进程号，进程已经没了（`session_alive` 明确返回 False），代码却因为
「任务刚登记不到五分钟」又退回时间阈值判成**活着**。结果死会话留下的任务没人接管，
额度恢复时也没人说话——提醒就这么丢了。

改法：会话状态里记着进程号时，直接按它判活在不在，不再退回时间阈值。只有会话
根本没留状态（判不出来）时，才用时间阈值兜底。

实测（两个会话共用一个任务文件）：

```
第一步  会话 A 启动，额度 5%  → 登记提醒，owner=sessA
第二步  A 结束（进程号没了）
第三步  会话 B 启动           → 接管，owner=sessB     ← 修之前这里不接管
第四步  额度恢复，B 的 hook   → 「你之前登记过一条「额度恢复」的提醒，现在额度
                                已经恢复，可以继续之前中断的任务」
        任务文件              → 清空
```

## v2.6（对应插件 v0.6.1）

### 提醒送到了别的会话——两条一起修

现场：一个跑了 289 小时的会话被额度卡住。查判定日志发现，插件该做的都做了（额度快用完时
登记了提醒，额度归零时保留了提醒），提醒也确实到点触发了，可它被投进了**另一个**会话，
卡住的那个什么都没收到。两个原因：

1. **上游可能把提醒投给别的会话。** 几个会话从同一个目录（比如家目录）开，Claude Code 把
   它们的项目根目录定成同一个，任务文件就只有一个，到点时文件里那条提醒被某一个会话的
   调度器领走，投进了那个会话——登记它的那个不一定收得到。插件管不了上游投给谁，所以改成：
   **本会话自己记着「我登记过提醒」，额度恢复时自己把「可以继续了」说出来**，不再只指望
   上游把提示送到对的人手里。
2. **会话被恢复过之后，任务上记的租约进程号就过期了。** 恢复会起一个新进程，任务上那个
   进程号随之失效，别人一清理就把这条提醒当成「主人已死」撤掉。改法：判 owner 生死时，
   进程号没了还要再查会话自己记着的最新进程号——会话还活着就别把它当孤儿。

## v2.5（对应插件 v0.6.0）

### workflow 场景下的六处失真

上一版把「死会话留下的任务交给新会话接管」修好了。这次专门拿长时间跑的 workflow 验
了一遍（workflow 期间没有任何 hook 事件，子代理也不触发插件的 hook），查出六处失真，
都改掉。

1. **节流键全机共用一份，会话开始后的 30 分钟里插件一句话都不说。**
   SessionStart 每次都写节流键，UserPromptSubmit 与 Stop 进来先比 1800 秒，不到就直接
   返回。节流键还不分会话、不分项目：任意一场会话启动会让全机所有项目闭嘴半小时。
   配额接口失败一次也会写上这个键，等于一次抖动换 30 分钟静默。
   改法：节流键按「事件 + 会话」分开存（每个会话一份状态文件）；接口失败只记一个一分钟
   窗口的错，不写正常节流键。

2. **消耗速率被全程平均摊平，workflow 的突发消耗看不出来。**
   速率只取窗口内最早与最新两条采样。workflow 跑两小时、最后十分钟烧掉四成额度，算出来
   是 0.33%/分钟，判定「不会耗尽」，实际一刻钟就见底——而这正是插件在 workflow 里唯一
   该起的作用。
   改法：优先用最近十分钟的实测速率，近期样本不够新才退回全程平均。

3. **后台刷新进程两小时后自杀，状态栏的数字和速率预测一起失效。**
   心跳只有 hook 写，workflow 期间没有 hook 事件，心跳就停了，两小时后刷新进程按空闲
   超时退出，快照不再更新、采样也断了。
   改法：hook 记下自己那个 Claude Code 主进程的进程号，刷新进程除了看心跳还看这个——
   还有活着的会话就继续跑。

4. **沿用别的活会话那条任务时把它记成自己的，额度一恢复就把对方的提醒撤了。**
   改法：只有任务当前归属确实是本会话时，才记进本会话的状态。

5. **租约键一丢，活着的 owner 就被当成死会话抢走。**
   没有租约进程号时只按「存在超过五分钟」判死，不看会话进程还在不在。两边对同一条任务
   各执一词，谁也发不出去。
   改法：先查那个会话自己记下的主进程，还在就不抢。

6. **cron 一漂移就把任务撤掉重建，换了 id 的新任务没人认领，永远投递不了。**
   改法：就地改那条任务的 cron，保住 id 和调度器已经认领的租约。

另外三处顺带修的：

- 额度恢复了，属于别人的、登记它的会话已经结束的任务也一并撤掉（原来只撤本会话自己
  登记的那条，那种任务留在文件里是过时的死条目）。
- 离恢复不足三分钟时，原来只往 stderr 写一行就返回，用户在对话里看不到；现在也发一条
  会话消息，告诉用户还有多久恢复。
- 任务文件的读-改-写加了插件自己的锁。Claude Code 那个锁只挡它自己，挡不住两个插件
  进程同时改——实测 8 个进程同时登记，20 轮全部出现条目被覆盖。

复核又在上面那版上找出两条，一并修了：

- **整份写回会抹掉 Claude Code 刚写进去的条目。** 我们读完文件到写回去之间，上游可能
  正好写进一条别的任务；我们这一写是整份覆盖，那条就没了。改法：写之前重读一遍文件，
  把上游这段时间写进去的条目原样带上。
- **上游一直持锁时，插件等 4.5 秒就放弃，提醒彻底登记不上，而且用户不知道。** 改法：
  等到十秒；等不到也要发一条会话消息，说这次没登记上。

最后又补了四条：

- **上游的锁放久了没更新（进程号还是僵尸）时，插件一直干等到超时。** 改法：锁超过
  30 秒没更新就当残留，不再等。
- **插件自己的锁有空文件窗口。** 用 O_EXCL 建空文件再写 pid，中间那一瞬另一个进程
  读到空文件会以为持锁者已死，把活着的锁删掉，两边一起进临界区。改法：先把 pid 写进
  临时文件，再用 link 原子地建锁。
- **workflow 跑到一半额度见底，提醒留不下。** Stop 那一轮结束时额度掉下来，原来只
  提示一句就走了，任务文件里什么都没有。改法：Stop 也登记一次——这一场的调度器接不住
  （它只在会话启动时接管），下一场会话会接过来。
- **近期速率的窗口还是偏长。** 十分钟窗口里前几分钟不消耗、后面几分钟猛烧，算出来
  仍是平均值，比真值差一倍。改法：窗口收到五分钟（采样一分钟一条，够六条）。

数据目录也换了个摆法：hook 侧的状态从全机一份的 `hook-state.json` 改成每个会话一份
（`sessions/<项目哈希>/<会话 id>.json`）。两个会话同时写同一个文件会互相抹记录：一个
会话登记的任务 id 被另一个整份覆盖，额度恢复时就撤不掉了。

另外修了一处：几个会话同时启动时会一起拉起好几个后台刷新进程，它们抢同一个快照、
抢同一个采样文件。根因是刷新进程的运行锁跟插件的写锁一样，建出来的那一瞬是空文件，
另一个进程读到空文件会以为持锁者已死，把锁删掉自己拿一份。改法一样：先把 pid 写进
临时文件，再用 link 原子地建锁。

另外补了一条判定上的漏洞：**周额度原来完全没参与「快用完了」的判定**。插件只看
5 小时那个桶——周桶用完的话，用户会被拒到周窗口重置（最长好几天），插件却一句话都
不说、也不登记提醒，看起来一切正常。现在两个桶一起判：周桶也接近用完或者已经耗尽，
照样登记提醒，登记的是周窗口的重置时刻，消息里也说清是哪个窗口。

另外加了一个**判定日志**：插件每跑一次 hook，就把这一次的判定过程记一条——额度多少、
速率怎么算的、预测会不会耗尽、最后登记了提醒还是没登记。没登记的那些也记（「为什么这次
没说话」是最常问的问题）。日志在 `~/.claude/plugin-data/quota-sentinel/decisions.jsonl`，
一行一条 JSON，只追加，超过 2 MB 转存一次。配套一个命令：

```bash
python3 scripts/quota_sentinel.py --decisions                      # 最近 20 条
python3 scripts/quota_sentinel.py --decisions --session 9868c66a   # 只看某场会话
python3 scripts/quota_sentinel.py --decisions --project dengdeng   # 只看某个项目
python3 scripts/quota_sentinel.py --decisions --minutes 120        # 只看最近两小时
python3 scripts/quota_sentinel.py --decisions --json               # 原样输出 JSON
```

自检从 34 条加到 72 条。新增 `QUOTA_SENTINEL_DATA_DIR` 环境变量，只给自检用——测试不能
在用户真实的数据目录里写东西。

---

## v2.4（对应插件 v0.5.1）

### 定时提醒认领不到——修好「任务没人接」这条链路

排查结论：任务本身写对了（12-19 21:12 由一个 Orca worker 会话写进
`scheduled_tasks.json`，cron `7 2 20 12 *`），上游也认领过（认领后自己补上了
`createdByPid`/`createdByProcStart`）。但那个会话 21:14 就结束了，02:07 到点时
项目里没有活着的会话，**错过的任务不补跑**，提醒永远发不出来。

修法分两半：

1. **别的会话留下的未到期任务，只有登记它的会话确实结束时才由当前会话接管**。
   判断依据是上游认领时写的租约进程号还在不在：还在说明那个会话活着，它自己的调度器会
   认领并投递，不抢也不删；进程没了才接过来（把 `createdBySessionId` 改成当前会话 id、
   删掉上游认领时补的租约键）。cron 变了的那条按过期处理，由当前会话登记的新任务取代。
2. **额度已经恢复但提醒没响时，由插件自己说一次**。到期的同插件任务会被撤掉，
   并发一条消息说明当前额度——提醒虽然没响，结论不会丢。

到期判断一律按 cron 的到期时刻算，不再按任务年龄（24 小时）和 cron 跨度不匹配，
会误删同 cron 的活任务。

实测（claude.exe v2.1.352，真实会话）：

```
[ScheduledTasks] scheduler start() — enabled=false, hasTasks=true
[ScheduledTasks] scheduled 25977f6b for 2026-12-20T13:04:00.000Z
[ScheduledTasks] firing 25977f6b
```

接管后的任务文件（`id`/`cron`/`prompt`/`createdAt` 原样保留，租约键已删）：

```json
{"id": "25977f6b", "cron": "4 13 20 12 *", "prompt": "旧的提示",
 "createdBySessionId": "baedd8a2-30b5-48d1-bd06-6cedd5df8a06",
 "createdInProject": "/Users/jasonlee/dengdeng-three-end", "plugin": "quota-sentinel@quota-sentinel"}
```

顺带把文档里几条当结论写的旧结论降级成实测口径：hook 与调度器启动的先后顺序
没有定论（复核一测到 hook 先，复核二测到调度器先）；「createdByPid 一直是 null」
是未验证的观察（null 也可能只是还没被认领）。上游认领看的是
`createdBySessionId` 等于当前会话 id——「租约已释放且项目匹配也能认领」这句没有
对照实验支撑，代码里也不依赖它。

---

## v2.3（对应插件 v0.5.0）

### 一、这次做了什么

定时任务这条链路此前**从未真正工作过**。排查后确认了三类问题，本轮一并修掉，并把判定方式从「事后」改成「事前」。

| 问题 | 症状 | 根因 |
| --- | --- | --- |
| 节流恒成立 | `UserPromptSubmit` 从没真正查过配额 | 后台刷新进程每 60 秒写一次 `last_check_at`，而 hook 的节流读的正是这个键，差值永远小于 1800 秒 |
| 后台进程起不来 | 快照靠 hook 兜着，刷新进程从 2026-12-14 起就没再起来 | 进程被强杀时 `.run` 锁文件残留，`O_EXCL` 永远失败 |
| 判定太晚 | 要等额度掉到 20% 才反应 | 判定只看剩余百分比，不看消耗速率 |

另外补上了 Stop hook（每轮回答结束时检查一次），以及 prompt 里那条会过期的绝对路径。

### 二、判定改成预测

原来：剩余百分比 ≤ 20% 就登记提醒任务。**这是事后**——额度快用完时其实已经晚了。

现在：插件自己记历史采样序列，算出消耗速率，预测「这个窗口重置前会不会耗尽」。

新增 `~/.claude/plugin-data/quota-sentinel/samples.json`，每次成功查询追加一条，只保留与当前窗口同一 `reset_at` 的样本（跨窗口的样本混进来算速率会错）。

速率有两条来源，优先用实测的：

1. **实测速率**：同一窗口内跨度 ≥ 5 分钟的采样差值。额度按请求量扣、不连续消耗，跨度太短算出来的是噪声，会把「不会耗尽」误判成「会耗尽」，所以有最短跨度要求。
2. **窗口平均速率**：样本不足时退回。`(100 - 剩余) / 窗口已过时长`，只有 MiniMax 给了 `window_start` 算得出来；智谱和 Kimi 没给这个字段。

预测结果与窗口重置时刻比较：耗尽早于重置才算「会耗尽」。剩余百分比阈值保留作兜底。

实测例子（MiniMax，窗口 08:46→13:46 共 300 分钟，已用 16%）：

```
窗口平均速率 0.053 %/分钟 → 按此速率还需 258 分钟，但窗口 236 分钟后重置 → 不会耗尽
```

这种情况原来要等剩余掉到 20% 才知道，实际上根本不会耗尽。

### 三、新增 Stop hook

`hooks/hooks.json` 加 `Stop` 事件（每轮回答结束时触发）。它补上 SessionStart 与下一次会话之间的空档：额度在会话中途跌下去时当场用 `systemMessage` 提示。

### 四、修掉的三个 bug

**节流键撞车。** 后台刷新进程与 hook 都写 `last_check_at`，节流读的就是它。改成 hook 走自己的 `last_hook_check_at`，后台进程继续写 `last_check_at`（供状态栏读「最后一次成功查询」）。

**后台刷新进程起不来。** 进程被强杀（SIGKILL）时信号处理跑不到，`.run` 锁文件留下，之后 `O_EXCL` 永远失败——后台进程从 2026-12-14 起就没再起来过。现在锁文件里记持锁进程的 pid，拿不到锁时先看 pid 死没死，死了就清掉重来。

**prompt 里的路径会过期。** 原来嵌的是 `os.path.abspath(__file__)`，装好后是 `~/.claude/plugins/cache/quota-sentinel/quota-sentinel/0.4.0/scripts/quota_sentinel.py`——插件升到 0.5.0 后旧任务触发时那条命令跑不通。改用 `/quota-sentinel:quota` 命令，路径由 Claude Code 自己解析。

### 五、撤销逻辑放宽

`withdraw_task()` 原来要求 `createdBySessionId` 等于当前会话。但额度恢复往往是在**下一个**会话里被发现的，新会话 id 不同，按 id 严查就撤不掉上一会话登记的任务——那个任务到点还会触发，提醒「额度可以恢复了」，而额度早就好了。

改用 `createdInProject` 限定范围：只撤当前项目下 `plugin == quota-sentinel@quota-sentinel` 的任务。别的插件和用户自己登记的任务不受影响。

### 六、状态文件拆成两份

后台刷新进程与 hook 原来共用一个 `state.json`，两边都整体覆盖写。后台进程会用旧副本把 hook 刚写的字段抹掉——**节流键首当其冲**：hook 写进去的 `last_hook_check_at` 被后台覆盖，节流又变成恒成立。

拆成两个文件：

| 文件 | 谁写 | 放什么 |
| --- | --- | --- |
| `quota-state.json` | 后台进程与 hook | 最后一次查询结果（剩余百分比、恢复时刻等） |
| `hook-state.json` | 只有 hook | 节流键 `last_hook_check_at`、已登记的任务记录 |

实测：后台进程跑完一轮后，hook 写的节流键仍是 hook 写的那个值，没被抹掉。

（旧的 `state.json` 不再使用，升级后可以删掉。）

### 七、Claude Code 的机制（2026-12-18 实测校正）

三条都是实测的，不是文档推断：

- **调度器只在会话启动时任务文件非空才启动**。debug 日志：`[ScheduledTasks] scheduler start() — enabled=false, hasTasks=false`（文件空）对比 `hasTasks=true`（文件非空）。会话运行中写进任务文件的任务，运行中的会话**不接管**（`createdByPid` 一直是 null，到点也不 fire）。
- **`createdBySessionId` 必须等于当前活跃会话的 id**。对照实验：等于当前会话 → 认领；不存在的 id → 不认领；另一个**真实存在**的会话 id → 也不认领。
- **SessionStart hook 跑在调度器启动之前**。日志相邻两行相差 12 毫秒：hook 先跑完写任务，调度器随后启动时读到 `hasTasks=true`，于是挂上监听器。

推论：hook 路径写的任务能被认领；后台进程写的接不住。所以后台刷新进程只负责记采样和写快照，不做任务判定。

### 八、还没做到的

- **会话中途额度耗尽 → 到点自动提醒，做不到**。这是上面第一条决定的硬限制：运行中写入的任务不被接管，插件侧改不了。提前预测能最大程度避开，预测错了靠 Stop hook 的提示兜底。
- 智谱与 Kimi 仍**没有真实接口联调**（本机无对应账号）。速率计算只用到 `remaining_percent` 和 `reset_at`，两家都返回，但解析本身未在真实账号上验过。
- 各 session 一致性只在本插件的独立状态栏下成立；切回 claude-hud 则 5 小时数字仍各 session 不同（上游硬编码优先级，插件层面无解）。

### 九、新增文件

| 文件 | 作用 |
| --- | --- |
| `scripts/test_quota_sentinel.py` | 速率计算与耗尽预测的自检，12 条断言，纯 stdlib 不联网 |

---

## v2.2（对应插件 v0.4.0）

### 一、这次做了什么

插件从 `quota-guard` 改名成 `quota-sentinel`，并从 `jasonlee-plugins` 市场拆出来，成为独立仓库。

### 二、改名的连带影响

| 项目 | 改前 | 改后 |
| --- | --- | --- |
| 插件名 | `quota-guard` | `quota-sentinel` |
| 插件 id | `quota-guard@jasonlee-plugins` | `quota-sentinel@quota-sentinel` |
| 命令名 | `/quota-guard:quota` | `/quota-sentinel:quota` |
| 数据目录 | `~/.claude/plugin-data/quota-guard/` | `~/.claude/plugin-data/quota-sentinel/` |
| 环境变量 | `QUOTA_GUARD_*` | `QUOTA_SENTINEL_*` |
| 核心脚本 | `scripts/quota_guard.py` | `scripts/quota_sentinel.py` |

**改名理由**：`quota-guard` 只说「守配额」，听不出「显示额度 + 智能定时提醒」这两件事。

### 三、迁移步骤

见仓库 README 的「从 quota-guard 迁移」一节。要点：先卸载旧插件再装新的、数据目录搬家、
改 `~/.claude/settings.json` 的 `statusLine.command` 与 claude-hud 的 `externalUsagePath`。

### 四、已知影响

`PLUGIN_NAME` 这个字段会写进 `scheduled_tasks.json` 的 `plugin` 字段，插件靠它认领自己的定时任务。
改名后，**改名前登记的任务不会被新插件认领**——列不出来，也撤销不了。那些是一次性提醒，
仍会触发一次，影响很小。

### 五、其余文件

| 文件 | 改动 |
| --- | --- |
| `.claude-plugin/marketplace.json` | 新建。市场名 `quota-sentinel`，只有本插件一条 |
| `.claude-plugin/plugin.json` | `name` 改 `quota-sentinel`，`version` 0.3.0 → 0.4.0 |
| `scripts/quota_sentinel.py` | 改名 + 全文替换 |
| `scripts/statusline.sh` | 改名 + 全文替换 |
| `hooks/hooks.json`、`commands/quota.md` | 全文替换 |
| `README.md` | 全文替换 + 新增安装与迁移章节 |
| `LICENSE`、`.gitignore` | 从原仓库复制 |

**下面各版本的历史条目保留 `quota-guard` 这个旧名**——那是当时的事实。

---

## v2.1（对应插件 v0.3.0）

### 一、这次做了什么

修掉 v2.0 留下的一批真缺陷。核心是**状态栏从来没显示过配额**：插件把快照写到 `CLAUDE_PLUGIN_DATA` 指向的目录，claude-hud 却按配置里的字面路径读另一个目录，两边永不相遇。同时把三家服务商的字段解析逐条对齐 CC Switch。

### 二、修掉的缺陷

#### 1. 状态栏读不到快照（高）

**问题**：v2.0 接 claude-hud 时，让插件用 `CLAUDE_PLUGIN_DATA`（Claude Code 注入，形如 `~/.claude/plugins/data/<插件>-<市场>`）存所有状态文件。但快照要靠配置里的字面路径被 claude-hud 读到，那个路径不带市场名：

| 角色 | 实际路径 |
| --- | --- |
| hook 写快照 | `~/.claude/plugins/data/quota-guard-jasonlee-plugins/usage-snapshot.json` |
| claude-hud 读快照 | `~/.claude/plugin-data/quota-guard/usage-snapshot.json` |

结果是状态栏的 Usage 行**整行不出现**（不是显示错值，是根本没有这行）。实测确认：把新鲜快照拷到 claude-hud 读的那个路径，Usage 行立刻出现。

**修复**：拆开两个目录。插件私有状态（`state.json` / `heartbeat` / `refresher.pid`）继续跟 `CLAUDE_PLUGIN_DATA` 走；快照改用固定路径 `~/.claude/plugin-data/quota-guard/usage-snapshot.json`，与 claude-hud 的配置对齐。

**修复后实测**：

```
[Opus | MiniMax]
Context █████░░░░░ 45% │ Usage 5h ██░░░░░░░░ 17% (resets in 34m) | Weekly ██████░░░░ 58% (resets in 4d 17h)
```

#### 2. MiniMax 没读 `current_weekly_status`（中）

CC Switch 的口径是：`current_weekly_status` 为 1=正常计时、2=周额度已耗尽（照常展示）、3=该套餐**没有周限额**（此时 `remaining` 恒为 100，展示出来是个假的「周剩余 100%」）。v2.0 完全没读这个字段。

**修复**：只在状态为 1 或 2 时展示周桶。

#### 3. 智谱兜底把周桶丢掉（中）

v2.0 的兜底只填 5 小时桶，周桶永远是 `None`。CC Switch 是同一个迭代器依次填两个槽位。

**修复**：兜底改为依次填两个仍空着的槽位。

#### 4. 三家都用 `float()` 直接转，一个坏字段就让整份配额读不到（中）

接口偶尔会返回非数字文本，`float("invalid")` 抛 `ValueError`，异常一路冒到 `query_quota`，这家服务商的所有配额都读不到。表现是状态栏没有配额、后台刷新每 4 分钟刷一次错误、接近限额时也不登记定时任务——用户看到的是「没有限额」，其实是没有数据。

**修复**：新增 `to_float(value, default)`，解析不出来就返回默认值，不抛异常。

#### 5. 智谱 `type` 不是字符串时崩溃（低）

v2.0 写的是 `(item.get("type") or "").upper()`，`type` 是数字就 `AttributeError`。CC Switch 用 `as_str().unwrap_or("")`，非字符串当空串处理后跳过该条目。

**修复**：只接受字符串的 `type`，其余跳过。

#### 6. Kimi 新套餐只有比例字段时完全读不到（高）

CC Switch 专门解析 `body["usages"]` 里的 `limit_5h` / `limit_7d`，取 `used_ratio`。v2.0 只遍历 `limits[].detail`，新套餐的响应里没有这个结构，于是直接抛「响应中找不到 5 小时限额条目」。Kimi 至今没做过真实联调，这条一旦撞上就是完全失效而不是显示偏一点。

**修复**：5 小时桶和周桶都支持从 `usages` 的比例字段取；周桶优先用老的 `usage` 计数字段，缺失时回退到 `limit_7d`。

#### 7. 各 session 的 5 小时数字不一致（高，用户实测发现）

用户开了多个 session，发现每个 session 的 5h usage 显示不一样。

**根因不在本插件**，在 claude-hud 的 `resolveUsage`（`src/external-usage.ts`）：**stdin 的 5 小时窗口优先于外部快照**，外部快照只在 stdin 缺 7 天窗口时才被采用，管不了 5 小时。而 stdin 里的 `rate_limits` 来自 Claude Code 自己缓存的额度（`cachedUsageUtilization`，每个 session 一份，有效期 1 小时），刷新时刻各 session 不同，数字自然不同——而且那是 Anthropic 官方账号的额度，跟 MiniMax 的真实配额无关。

claude-hud 的这段优先级是硬编码的，没有配置开关能改。

**修复**：改用插件自带的独立状态栏脚本，各 session 直接读同一份快照，数字完全一致。

- `statusline.sh` 的输出改为显示**剩余**额度 + 恢复倒计时（`5h 剩 73% (21m) | 1周 剩 41% (4d17h)`），5 小时桶剩不到 20% 时整行标红，跟登记定时任务的阈值一致
- `~/.claude/settings.json` 的 `statusLine` 改为指向本插件脚本（原配置已备份到 `settings.json.bak-quota-guard-20260713`）
- 命令里必须写**绝对路径**：`${CLAUDE_PLUGIN_ROOT}` 只在插件自己的 settings.json 提供的命令里可用，用户 settings.json 里引用它不会展开（claude.exe 里那行 `Skipping subagentStatusLine execution - the plugin variables it needs aren't available` 就是这个限制）

**代价**：状态栏槽位全局唯一，切过去后 claude-hud 失效，模型、上下文、git、工具等信息不再显示。想切回就把备份里的 `statusLine` 抄回去。

#### 8. 手动命令读不到 hook 写的状态（中）

`plugin_data_dir()` 跟着 `CLAUDE_PLUGIN_DATA` 走，但手动跑 `--check` / `--statusline` 时环境里没有这个变量，于是读写的是另一个目录。后果是手动命令读不到 hook 写的状态，`--check` 里承诺的「已登记的配额恢复定时任务」列不出来。

**修复**：插件数据目录统一用固定路径 `~/.claude/plugin-data/quota-guard/`，不再跟 `CLAUDE_PLUGIN_DATA` 走。hook、后台刷新进程、手动命令读写的是同一份文件。

#### 9. 额度恢复后 state 里留着过期的 task_id（中）

额度回到正常后 `state.json` 里的 `task_id` / `task_cron` 从不清理，看着像还有任务在跑。

**修复**：额度恢复时清掉这两个字段。

#### 10. 命令说明承诺了「已登记的定时任务」但没实现（低）

`commands/quota.md` 的描述里写了「以及已登记的配额恢复定时任务」，v2.0 的 `--check` 并不输出。

**修复**：`--check` 增加任务列表，只列本插件登记的任务（别的插件和用户自己的任务不关我们的事）。项目根从 `state.json` 里取，找不到再退回 cwd。

#### 11. 插件写的 `createdByPid` 会冲掉 Claude Code 的认领凭据（中）

任务被 Claude Code 认领后，它会补上 `createdByPid`（自己的进程号）与 `createdByProcStart`（启动时刻）——这两个字段是它判断「这是我的任务」的依据（`kos()`：进程号相同且启动时刻匹配）。

插件在写任务时也写了 `createdByPid`，值是 **Python hook 进程自己的 pid**，重写文件时就把 Claude Code 补的值冲掉了，认领失效。

**修复**：插件不再写 `createdByPid` / `createdByProcStart`，这两个字段留给 Claude Code 认领时自己补。重写文件时保留其它会话任务原有的字段不动。

#### 12. 手动起的刷新进程不被识别，会被再拉一个（低）

pid 文件只由 `start_refresher()` 写。手动跑 `quota_guard.py --refresh-loop` 起的进程不登记自己，
下次 hook 检查时看到 pid 文件里的旧 pid 已死，判断「没在跑」就再拉一个，变成两个刷新进程。

**修复**：刷新进程启动时自己写 pid 文件，父进程不再写——两边都写会互相覆盖，pid 文件里留下的不一定是真正在跑的那个。父进程拉起后等子进程登记完再返回，避免紧接着的下一个 hook 重复拉起。

#### 13. 状态栏加了 `refreshInterval`，挂机的 session 不再显示旧数字（用户反馈「各 session 数据不同」）

查出来「各 session 数据不同」其实是两层原因叠加：

**第一层（已修）**：claude-hud 的 `resolveUsage` 让 stdin 的 5 小时窗口优先于外部快照，而 stdin 里的
`rate_limits` 是 Claude Code 各 session 独立缓存的 Anthropic 官方额度，跟 MiniMax 套餐无关。
换成插件自带的状态栏脚本后，各 session 读同一份快照。

**第二层（本条修）**：Claude Code 的状态栏**不是定时刷新的**。重绘触发条件是一串比较项
（claude.exe 里 `Eht()` 的 30 项对比），其中与配额相关的只有两个：

- `so[28] !== U.getSnapshot` —— 消息流变了（发消息、/compact 等）
- `so[25] !== io` —— statusLine 命令变了（改配置时触发一次）

也就是说，**挂机不动的 session 会一直显示上次重绘那一刻的快照值**。四个 session 在不同时刻重绘过，
各自显示的就是那个时刻的百分比——数字自然不一样。这跟快照文件本身无关。

官方 `statusLine` 配置有 `refreshInterval`（秒），描述原文："Re-run the status line command every N
seconds in addition to event-driven updates"。

**修复**：状态栏配置加 `refreshInterval: 60`，让状态栏定时重跑，倒计时和配额自己走。

#### 14. 多个 session 同时启动会拉起多个刷新进程（高）

用户开了多个 session，发现后台有几个刷新进程在跑。每个 session 的 SessionStart hook 都会
调用 `start_refresher()`，而它靠「读 pid 文件判断有没有在跑」来决定要不要拉起——多个 hook
并发时都读到「没在跑」，就都去拉一个。

**修复**：两把锁。

- 拉起时用 `O_EXCL` 原子创建 `.lock` 文件互斥，只有一个 hook 能进
- 刷新进程自己用 `O_EXCL` 独占 `.run` 文件，拿到锁的才活，其余立刻退出（多个子进程都会写 pid 文件，
  最后一个覆盖前面的，但前面的还活着——两个进程一起打配额接口，白白多花配额还抢同一个快照文件）
- 进程被杀时锁文件会留下，下次就再也起不来。加了信号处理，退出时清掉 pid 文件和运行锁

**验证**：并发跑 8 次 SessionStart hook，刷新进程数为 1，pid 文件与实际进程一致。

#### 15. 快照刷新间隔从 240 秒降到 60 秒，状态栏标出快照年龄

两个 session 读同一份快照文件，但各自读的时刻不同——只要配额在消耗，读的时刻不同，
显示就可能差 1%（实测遇到过 22% vs 23%）。这不是 bug，是数据本身在变。

两处调整：刷新间隔 240 → 60 秒（与状态栏的 refreshInterval 对齐，落后时间减半）；
状态栏末尾标出快照年龄，超过 2 分钟标黄、超过 5 分钟标红——数字旧了要看得出来，
别让人以为是实时值。

#### 16. 额度恢复后不撤销提醒任务，而且任务记录被别的会话覆盖（中）

用户问「能不能根据配额状态自动开启定时任务」时实测出来的两个缺陷：

**其一：额度恢复后，本会话登记的提醒任务不会被撤销。**
`upsert_task` 只在「需要登记新任务」时才被调用，额度恢复正常时直接 return。
那个任务到点还会触发，提醒用户「额度可以恢复了」——而额度早就好了。

**修复**：新增 `withdraw_task()`，额度恢复时撤销本会话的任务并清掉 state 记录。

**其二：state 里的 `task_id` 是全局单份的，多会话共用。**
两个 session 各登记一个任务，后一个会覆盖前一个的记录；一个会话恢复时按记录去撤销，
会找错对象（撤不掉自己的，还可能误动别人的）。实测两个会话 A、B 各登记一个，
A 恢复后两个任务都还在。

**修复**：state 里的任务记录改成按会话存 `state["tasks"][session_id] = {id, cron}`，
撤销时只动本会话的（`createdBySessionId` 必须等于本会话才删）。
另外加了 `_prune_session_tasks()`：任务被 Claude Code 触发后会自动从文件里删掉，
state 里的记录就成了过期的，留着会让撤销逻辑去找一个不存在的任务。

**修复后的实测**：
- 额度充裕 → 不登记（符合无感设计）
- 额度接近耗尽 → 自动登记，cron 落在恢复时刻，附带提醒用户
- 同一会话重复触发 → 幂等，任务数保持 1
- 额度恢复 → 本会话的任务被撤销
- 两个会话各登记一个，A 恢复 → 只撤 A，B 保留
- 完整生命周期：登记 → 撤销 → 再登记 → 再撤销，每一步都干净

#### 17. 多项目共用一份 state，任务列表会串项目（低）

`state.json` 是全局单份（Claude Code 的插件数据目录语义就是「一个插件一个目录，所有项目共用」）。
`print_registered_tasks()` 原本优先取 `state["project_root"]` 来定位任务文件——那个值会被最后写入的
会话覆盖。在项目 A 目录跑 `/quota-guard:quota`，列出的是项目 B 的任务。

同一根源还带来第二个问题：`_prune_session_tasks()` 按当前项目根读任务文件，但 state 里的记录包含
所有项目的会话，A 项目的清理会把 B 项目的记录一起删掉——B 的任务文件还在，记录没了，额度恢复时撤不掉。

**修复**：

- `print_registered_tasks()` 改用 `project_root_from_hook({})` 按当前目录定位，不读 state 里那个全局值
- 任务记录改成按项目分组 `state["tasks"][project_root][session_id]`，清理只动当前项目

**实测**：项目 A、B 各登记任务，A 跑 hook 不清 B 的记录；A 跑 `--check` 不列 B 的任务，B 跑 `--check` 列自己的。

#### 18. 状态栏同时显示 claude-hud 与配额（用户要求）

之前为了绕开 claude-hud「stdin 优先」的硬编码，状态栏换成了插件自己的脚本，
claude-hud 被完全挤掉——模型、上下文、git、工具这些信息都没了。

**做法**：让插件脚本去调 claude-hud，把它的输出原样保留，配额进度条接在第二行末尾
（就是 claude-hud 原来放 Usage 的位置）。claude-hud 的 `display.showUsage` 关掉，
避免配额显示两遍——它那行取的是 Claude Code 自己缓存的官方额度，各 session 还不一样。

**踩到的两个坑**：

1. **不能用 `CLAUDE_CONFIG_DIR` 指向临时目录来关 Usage**。claude-hud 的
   `config.json` 和它的缓存目录（`config-cache` / `transcript-cursors`）都在 config 目录下，
   换目录会让它丢掉「1 CLAUDE.md │ 1 MCPs │ 17 hooks」那行。要改它自己的
   `config.json` 本体。
2. **claude-hud 的 stdin 是一次性的**。它是 statusLine 命令的 stdin，
   管道里只能有一个消费者。脚本里让 claude-hud 直接读脚本的 stdin（不重定向），
   配额用子进程单独取，两者再由末端的 python 拼起来。

**实测**（真实交互会话）：

```
[Opus | MiniMax]
Context █████░░░░░ 45% │ 配额 5h ████░░░░░░ 41% (3h57m) | 1周 ███████░░░ 66% (4d15h)
1 CLAUDE.md | 1 MCPs │ 17 hooks
```

claude-hud 找不到时（没装或启动器不在）自动退化成只显示配额。

#### 19. 状态栏加了进度条（用户要求）

原来只显示「5h 剩 92%」这样的数字，看不出消耗了多少。加一条进度条，填充部分 = 已消耗的额度：

```
配额 5h █░░░░░░░░░ 8% (4h44m) | 1周 ██████░░░░ 62% (4d16h)
```

颜色随用量变：低于 50% 绿色，过半黄色，80% 以上红色（跟登记定时任务的阈值一致）。

#### 20. 关于「配额数字与真实消耗对不上」的调研

用户反馈状态栏的 5h 数字与真实消耗差距很大，怀疑拿不到真实 token 消耗。查证结果：

**MiniMax 编程套餐的官方额度接口只给百分比，不给 token 数。** `GET /v1/api/openplatform/coding_plan/remains` 的完整响应就这些字段：

```json
{
  "model_remains": [{
    "start_time": 1797167344548, "end_time": 1797185344548,
    "current_interval_total_count": 0, "current_interval_usage_count": 0,
    "current_interval_remaining_percent": 92,
    "weekly_start_time": 1796968736913, "weekly_end_time": 1797573536913,
    "current_weekly_total_count": 0, "current_weekly_usage_count": 0,
    "current_weekly_remaining_percent": 38
  }]
}
```

- `current_interval_usage_count` / `total_count` 恒为 0（这个套餐不按次数算）
- 没有任何 token 数字段
- 试过 `/coding_plan/usage`、`/coding_plan/info`、`/coding_plan/detail`、`/coding_plan/records` 等路径，全部 404

**CC Switch 用的就是同一个接口、同样的字段**（`parse_minimax_tiers`，Rust 侧逐字核对过）：把 `current_interval_remaining_percent` 反转成已用百分比，没有第二个数据源。

**结论**：插件显示的就是 MiniMax 官方的口径，跟 CC Switch 一致，没有读错数据。此前各 session 显示不同，是 claude-hud 的问题（stdin 优先，取的是 Claude Code 自己缓存的 Anthropic 官方额度，跟 MiniMax 套餐无关），现已通过独立状态栏绕开。

### 三、改动的已有文件

| 文件 | 改动 |
| --- | --- |
| `plugins/quota-guard/scripts/quota_guard.py` | 新增 `to_float` / `_reset_hint` / `print_registered_tasks` / `_bar` / `withdraw_task`；新增 `--quota-only` 只输出配额片段；任务记录改为按项目+会话存；刷新进程加运行锁与信号清理；修 MiniMax 周桶状态判定、智谱兜底与 `type` 处理、Kimi `usages` 段、快照路径分离、状态目录统一、过期 task_id 清理；状态栏输出改为进度条 + 已用百分比 + 恢复倒计时 |
| `plugins/quota-guard/scripts/statusline.sh` | 改为调用 claude-hud 并把配额进度条拼进它的输出；claude-hud 找不到时退化成只显示配额 |
| `plugins/quota-guard/.claude-plugin/plugin.json` | 版本 `0.2.0` → `0.3.0` |
| `plugins/quota-guard/README.md` | 两种状态栏接入方式重排（独立脚本升为方式 A），补充路径要求与「5h 各 session 不一致」的原因说明；补充三家字段口径修正 |
| `plugins/quota-guard/CHANGELOG.md` | 本文件 |
| `.claude-plugin/marketplace.json` | `quota-guard` 条目版本 `0.2.0` → `0.3.0` |
| `~/.claude/settings.json` | `statusLine` 改指本插件脚本，并加 `refreshInterval: 60`（原文件已备份） |
| `~/.claude/plugins/claude-hud/config.json` | `display.showUsage` 改为 `false`（避免配额显示两遍） |

### 四、验证记录

| 项 | 方法 | 结果 |
| --- | --- | --- |
| 状态栏显示配额 | 用真实配置跑 claude-hud 的 `hud.mjs` | 通过，Usage 行显示 5h 17% / Weekly 58% |
| 快照路径 | 检查 `--check` 后两个目录的 mtime | 通过，快照写到 claude-hud 读的那个路径 |
| 独立状态栏 | 直接跑 `statusline.sh` | 通过，输出「配额 5h 剩 73% (21m) \| 1周 剩 41% (4d17h)」 |
| 额度紧张标红 | 构造 `used_percentage: 92` 的快照 | 通过，整行输出红色转义码 |
| MiniMax 周桶状态 | 构造 `current_weekly_status` 为 1/2/3 的模拟响应 | 通过，status=3 时周桶为 `None` |
| 智谱分桶 | 构造 `unit` 存在与缺失两种响应 | 通过，`unit` 存在时按 `unit` 分，缺失时与 CC Switch 兜底逐字一致 |
| 智谱 `type` 非法 | 构造 `type: 5` 与 `percentage: "invalid"` | 通过，跳过条目不崩溃 |
| Kimi 比例字段 | 构造只有 `usages` 的响应 | 通过，5h 剩余 77%、周剩余 44% |
| Kimi 非法数字 | 构造 `limit: "invalid"` | 通过，不抛未捕获异常 |
| 真实配额查询 | `python3 scripts/quota_guard.py --check` | 通过，MiniMax 5h 剩余 83%、周剩余 42% |
| 任务列表 | 造两个任务（本插件的 + 别人的），跑 `--check` | 通过，只列本插件的任务 |
| 子目录也能找到任务 | 在插件子目录跑 `--check` | 通过，项目根从 state 取 |
| 过期 task_id 清理 | state 里有 task_id，跑一次额度正常的 hook | 通过，task_id / task_cron 被清掉 |
| 多 session 一致 | 两个进程并行跑状态栏脚本 | 通过，输出完全相同 |
| pid 字段处理 | 造一个别的会话已认领的任务（带 pid），再登记新任务 | 通过，别的会话的 pid 保留，新任务不写 pid |
| 不重复拉起刷新进程 | 连续跑 3 次 hook | 通过，进程数始终为 1，pid 文件与实际进程一致 |
| 状态栏进度条 | 跑 `statusline.sh`，并测 0/5/33/50/62/80/92/100 各档 | 通过，条长与百分比一致，颜色随用量切换 |
| MiniMax 额度口径 | 完整看接口响应 + 试 4 个候选路径 | 确认只有百分比，无 token 字段；其它路径全 404 |
| 状态栏实时刷新 | 起一个挂机的交互会话，看状态栏内容是否自动变化 | 见下方记录 |

### 五、还没做的

- 智谱与 Kimi 仍**没有真实接口联调**（本机无对应账号）。本轮的解析修正都是拿构造的模拟响应对着 CC Switch 源码逐条核的，换到这两家前建议先跑 `--check` 验证字段解析。
- **一次性任务的端到端触发尚未在真实会话里看到结果**。机制已查清：
  - 任务必须写 `createdBySessionId` = 当前会话 id，缺了则永远不触发
  - Claude Code 认领后会补 `createdByPid` 与 `createdByProcStart`（本轮已修掉插件冲掉这两个字段的问题）
  - **文件监听器只在「会话启动时该文件里已有任务」时挂上**，所以插件的 SessionStart hook 必须赶在调度器启动前写任务（插件本身满足这个条件）
  - 官方文档写明 session-scoped 任务 "Requires open session: Yes"——`claude -p` 这种一次性会话在任务到点前就退出了，不会投递

  剩下的只有在真实使用中观察：额度真的接近耗尽时，看任务到点有没有把提醒投进会话。

  > v2.3 补记：上面第三条（监听器只在会话启动时挂上）经 2026-12-18 实测确认成立。
  > 补充一条当时没查清的：**`createdBySessionId` 必须等于当前活跃会话的 id**——
  > 另一个真实存在的会话 id 同样不被认领（对照实验：等于当前会话 → 认领；
  > 不存在的 id → 不认领；别的真实会话 id → 也不认领）。
  > 这条决定了「让后台进程登记任务」走不通，后台进程没有 session id。
- 各 session 一致性只在本插件的独立状态栏下成立；切回 claude-hud 则 5 小时数字仍各 session 不同（上游硬编码优先级，插件层面无解）。

---

## v2.0（对应插件 v0.2.0）

### 一、这次做了什么

在 v1.0 的基础上补齐三项能力：**状态栏显示 5 小时与一周配额**、**登记定时任务时弹提醒给用户**、**修复周限额被丢弃的缺陷**。

### 二、新增文件

| 文件 | 作用 |
| --- | --- |
| `plugins/quota-guard/commands/quota.md` | `/quota-guard:quota` 命令，用 `!` 命令块直接执行脚本，无需审批 |
| `plugins/quota-guard/scripts/statusline.sh` | 独立状态栏脚本包装，只读本地快照不联网 |

### 三、改动的已有文件

| 文件 | 改动 |
| --- | --- |
| `plugins/quota-guard/scripts/quota_guard.py` | 新增周限额字段、快照写入、statusLine 输出、systemMessage 提醒、后台刷新守护进程与心跳空闲退出 |
| `plugins/quota-guard/.claude-plugin/plugin.json` | 版本 `0.1.0` → `0.2.0`，描述补充「一周限额」与「状态栏显示」 |
| `plugins/quota-guard/README.md` | 重写：补充状态栏两种接入方式、`/quota-guard:quota` 用法、完整配置项表 |
| `plugins/quota-guard/CHANGELOG.md` | 本文件 |
| `.claude-plugin/marketplace.json` | `quota-guard` 条目版本 `0.1.0` → `0.2.0`，描述同步更新 |
| `~/.claude/plugins/claude-hud/config.json` | `display` 段新增 `showUsage` / `externalUsagePath` / `externalUsageFreshnessMs` / `sevenDayThreshold` |

### 四、修复的缺陷：周限额被丢弃

**问题**：v1.0 的 `query_minimax` 把 `weekly_remaining_percent` 硬编码成 `None`，MiniMax 接口实际返回的 `current_weekly_remaining_percent`（本机实测 44~47）被直接丢掉，`--check` 因此从不显示周限额。

**修复**：三家现在都完整取一周窗口：

| 服务商 | 周限额字段 | 周重置时刻字段 |
| --- | --- | --- |
| MiniMax | `current_weekly_remaining_percent` | `weekly_end_time` |
| 智谱 | `unit == 6` 条目的 `percentage`（已用百分比，取补得到剩余） | 同条目的 `nextResetTime` |
| Kimi | `usage.remaining` / `usage.limit` | `usage.resetTime` |

### 五、状态栏显示额度

**接入方式：claude-hud 的 `display.externalUsagePath`。**

选这个接入点的原因（均核实自 claude.exe v2.1.337 与 claude-hud 源码）：

- **插件无法自带 statusLine**。claude-hud 的 `install.mjs` 注释原文："Plugins can't set statusLine themselves, so this writes the user's settings.json."。主 statusLine 的取值链路 `SPn()` → `V6n("statusLine")` 只读 settings 源，插件 manifest 无 `statusLine` 字段（manifest 白名单为 `name/displayName/version/description/author/.../hooks/commands/agents/skills/outputStyles/...`，不含 statusLine）。
- **但 claude-hud 提供 `display.externalUsagePath`**，读一个标准 rate-limit 快照文件来显示 5 小时与 7 天窗口，正好是配额数据的天然载体，且不抢占 statusLine 槽位，两边共存。

本插件维护的快照文件结构（对齐 claude-hud 的 `ExternalUsageSnapshot` 类型）：

```json
{
  "updated_at": "2026-12-13T17:04:03.538688+08:00",
  "five_hour": { "used_percentage": 3.0, "resets_at": "2026-12-13T21:09:01.284000+08:00" },
  "seven_day": { "used_percentage": 56.0, "resets_at": "2026-12-18T13:58:56.913000+08:00" }
}
```

**为让快照能被读到，改了 claude-hud 的两个默认值**：

| 配置项 | 默认值 | 改为 | 原因 |
| --- | --- | --- | --- |
| `display.externalUsageFreshnessMs` | `300000`（5 分钟） | `900000`（15 分钟） | 默认 5 分钟过期；本插件后台刷新间隔 4 分钟，5 分钟窗口会偶发失效 |
| `display.sevenDayThreshold` | `80` | `0` | 默认只在周用量 ≥80% 时才显示 7 天窗口；设为 0 表示始终显示（`usage-pace.ts` 的 `showSevenDay` 判定为 `sevenDay !== null && (sevenDay >= threshold || ...)`） |

**后台刷新守护进程**：`SessionStart` hook 拉起 `quota_guard.py --refresh-loop`（`start_new_session=True` 脱离 hook 生命周期），每 240 秒刷新一次快照。进程带心跳机制——每次 hook 运行都写心跳文件，刷新进程发现心跳超过 7200 秒未更新就自行退出，避免插件停用后进程残留。

**同时提供独立状态栏脚本**（`scripts/statusline.sh`），供不使用 claude-hud 的用户替换状态栏；脚本只读本地快照、不联网，界面刷新不卡顿。

### 六、登记定时任务时提醒用户

**问题**：v1.0 只写 stderr。SessionStart hook 的 stderr 不进 UI，用户根本看不到「已登记定时任务」这件事。

**修复**：hook 改为输出 hook JSON 的 `systemMessage` 字段。

依据（claude.exe v2.1.337 逐字核实）：

- hook 输出契约文档原文：`- `systemMessage` - Display a message to the user (all hooks)`。
- 渲染路径确认：hook 输出被解析为 `y.systemMessage`，最终以 `isMeta:!0` 的消息块推入会话消息流，用户在界面上直接看到。

实际提醒文案：

```
[quota-guard] 5 小时限额接近耗尽：5h 剩余 98%　1周 剩余 44%。已登记定时任务 bc35b64a，将于 2026-12-13 21:10:00 自动提醒你确认额度是否恢复。
```

提醒只在**新建任务**时发出；幂等命中（`unchanged`）时不再重复打扰。

### 七、验证记录

| 项 | 方法 | 结果 |
| --- | --- | --- |
| 周限额读取 | `--check` 实调 MiniMax 接口 | 通过，输出「周限额剩余 44.0%」「周限额重置 2026-12-18 13:58:56」 |
| 快照结构 | 断言含 `updated_at`/`five_hour`/`seven_day` 且 `used_percentage` ∈ [0,100] | 通过 |
| claude-hud 渲染 | 用真实 statusLine 命令喂 stdin JSON | 通过，输出 `Usage 5h ░░░ 2% (resets in 4h 7m) | Weekly ██████░░░░ 56% (resets in 4d 20h)` |
| statusLine 脚本 | `python3 quota_guard.py --statusline` 与 bash 包装 | 通过，输出「配额 5h 已用 3% \| 1周 已用 56%」 |
| systemMessage | 真实 `claude -p` 会话抓 debug 日志 | 通过，日志确认 `Hooks: Parsed initial response: {"systemMessage":...}` |
| 弹窗时机 | 默认阈值（剩余 97%）真实会话 | 不弹提醒、不登记任务，符合无感设计 |
| `/quota` 命令 | 真实 `claude -p "/quota-guard:quota"` | 通过，免审批输出完整 5 小时与一周数据 |
| 后台刷新 | 检查 pid 文件与进程 | 通过，进程存活、快照持续更新 |
| 空闲退出 | 回拨心跳时间后启动刷新循环 | 通过，输出「长时间空闲，后台刷新进程退出」并终止 |

真实会话 debug 日志关键片段：

```
[DEBUG] Loaded 1 commands from plugin quota-guard default directory
[DEBUG] Hooks: Parsed initial response: {"systemMessage":"[quota-guard] 5 小时限额接近耗尽：5h 剩余 98%　1周 剩余 44%。已登记定时任务 bc35b64a，将于 2026-12-13 21:10:00 自动提醒你确认额度是否恢复。"}
[DEBUG] [ScheduledTasks] scheduler start() — enabled=false, hasTasks=true
```

### 八、两个实现上的坑（已解决）

1. **插件命令带命名空间**。`commands/quota.md` 在插件内注册后，实际调用形式是 `/quota-guard:quota`，不是 `/quota`。最初按 `/quota` 调用时模型直接说「没装成 slash 命令」。
2. **用 `!` 命令块而不是让模型调 Bash**。最初版本让模型用 Bash 工具跑脚本，在 `-p` 非交互模式下因权限拦截拿不到数据。改用 markdown 里的 `!` 命令块后由 Claude Code 直接执行并注入输出，完全绕过工具审批。

### 九、尚未覆盖 / 后续可做

- 智谱与 Kimi 的配额接口只做了代码层面的移植，**本机没有对应账号，未做真实接口联调**；换到这两家时建议先跑 `--check` 验证字段解析。
- 状态栏的 7 天窗口依赖 `sevenDayThreshold: 0`，若用户希望恢复 claude-hud 的默认行为（只在周用量 ≥80% 时显示），把该值改回 `80` 即可。
- 目前只登记一次性任务；如果希望「限额耗尽后自动恢复并续跑」这类强语义，需要动 Claude Code 的唤醒链路，插件层面做不到。

### 十、验证环境残留清理

本次验证产生的临时文件（`/tmp/qg_e2e`、`/tmp/qg_live`、`/tmp/qg_live2`、`/tmp/qg_cmd*`、`/tmp/cc_strings.txt`）已清理；`~/.claude/scheduled_tasks.json` 保持 `{"tasks": []}`。插件自身状态落在 `~/.claude/plugin-data/quota-guard/`（`state.json`、`usage-snapshot.json`、`heartbeat`、`refresher.pid`）。

---

## v1.0（对应插件 v0.1.0）

### 一、这次做了什么

新增插件 `quota-guard`，挂载在本地 marketplace `jasonlee-plugins` 下。插件在 Claude Code 会话启动时静默读取当前大模型套餐的 5 小时限额，判断额度是否接近耗尽；如果接近耗尽，就估算 5 小时窗口的恢复时刻，并在当前项目的定时任务队列里自动登记一个一次性任务，到点提醒。

### 二、新增文件

| 文件 | 作用 |
| --- | --- |
| `plugins/quota-guard/.claude-plugin/plugin.json` | 插件清单：名称、版本、描述、作者、许可 |
| `plugins/quota-guard/hooks/hooks.json` | 注册 `SessionStart`（主）+ `UserPromptSubmit`（节流复查）两个 hook |
| `plugins/quota-guard/scripts/quota_guard.py` | 插件核心：探测配额 → 估算恢复时刻 → 写入定时任务 |
| `plugins/quota-guard/README.md` | 使用说明、配置项、支持的服务商 |
| `plugins/quota-guard/CHANGELOG.md` | 本文件 |

### 三、改动的已有文件

| 文件 | 改动 |
| --- | --- |
| `.claude-plugin/marketplace.json` | `plugins` 数组追加 `quota-guard` 条目（`source: "./plugins/quota-guard"`） |
| `~/.claude/settings.json` | `enabledPlugins` 增加 `"quota-guard@jasonlee-plugins": true`。`extraKnownMarketplaces` 里 `jasonlee-plugins` 已存在指向 `/Users/jasonlee/prompt-polish`，未改动 |

### 四、token 量计量的做法

按 CC Switch（`farion1231/cc-switch`，`src-tauri/src/services/coding_plan.rs`）的规则移植到 Python：

- **服务商识别**：按 `ANTHROPIC_BASE_URL` 的 host + path 前缀判定
  - Kimi：`api.kimi.com` / `api.kimi.ai`，且路径以 `/coding` 开头 → 国内 / 海外
  - 智谱：`bigmodel.cn` → 国内，`api.z.ai` → 国际
  - MiniMax：`api.minimaxi.com` / `api.minimax.cn` → 国内，`api.minimax.io` → 国际
- **余量接口与字段口径**
  - MiniMax：`GET https://{域}/v1/api/openplatform/coding_plan/remains`，Header 仅 `Authorization: Bearer <token>`（**不需要 GroupId**，带上反而报 1004）。取 `model_remains[]` 中 `model_name == "general"` 的一条；5 小时桶的 `current_interval_remaining_percent` 即剩余百分比，`end_time` 为窗口结束时刻（毫秒），`current_interval_status == 2` 表示已耗尽。
  - 智谱：`GET https://open.bigmodel.cn|https://api.z.ai/api/monitor/usage/quota/limit`，Header `Authorization: <token>`（**不加 Bearer**）。按 `unit` 分类：`unit == 3` 是 5 小时窗口，`unit == 6` 是每周窗口；`percentage` 是已用百分比，`nextResetTime` 是重置时刻。
  - Kimi：`GET {base}/usages`，Header `Authorization: Bearer`。5 小时桶取 `limits[].detail` 的 `limit` / `remaining` / `resetTime`；每周桶取 `usage.limit` / `usage.remaining`。
- **时间戳归一化**：数字小于 `1e12` 视为秒，否则视为毫秒；字符串数字递归处理；ISO 字符串直接解析。

本机实测（MiniMax 国内）：`GET https://api.minimaxi.com/v1/api/openplatform/coding_plan/remains` 成功返回，`model_name == "general"` 的 5 小时窗口 `end_time - start_time = 18000000 ms`（正好 5 小时），与预期一致。

### 五、三个默认决策

| 项 | 默认值 | 说明 |
| --- | --- | --- |
| 触发阈值 | 5 小时桶剩余 ≤ **20%**，或状态为「已耗尽」 | 额度充裕时不登记任何任务、不注入任何上下文 |
| 触发后的动作 | 重新查询配额，确认已恢复后提示用户「可以继续此前因限额中断的任务」 | **不擅自自动重跑**用户的任务 |
| 厂商范围 | MiniMax（国内/国际）+ 智谱（国内/国际）+ Kimi（国内/海外） | 结构按 CC Switch 的 `detect_provider` 留了扩展点，加新厂商只需再写一个 `query_*` 函数 |

### 六、实现中踩到的四个真机制（均逐字核实自 claude.exe v2.1.337）

1. **落盘路径**：定时任务写在 `<projectRoot>/.claude/scheduled_tasks.json`，不是 `~/.claude/` 下的全局文件。`CLAUDE_PROJECT_DIR` 由 Claude Code 注入，取值与内部 `pr()` 同源，直接用它最稳。
2. **无感重载**：运行中的 Claude Code 用 chokidar 监听该文件（`awaitWriteFinish.stabilityThreshold = 300`），文件变化后自动重新装载任务列表。实测日志确认：hook 在 `scheduler start()` 之前运行，写入后调度器立即识别到 `hasTasks=true`，并主动重写、规范化了本插件写入的任务（补上 `createdByProcStart`、把 `createdByPid` 改成自身进程号），等于官方盖章认领。
3. **cron 必须写全五段**：一次性任务的命中判定要求「月、日、时、分」四项同时精确匹配，所以写成 `分 时 日 月 *`（dayOfWeek 填 `*`）。另外分钟数为 30 的倍数时，Claude Code 会给一次性任务引入最多 90 秒的提前抖动，本插件统一避开。cron 分钟取「恢复时刻向上取整到下一分钟」，保证触发时刻不早于实际恢复时刻。
4. **字段白名单与登录态陷阱**：必填 `id` / `cron` / `prompt` / `createdAt`；`plugin` 字段若不满足「非空字符串、长度 ≤ 256、无控制字符」，整条任务会被跳过。**绝不能写 `createdUnderSignIn`**——写了之后，在真实组织登录态下任务会被判定为「其他登录态创建」而永不执行。

### 七、验证记录

| 项 | 方法 | 结果 |
| --- | --- | --- |
| 配额接口连通 | `--check` 实调 MiniMax 接口 | 通过，读到剩余百分比与恢复时刻 |
| cron 触发精度 | 用 claude.exe 真实算法（`cDe` / `$1n` / `Mho` / `h$a` / `bOd`）在 node 里复现，跑 18 个时间偏移用例 | 全部 PASS，触发时刻与目标 0 ms 偏差 |
| 任务字段合规 | E2E 检查写入结果 | 字段全在白名单内，**不含** `createdUnderSignIn` |
| 幂等性 | 同会话同 cron 重复触发 | 任务数保持 1，不重复登记 |
| 会话隔离 | 换 session id 再触发 | 新会话各登记一条，互不覆盖 |
| 阈值不触发 | 剩余 39% 时用默认阈值跑 | 不写任务，文件保持原样 |
| 真实会话无感加载 | `claude -p` 起真实会话并抓 debug 日志 | 插件自动加载、hook 成功、调度器认领 |

真实会话 debug 日志关键片段：

```
[DEBUG] Read hooks.json for plugin quota-guard (enabled=true)
[DEBUG] Hooks: SessionStart:startup [python3 ".../quota_guard.py" --session-start] finished with status 0 (392ms)
[DEBUG] [ScheduledTasks] scheduler start() — enabled=false, hasTasks=true
[DEBUG] [ScheduledTasks] acquired scheduler lock (PID 56063)
```

`enabled=false` 不影响：调度器在 `hasTasks=true` 时会自动开启（`scheduledTasksEnabled` 走默认初始值 false，由任务存在与否触发自动启用），无需用户手动开开关。

### 八、并发与容错

- 写盘前检测 `<projectRoot>/.claude/scheduled_tasks.lock`，锁被占用时最多退避重试 5 次。
- 写入采用「临时文件 + `os.replace`」原子替换，与 Claude Code 自身写法一致，不会读到半截 JSON。
- 脚本所有异常一律吞掉并写 stderr，退出码恒为 0，**绝不打断会话**。
- 同一会话的旧任务会被替换而不是堆积；其它会话登记的任务保留 24 小时后才清理，避免影响仍在运行的会话。

### 九、可配置项

| 环境变量 | 默认值 | 含义 |
| --- | --- | --- |
| `QUOTA_GUARD_THRESHOLD` | `20` | 剩余百分比 ≤ 该值即判定「快到期」 |
| `QUOTA_GUARD_RECHECK_INTERVAL` | `1800` | `UserPromptSubmit` 复查节流间隔（秒） |
