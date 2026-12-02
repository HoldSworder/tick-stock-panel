# local-ext MCP HTTP 桥（只读盯盘 Agent 入口）

把 TSP 的面板开放接口交给**外部 AI 客户端**（grokbot / openmausbot / 任何支持 HTTP MCP 的客户端）。

## 为什么需要它

上游 `mcp-server/` 只能通过 **stdio** 拉起（由 MCP 客户端 spawn 一个子进程），
且 Token 只能从环境变量 `TSP_TOKEN` 读 —— 意味着一个桥只能服务一个身份。
而家里的 bot 是 **常驻 HTTP 服务**，多个 bot 共用同一套 MCP 地址但应各自持有不同的 Token
（有的能看持仓，有的只能看行情）。

所以这里额外提供一层 HTTP 传输 + **请求级 Token 透传**：桥不存任何 Token，
把调用方 `Authorization: Bearer tsp_xxx` 原样转发给面板，权限完全由
面板网关（`api_gateway`）裁决。

```
AI 客户端 ──HTTP MCP + Bearer tsp_xxx──▶ 本桥 ──Bearer tsp_xxx──▶ TSP 面板
                                          (不存 Token, 不降权, 不扩权)
```

## 启动

```bash
uv --directory local-ext/mcp-http run --frozen python -m tsp_mcp_http.server \
    --host 0.0.0.0 --port 9123
```

客户端配置（Claude Code / Cursor / grokbot 的 `mcpServers` 形状）：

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

在面板「设置 → 开放接口 → 新建 Token」里按 bot 分别创建：

| bot 用途 | 建议 scope |
| --- | --- |
| 只读行情 / 看盘问数 | `read:market` |
| 盯盘 + 给持仓建议 | `read:market` `read:portfolio` `read:analysis` |
| 要拉扩展表的 | 再加 `read:ext` |

`read:portfolio` 是本次新增的只读档（自选 + 批次），**不含任何写操作**。
盘中下单仍只能在面板 UI 手动做，Token 永远拿不到写自选的权限。

## 工具清单

与上游 `mcp-server` 一致，额外多三个只读组合工具：

| 工具 | 需要 scope | 说明 |
| --- | --- | --- |
| `get_watchlist` | `read:portfolio` | 自选清单（含分组与备注） |
| `get_lots` | `read:portfolio` | 批次持仓（成本/数量/止盈止损），盯盘建议的输入 |
| `get_portfolio_overview` | `read:portfolio` | 一批拉齐自选+持仓，省一轮调用 |

## 与上游的关系

不改上游任何代码。上游 `mcp-server` 的 stdio 版继续可用；本目录是并列的
一套 HTTP 入口，工具定义有意重复（上游的 stdio 桥用模块级 `TOKEN` 常量，
无法改成请求级，强行改就成了上游核心补丁）。两份工具定义的漂移风险写在
`local-ext/mcp-http/README.md` 的维护节里。
