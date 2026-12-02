# local-ext — TSP 本地扩展包

本目录是 [tick-stock-panel](https://github.com/HoldSworder/tick-stock-panel) fork 的**全部自研代码**。
上游不碰的目录，跟上游同步用 `git rebase upstream/main`。

## 核心补丁 0 处

**上游源码零改动。** 部署直接用官方 GHCR 镜像，不需要自己构建。
（曾实现过一版 `read:portfolio` 核心补丁，已完整回退，见最后一节。）

| 项 | 目录 | 做什么 | 改上游代码？ |
| --- | --- | --- | --- |
| P0-1 | `plugins/tencent_cn/` | 腾讯数据源插件：补复权因子 + 实时快照 | 否，上游插件契约 |
| P0-2 | `migration/import_stock_agent.py` | 把 stock-agent 的自选/ETF 池/持仓导进来 | 否，调服务层 API |
| P0-3 | `extensions/agent_bridge/` + `mcp-http/` | 自选/持仓/信号投影成 ext-data 表 + HTTP MCP 桥 | 否，ExtCollector + read:ext |
| P0-4 | `etf-watch/` | 把 stock-agent 的 ETF 盯盘规则搬成 TSP 信号 | 否，上游信号 DSL |

## 验收状态

全部脚本都是**真机跑过**的，不是设计稿：

| 验收 | 命令 | 结果 |
| --- | --- | --- |
| P0-1 契约测试 | `pytest local-ext/tests/test_tencent_cn.py` | 23 passed |
| P0-1 端到端 | `python local-ext/scripts/e2e_pipeline.py` | 159516 07-09=0.9725、07-10=0.9050，无假缺口 |
| P0-2 导入 | `python local-ext/migration/import_stock_agent.py` | 自选 488/488、批次 5/5，幂等不翻倍 |
| P0-3 零补丁桥 | `python local-ext/tests/test_agent_bridge.py` | 488 自选 / 5 批次 / 3 信号，read:ext 可读 |
| P0-3 MCP | `python local-ext/tests/test_mcp_http.py` | 14 工具，经 read:ext 读到全量数据 |
| P0-4 规则 | `python local-ext/etf-watch/verify_etf_rules.py` | 5 信号全命中，命中率 3~5%（不刷屏） |

## 是否需要 Fork 核心

**结论：不需要。0 处核心补丁，官方镜像直接跑。**

这个问题值得单独记录，因为第一版曾经改过核心，后来验证出一条不改的路径。

### 原始障碍

外部 Agent 要回答「我持有什么」，必须读自选与批次。但上游开放接口有四个坑：

1. `api_gateway._RULES` 是**硬编码白名单**，`/api/watchlist`、`/api/lots` 不在里面；
2. `api_tokens.SCOPES` 是**硬编码元组**，扩展包没有注册新 scope 的入口；
3. 扩展包能注册 `/api/extensions/<id>/*` 路由，但这些路由在 `_RULES` 里同样返回 `None`
   —— **Token 读不到自己注册的路由**（实测确认）；
4. `read:analysis` 能读策略与回测，但用它读持仓**过宽**；`paper:trade` 是读写合一的写权限。

第一版为此加了 `read:portfolio` scope（改 2 个核心文件 + 1 个前端文件）。能跑，但要维护 fork。

### 不改核心的路径

关键点：**`/api/ext-data/*` 已经被 `read:ext` 覆盖**。所以只要能把自己的数据
变成 ext-data 表的行，Token 就自然读得到，不需要任何新 scope。

而「把数据变成 ext-data 表的行」有官方扩展点：`ExtCollector`（
`app/extensions/contracts.py`），上游自己的 `app/custom/auction_scan` 就是
同一个范式。

```
自选/批次/信号 ──ExtCollector 定时采集──▶ 三张 ext_agent_* 表
                                              │
                            read:ext 可读 ────┘
```

### 实测证据

同一张**只有 `read:market` + `read:ext` + `read:analysis`** 的 Token：

```
GET /api/ext-data/ext_agent_watchlist/rows  → 200, total=488
GET /api/ext-data/ext_agent_lots/rows       → 200, total=5
GET /api/watchlist                          → 403  ← 旧路径仍关着，权限没有扩大
```

MCP 桥经同一 Token 读到 488 自选 + 5 批次，工具总数 14 个。

### 代价与权衡

| 维度 | 核心补丁方案 | 零补丁方案（当前） |
| --- | --- | --- |
| 上游改动 | 2 个后端文件 + 1 个前端 | 0 |
| 部署 | 需自建镜像 | 官方 GHCR 镜像 |
| 上游升级 | 每次 rebase 可能冲突 | `git pull` 即可 |
| 数据新鲜度 | 实时（直读领域端点） | 受采集周期限制（默认 30 分钟） |
| 可迁移性 | 跟 fork 绑定 | `local-ext/` 可整体搬去独立仓库 |
| 读不到的东西 | — | 写操作仍必须走 UI（这本来也是设计意图） |

唯一实际代价是**数据新鲜度**：Agent 看到的是最近一次采集的快照，不是实时。
对盯盘建议这个场景够用（信号本来就是日线口径）。如果哪天需要秒级读取持仓，
再考虑提上游 PR 加一个只读 scope —— 那时也应该是先向上游提，而不是自己维护 fork。

### 自包含验证

`local-ext/` 只 import 上游的**公开契约**：

- `app.extensions`（`ExtCollector` / `ExtCollectorContext` / `ExtensionContext` / registrar）
- `app.services.ext_data`（`ExtConfig` / `ExtConfigStore` / `ExtField` / `PullConfig`）
- `app.indicators.pipeline.compute_all`（指标口径，避免自己另算导致漂移）

**不 import** 数据源插件、偏好路由、中间件、`api_gateway` 等内部模块。
（验收脚本 `tests/test_agent_bridge.py` 会调用 `api_gateway.required_scope`，
但那只是**断言权限边界**，不进入运行路径。）

自选/批次的读取用 **parquet/json 文件**（`user_data/watchlist.parquet`、
`user_data/lots/lot_*.json`），不用内部函数 —— 文件格式比函数签名稳定得多。

## 目录

```
local-ext/
├── plugins/tencent_cn/          # P0-1 数据源插件
├── migration/                   # P0-2 导入脚本
├── extensions/agent_bridge/     # P0-3 扩展包（零补丁的关键）
├── mcp-http/                    # P0-3 HTTP MCP 桥（独立 uv 项目）
├── etf-watch/                   # P0-4 ETF 盯盘信号包
├── feasibility/                 # 两项可行性评估（含实测脚本）
├── scripts/                     # 打包 / 配置 / 端到端验收
├── tests/                       # 契约测试与验收
└── deploy/                      # 部署脚本
```

## 怎么用

```bash
# 1. 打插件包
backend/.venv/bin/python local-ext/scripts/pack_plugin.py

# 2. 端到端验一次（不碰生产数据目录）
backend/.venv/bin/python local-ext/scripts/e2e_pipeline.py --data-dir /tmp/tsp-e2e

# 3. 导入 stock-agent 数据
backend/.venv/bin/python local-ext/migration/import_stock_agent.py \
    --sqlite "<stock-agent.sqlite>" --data-dir <DATA_DIR>

# 4. 装 agent_bridge 扩展包（零补丁关键一步）
backend/.venv/bin/python local-ext/tests/test_agent_bridge.py --data-dir <DATA_DIR>

# 5. 生成 ETF 规则包
backend/.venv/bin/python local-ext/etf-watch/export_etf_rules.py
```

## 已知限制：DS920+ 跑不了 TSP 本体

群晖 DS920+ 的 Intel Celeron J4125 **不支持 AVX 指令集**，TSP 依赖的 Polars
会直接 SIGILL 崩溃。这一点与是否改核心无关，是硬件限制。

实测证据：

```
/proc/cpuinfo: Intel(R) Celeron(R) J4125，无 avx/avx2/fma/bmi1/bmi2
容器启动: Exit (132) 反复重启
POLARS_SKIP_CPU_CHECK=1 后 import polars 仍 exit=132
```

所以本机（支持 AVX 的 x86/ARM）才是运行宿主；NAS 只适合当数据备份或跑不需要
Polars 的辅助服务。
