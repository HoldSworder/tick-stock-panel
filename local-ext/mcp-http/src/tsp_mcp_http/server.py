"""TSP 面板的 HTTP MCP 桥。

设计见同目录 README。一句话：**桥不存 Token**，每个工具调用从入参的
`Authorization` 头里取出调用方自己的 Token，原样转给面板网关；权限裁决
完全在面板侧（`api_gateway` + `api_tokens`）。

这也是为什工具列表**不按 scope 裁剪**（上游 stdio 版会裁）：HTTP 传输下
一个进程服务多个身份，工具清单是进程级的、而 Token 是请求级的。裁剪会导致
一个 bot 看到的工具集受其他 bot 影响。因此这里全部暴露只读工具，没权限的
调用会得到一条可读的 403，AI 能看懂并停止——比「悄悄看不到工具」更诚实。
"""

from __future__ import annotations

import argparse
import os
from urllib.parse import quote

import httpx
import uvicorn
from mcp.server.mcpserver import Context, MCPServer

BASE = os.environ.get("TSP_BASE", "http://127.0.0.1:3018").rstrip("/")
_TIMEOUT = 60.0

mcp = MCPServer(
    "tick-stock-panel",
    instructions=(
        "A股行情、策略回测与监控面板（只读）。标的代码格式 600519.SH / 000001.SZ / 510300.SH；"
        "指数如 000001.SH(上证)。所有工具均为只读；需要下单/修改自选请让用户在面板 UI 操作。"
    ),
)


# ── Token 透传 ──────────────────────────────────────────


def _bearer(ctx: Context) -> str:
    """从当前 MCP 请求的 HTTP 头里取 Bearer Token；取不到返回空串。"""
    headers = ctx.headers or {}
    raw = ""
    for key, value in headers.items():
        if str(key).lower() == "authorization":
            raw = str(value)
            break
    if not raw.lower().startswith("bearer "):
        return ""
    return raw[len("Bearer "):].strip()


def _call(ctx: Context, method: str, path: str, **kw) -> str:
    """转发一次面板调用；失败返回可读错误（LLM 能据此纠正参数）。"""
    token = _bearer(ctx)
    if not token:
        return (
            "错误: 请求未带 Authorization: Bearer tsp_xxx 头。"
            "请在本 MCP 客户端的 headers 里配置面板「设置 → 开放接口」创建的 Token。"
        )
    try:
        with httpx.Client(
            base_url=BASE,
            headers={"Authorization": f"Bearer {token}"},
            timeout=_TIMEOUT,
        ) as client:
            response = client.request(method, path, **kw)
            response.raise_for_status()
            return response.text
    except httpx.HTTPStatusError as exc:
        try:
            detail = exc.response.json().get("detail", exc.response.text[:300])
        except Exception:  # noqa: BLE001
            detail = exc.response.text[:300]
        return f"HTTP {exc.response.status_code}: {detail}"
    except httpx.HTTPError as exc:
        return f"连接面板失败 ({BASE}): {exc}"


# ── 行情（read:market）────────────────────────────────


@mcp.tool()
def search_instrument(query: str, limit: int = 8, ctx: Context = None) -> str:
    """按代码/名称/拼音首字母搜索标的，返回 symbol + 名称（后续工具的 symbol 从这里来）。"""
    return _call(ctx, "GET", "/api/kline/instruments/search", params={"q": query, "limit": limit})


@mcp.tool()
def get_kline(symbol: str, days: int = 30, ctx: Context = None) -> str:
    """标的日 K（前复权）：date/open/high/low/close/volume/amount，最新在后。"""
    return _call(ctx, "GET", "/api/kline/daily", params={"symbol": symbol, "days": days})


@mcp.tool()
def get_index_kline(symbol: str = "000001.SH", days: int = 60, ctx: Context = None) -> str:
    """指数日 K，如 000001.SH 上证指数 / 399006.SZ 创业板指。"""
    return _call(ctx, "GET", "/api/index/daily", params={"symbol": symbol, "days": days})


@mcp.tool()
def get_market_overview(ctx: Context = None) -> str:
    """市场总览：快照日期、涨跌家数、成交额、涨停/连板统计、情绪指标、行情源状态。"""
    return _call(ctx, "GET", "/api/overview/market")


