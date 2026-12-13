# 参与 quota-sentinel 开发

## 分支模型

```
feature/xxx  --PR-->  develop  --release PR-->  main
```

| 分支 | 作用 | 谁能推 |
| --- | --- | --- |
| `main` | 已发布的稳定版 | 只能通过 PR（保护规则禁止直推） |
| `develop` | 集成分支，功能分支合到这里 | 可以直推 |
| `feature/*` | 单个功能的开发 | 可以直推 |

日常流程：

1. 从 `develop` 开一个功能分支：`git checkout develop && git checkout -b feature/xxx`
2. 在功能分支上开发、提交
3. 开 PR 合回 `develop`
4. 要发版时，从 `develop` 开 PR 合回 `main`，并打 tag

`main` 的保护规则要求走 PR，但 `required_approving_review_count` 是 0——单人维护时自己开 PR 自己合就行，
GitHub 不把作者自己的 review 计入审批数，要求 1 个审批会直接把仓库卡死。

## 提交信息

用中文写清楚「为什么」，不写「做了什么」——diff 本身已经说了做了什么。

```
fix(quota-sentinel): 额度恢复后撤销提醒任务

不撤销的话，那个任务到点还会触发，提醒用户「额度可以恢复了」——而额度早就好了。
```

前缀按改动类型选：`feat` / `fix` / `docs` / `chore` / `refactor`。

## 本地验证

改完必须实际跑一遍，不能只看代码：

```bash
# 语法与编译
python3 -m py_compile scripts/quota_sentinel.py
bash -n scripts/statusline.sh

# 真实配额查询（需要本机有第三方套餐的 token）
python3 scripts/quota_sentinel.py --check

# 状态栏输出
bash scripts/statusline.sh

# 插件清单合法性
claude plugin validate --strict .
```

改了服务商字段解析的话，用构造的响应喂一遍解析函数，覆盖各家正常值与异常值：

```python
import importlib.util
spec = importlib.util.spec_from_file_location("qs", "scripts/quota_sentinel.py")
qs = importlib.util.module_from_spec(spec); spec.loader.exec_module(qs)
qs.http_get_json = lambda url, headers, timeout=8: {"构造的响应"}
print(qs.query_minimax("token", True))
```

## 改服务商字段时的注意事项

三家服务商的字段口径参照 [CC Switch](https://github.com/farion1231/cc-switch) 的
`src-tauri/src/services/coding_plan.rs`。改之前先读那份代码逐字核对，别想当然：

- 智谱分桶只认 `unit` 字段（3 = 5 小时窗口，6 = 每周窗口）。**不能改成按 `nextResetTime` 排序**——
  周期末尾每周窗口会先于 5 小时窗口重置，那样排会把两桶标反（CC Switch 踩过这个坑）。
- MiniMax 的周限额靠 `current_weekly_status` 区分：1 = 正常计时，2 = 已耗尽（照常展示），
  3 = 该套餐没有周限额（此时 `remaining` 恒为 100，展示出来是假的）。
- Kimi 的新套餐只回 `usages` 里的比例字段（`limit_5h` / `limit_7d` 的 `used_ratio`），
  老套餐回 `limits[].detail` 和 `usage`。
- 数字字段一律走 `to_float()`，不要直接 `float()`——接口偶尔返回非数字文本，直接转会让整份配额读不到。

## 定时任务机制的硬约束

插件往 Claude Code 的定时任务队列里登记任务，以下几条是逐字核实自 `claude.exe` v2.1.337 的硬约束，
改动前先读 `scripts/quota_sentinel.py` 顶部的注释：

- 定时任务落盘在 `<项目根>/.claude/scheduled_tasks.json`
- 一次性任务的 cron 必须写全五段 `分 时 日 月 *`，命中判定要求月、日、时、分四项同时精确匹配
- 分钟数要避开 30 的倍数，否则 Claude Code 会引入最多 90 秒的提前抖动
- **绝不写 `createdUnderSignIn` 字段**，写了会被判为「其他登录态创建」而永不执行
- **绝不写 `createdByPid` / `createdByProcStart`**，那是 Claude Code 认领任务时自己补的，
  写了会把它认领的依据冲掉
- 任务必须写 `createdBySessionId`（= 当前会话 id），缺了这个字段任务永远不触发
