# agent_bridge — 零核心补丁的只读 Agent 桥

把 TSP 里的**自选 / 批次持仓 / ETF 盯盘信号**投影成三张 ext-data 表，让外部只读
Agent 用**已有的 `read:ext` scope** 就能读到。

## 为什么需要它

外部 Agent 要回答「我持有什么」，必须读自选与批次。但上游开放接口有四个坑：

1. `api_gateway._RULES` 是**硬编码白名单**，`/api/watchlist`、`/api/lots` 不在里面
2. `api_tokens.SCOPES` 是**硬编码元组**，扩展包没有注册新 scope 的入口
3. 扩展包自注册的 `/api/extensions/<id>/*` 路由在 `_RULES` 里同样返回 `None`
   —— **Token 读不到自己注册的路由**（实测确认）
4. `read:analysis` 读持仓**过宽**；`paper:trade` 是**读写合一**的写权限

不改核心的解法：**`/api/ext-data/*` 已经被 `read:ext` 覆盖**。所以只要把数据变成
扩展表的行，Token 就自然读得到。

```
自选/批次/信号 ──ExtCollector──▶ ext_agent_* 表 ──read:ext──▶ Agent
```

## 三张表

| 表 id | 内容 | 字段 |
| --- | --- | --- |
| `ext_agent_watchlist` | 自选标的 | symbol / name / groups / note / added_at |
| `ext_agent_lots` | 批次持仓 | symbol / qty / cost_price / target_pct / stop_pct / buy_date / remind_date / lot_id |
| `ext_agent_signals` | 盯盘信号命中 | symbol / signal / trade_date |

全部 `snapshot` 模式：Agent 关心「现在持有什么」，不是历史回放；快照覆写不累积分区，
`ext_data/` 目录不会无限长大。

## 采集周期与新鲜度

默认 `schedule_minutes=30`，`enabled=False`（需用户在面板显式开启）。

**这是零补丁方案唯一的代价**：Agent 看到的是最近一次采集的快照，不是实时。
对盯盘建议够用（信号本来就是日线口径）。需要秒级读持仓时，应向上游提 PR
加只读 scope，而不是自己维护 fork。

## 为什么只读文件、不 import 内部模块

自选/批次的读取用的是 `user_data/watchlist.parquet` 与 `user_data/lots/lot_*.json`
**文件**，不是 `app.services.watchlist` 的私有函数。理由：

- 上游没有为「读自选/批次」暴露公开契约（这正是需要新 scope 的根本原因）；
- 文件格式是文档化的（模块 docstring 里写明），比内部函数签名稳定一个量级；
- 上游重构函数时本扩展不会跟着断；就算格式变了，最坏情况是采到空表并报 skipped，
  **不会写错数据**。

唯一 import 的内部模块是 `app.indicators.pipeline.compute_all`，目的是与面板的
MACD/MA 口径保持一致 —— 自己另算一套只会与面板漂移，那更危险。

## 信号为什么自己写了一个迷你 DSL

`_compile()` 实现了「左字段 op 右字段/常量 + 日偏移」这一最小子集，而不是
import `app.strategy.custom_signals`（内部模块）。我们导出的 5 个 `etfm_*` 信号
都落在这个子集内。上游 DSL 若扩展了语法，这里最多算不出结果并记日志，
不会写错数据。

## 安装

```bash
backend/.venv/bin/python local-ext/tests/test_agent_bridge.py --data-dir <DATA_DIR>
```

该脚本会打包 → 预检 → 安装 → 跑 `startup()` 建表 → 跑三个采集器 → 验证
`read:ext` 能读而 `/api/watchlist` 仍被拒。

手动安装走面板：设置 → 导入与备份 → 选 agent_bridge.zip。
（打包：把本目录压成根目录直接是 `extension.yaml` 的 ZIP。）

## 读法

```bash
# 自选（read:ext 即可）
curl -H "Authorization: Bearer tsp_xxx" \
  'http://panel:3018/api/ext-data/ext_agent_watchlist/rows?limit=20'

# 持仓
curl -H "Authorization: Bearer tsp_xxx" \
  'http://panel:3018/api/ext-data/ext_agent_lots/rows'
```

返回 `{id, label, mode, date, total, offset, limit, fields, rows}`。

支持服务端过滤、排序、分页（`filter` / `sort` / `offset` / `limit`），
Agent 不需要拉全量自行筛。