# ── 自选与持仓（read:ext，经 agent_bridge 投影表）──────


@mcp.tool()
def get_watchlist(limit: int = 2000, ctx: Context = None) -> str:
    """用户自选清单（含分组与备注）。数据来自 local.agent_bridge 扩展同步的
    ext_agent_watchlist 表，只需 read:ext 权限，不需要任何新增 scope。"""
    return _call(ctx, "GET", "/api/ext-data/ext_agent_watchlist/rows", params={"limit": limit})


@mcp.tool()
def get_lots(ctx: Context = None) -> str:
    """用户已登记的批次持仓：symbol/数量/成本价/止盈%/止损%。
    数据来自 ext_agent_lots 表（local.agent_bridge 扩展同步），只需 read:ext。"""
    return _call(ctx, "GET", "/api/ext-data/ext_agent_lots/rows")


@mcp.tool()
def get_recent_signals(days: int = 30, ctx: Context = None) -> str:
    """近期盯盘信号命中（ETF 盯盘规则在自选/持仓标的上的触发）。
    数据来自 ext_agent_signals 表，只需 read:ext。"""
    return _call(ctx, "GET", "/api/ext-data/ext_agent_signals/rows")


@mcp.tool()
def get_portfolio_overview(ctx: Context = None) -> str:
    """一次拉齐自选 + 持仓 + 近期信号（省三轮调用）。返回 JSON。"""
    watchlist = _call(ctx, "GET", "/api/ext-data/ext_agent_watchlist/rows", params={"limit": 2000})
    lots = _call(ctx, "GET", "/api/ext-data/ext_agent_lots/rows")
    signals = _call(ctx, "GET", "/api/ext-data/ext_agent_signals/rows")
    return f'{{"watchlist": {watchlist}, "lots": {lots}, "signals": {signals}}}'


# ── 分析（read:analysis）──────────────────────────────


@mcp.tool()
def get_regime_state(ctx: Context = None) -> str:
    """最新市场环境（情绪周期阶段 / 环境分），大盘择时判断的一手口径。"""
    return _call(ctx, "GET", "/api/regime/latest")


@mcp.tool()
def list_strategies(ctx: Context = None) -> str:
    """本机策略库的 ID、名称、标签和描述。"""
    return _call(ctx, "GET", "/api/strategies")


@mcp.tool()
def get_strategy_detail(strategy_id: str, ctx: Context = None) -> str:
    """单个策略的完整定义（信号条件 / 参数 / 评分）。"""
    return _call(ctx, "GET", f"/api/strategies/{quote(strategy_id, safe='')}")


@mcp.tool()
def get_recent_alerts(limit: int = 20, ctx: Context = None) -> str:
    """最近触发的监控告警（信号 / 规则 / 异动，时间倒序）。"""
    return _call(ctx, "GET", "/api/alerts", params={"limit": limit})


# ── 扩展数据（read:ext）───────────────────────────────


@mcp.tool()
def list_ext_tables(ctx: Context = None) -> str:
    """扩展表清单（用户接入的自有数据表）：id / 名称 / 模式 / 字段。"""
    return _call(ctx, "GET", "/api/ext-data")


@mcp.tool()
def query_ext_table(table: str, filter: str | None = None, limit: int = 20, ctx: Context = None) -> str:
    """查询扩展表行数据。filter 接收一个条件，形如 "字段:值1|值2"。"""
    params: dict = {"limit": limit}
    if filter:
        params["filter"] = filter
    return _call(ctx, "GET", f"/api/ext-data/{quote(table, safe='')}/rows", params=params)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="TSP HTTP MCP 桥")
    parser.add_argument("--host", default="0.0.0.0", help="监听地址（默认 0.0.0.0）")
    parser.add_argument("--port", type=int, default=9123, help="监听端口（默认 9123）")
    parser.add_argument("--base", default=None, help="面板地址（默认读 TSP_BASE 或 127.0.0.1:3018）")
    return parser.parse_args()


def main() -> None:
    global BASE
    args = parse_args()
    if args.base:
        BASE = args.base.rstrip("/")
    # stateless_http=True: 不维护会话状态，每个请求独立鉴权，适合多 bot 共用
    app = mcp.streamable_http_app(stateless_http=True)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
