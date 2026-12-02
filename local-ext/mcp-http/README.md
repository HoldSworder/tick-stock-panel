# local-ext MCP HTTP 桥（只读盯盘 Agent 入口）

把 TSP 的面板开放接口交给**外部 AI 客户端**（grokbot / openmausbot / 任何支持 HTTP MCP 的客户端）。

## 两个必须知道的约束

**1. 上游 `mcp-server/` 只能 stdio。** 它由 MCP 客户端 spawn 一个子进程拉起，Token 只能从
环境变量 `TSP_TOKEN` 读 —— 一个桥只能服务一个身份。而家里的 bot 是常驻 HTTP 服务，
多个 bot 共用同一套 MCP 地址但应各自持有不同 Token。所以这里额外提供 HTTP 传输 +
**请求级 Token 透传**：桥不存任何 Token，把调用方 `Authorization: Bearer tsp_xxx`
原样转发给面板，权限完全由面板网关裁决。

**2. 上游没有「读自选/持仓」的 scope。** `api_gateway._RULES` 是硬编码白名单，
`/api/watchlist` 与 `/api/lots` 不在里面，扩展包自己注册的 `/api/extensions/*`
路由也不在里面 —— 所以**任何 Token 都读不到自选与持仓**。

不改核心的解决办法：本仓库的 `local-ext/extensions/agent_bridge` 扩展包
把自选/持仓/盯盘信号**投影**成三张 ext-data 表，而 `/api/ext-data/*`
已有 `read:ext` 覆盖。

```
AI 客户端 ──HTTP MCP + Bearer──▶ 本桥 ──Bearer──▶ TSP 面板
                                                  │
                            自选/持仓 ──agent_bridge──▶ ext_agent_* 表
                                                  │
                                    read:ext 可读 ──┘
```

**所以本桥不依赖任何核心补丁**，与官方 GHCR 镜像直接兼容。

## 启动

```bash
uv --directory local-ext/mcp-http run --frozen python -m tsp_mcp_http.server \
    --host 0.0.0.0 --port 9123
```

客户端配置：

```json
{
  "mcpServers": {
    "tsp": {
      "type": "http",
      "url": "http://192.168.31.144:9123/mcp",
      "headers": { "Authorization": "Bearer tsp_你的只读Token" }
    }
  }
}
```

## Token 怎么发

在面板「设置 → 开放接口 → 新建 Token」按 bot 分别创建：

| bot 用途 | 建议 scope |
| --- | --- |
| 只读行情 / 看盘问数 | `read:market` |
| 盯盘 + 给持仓建议 | `read:market` `read:ext` `read:analysis` |

**不要给 `paper:trade`** —— 它读写合一，不是只读档。
自选/持仓走 `read:ext`（经 agent_bridge 投影表），不需要也不存在专门的持仓 scope。

## 工具清单

| 工具 | 需要 scope | 数据来源 |
| --- | --- | --- |
| `search_instrument` | `read:market` | `/api/kline/instruments/search` |
| `get_kline` | `read:market` | `/api/kline/daily` |
| `get_index_kline` | `read:market` | `/api/index/daily` |
| `get_market_overview` | `read:market` | `/api/overview/market` |
| `get_watchlist` | `read:ext` | `ext_agent_watchlist` 投影表 |
| `get_lots` | `read:ext` | `ext_agent_lots` 投影表 |
| `get_recent_signals` | `read:ext` | `ext_agent_signals` 投影表 |
| `get_portfolio_overview` | `read:ext` | 上面三张表一次拉齐 |
| `get_regime_state` | `read:analysis` | `/api/regime/latest` |
| `list_strategies` / `get_strategy_detail` | `read:analysis` | `/api/strategies` |
| `get_recent_alerts` | `read:analysis` | `/api/alerts` |
| `list_ext_tables` / `query_ext_table` | `read:ext` | `/api/ext-data` |

## 与上游的关系

不改上游任何代码。上游 `mcp-server/` 的 stdio 版继续可用；本目录是并列的
一套 HTTP 入口。工具定义有意重复（上游的 stdio 桥用模块级 `TOKEN` 常量，
无法改成请求级，强行改就成了上游核心补丁）。

**维护提醒**：上游新增行情/分析工具时，这里的工具表不会自动跟上。
新增工具的成本很低（一行 `_call`），但漏了不会报错，只会“工具少一个”。
需要时对照 `mcp-server/README.md` 的工具清单补齐。
