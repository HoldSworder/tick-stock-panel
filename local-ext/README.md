# local-ext — TSP 本地扩展包

本目录是 [tick-stock-panel](https://github.com/HoldSworder/tick-stock-panel) fork 的**全部自研代码**。
上游不碰的目录，跟上游同步用 `git rebase upstream/main`，冲突面积可控。

## 四项交付

| 项 | 目录 | 做什么 | 改上游代码？ |
| --- | --- | --- | --- |
| P0-1 | `plugins/tencent_cn/` | 腾讯数据源插件：补复权因子（TickFlow 免费档缺这个）+ 实时快照 | 否，用上游插件契约 |
| P0-2 | `migration/import_stock_agent.py` | 把 stock-agent 的自选/ETF 池/持仓导进来 | 否，调上游服务层 API |
| P0-3 | `mcp-http/` | HTTP MCP 桥，给家里的 bot 只读访问面板 | **是，1 处核心补丁**（`read:portfolio` scope） |
| P0-4 | `etf-watch/` | 把 stock-agent 的 ETF 盯盘规则搬成 TSP 信号 | 否，用上游信号 DSL |

## 核心补丁（只有 1 处）

P0-3 需要在 `api_tokens.SCOPES` 加一档 `read:portfolio`，并在 `api_gateway._RULES`
登记 `GET /api/watchlist` 与 `GET /api/lots`。

**为什么必须改核心**：上游的 scope 是硬编码枚举，扩展包无法注册新 scope；而让盯盘 Agent
只拿到 `read:analysis` 又太宽（能读全部策略与回测），只给 `read:market` 又不够（看不到
自己持有什么）。所以只能加一档最小只读。

- 补丁文件：`backend/app/services/api_tokens.py`（+1 行）、`backend/app/services/api_gateway.py`（+4 行）
- 测试：`backend/tests/test_api_gateway.py` 增 7 条断言
- 向上游提的 issue/PR 草稿：`docs/upstream-patch-read-portfolio.md`

## 验收状态

全部脚本都是**真机跑过**的，不是设计稿：

| 验收 | 命令 | 结果 |
| --- | --- | --- |
| P0-1 契约测试 | `pytest local-ext/tests/test_tencent_cn.py` | 23 passed |
| P0-1 端到端 | `python local-ext/scripts/e2e_pipeline.py` | 159516 07-09=0.9725、07-10=0.9050，无假缺口 |
| P0-2 导入 | `python local-ext/migration/import_stock_agent.py` | 自选 488/488、批次 5/5，幂等不翻倍 |
| P0-3 MCP | `python local-ext/tests/test_mcp_http.py` | 13 工具、权限边界正确、无 Token 时报错可读 |
| P0-4 规则 | `python local-ext/etf-watch/verify_etf_rules.py` | 5 信号全命中，命中率 3~5%（不刷屏） |

## 目录

```
local-ext/
├── plugins/tencent_cn/          # P0-1 数据源插件（client / derive / provider）
├── migration/                   # P0-2 stock-agent → TSP 导入
├── mcp-http/                    # P0-3 HTTP MCP 桥（独立 uv 项目）
├── etf-watch/                   # P0-4 ETF 盯盘信号包
├── scripts/                     # 打包 / 配置 / 端到端验收
├── tests/                       # P0-1 契约测试 + P0-3 MCP 验收
└── deploy/                      # 群晖部署脚本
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

# 4. 生成 ETF 规则包
backend/.venv/bin/python local-ext/etf-watch/export_etf_rules.py
```
