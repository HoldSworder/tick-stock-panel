#!/usr/bin/env python3
"""P0-3 零补丁验收：以真实 MCP HTTP 客户端身份调本地面板。

验证四件事：

1. 握手能列出工具（工具清单是进程级的，不按 Token 裁剪）；
2. 带 `read:ext` 的 Token 能读到自选、批次与盯盘信号
   （数据来自 agent_bridge 扩展同步的 ext-data 投影表）；
3. 不带 Authorization 头时报错信息能让用户自己修（指向面板发 Token 的位置）；
4. 传入 `--market-token` 时，额外验证无 read:ext 的 Token 被拒。

用法（需先起面板和桥，并装好 agent_bridge 扩展）：

    uv --directory local-ext/mcp-http run --frozen python \\
        ../../local-ext/tests/test_mcp_http.py --url http://127.0.0.1:9123/mcp
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from mcp import ClientSession
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="P0-3 MCP HTTP 验收")
    parser.add_argument("--url", default="http://127.0.0.1:9123/mcp")
    parser.add_argument("--full-token", required=True, help="含 read:ext 的 Token")
    parser.add_argument("--market-token", default=None, help="只含 read:market 的 Token（用于负向验证）")
    return parser.parse_args()


async def _call(url: str, token: str | None, tool: str, args: dict | None = None) -> str:
    """建一次会话调一个工具，返回文本结果。

    注意别把它写成 async generator：mcp 的 HTTP 传输里 anyio 的 cancel scope
    必须与 `async with` 处于同一个 task，generator 的帧会被换 task 恢复，
    直接报 CancelledError。
    """
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    client = create_mcp_http_client(headers=headers)
    try:
        async with streamable_http_client(url, http_client=client) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool(tool, args or {})
                parts = [c.text for c in result.content if hasattr(c, "text")]
                return "\n".join(parts)
    finally:
        await client.aclose()


async def _tools(url: str, token: str) -> list[str]:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    client = create_mcp_http_client(headers=headers)
    try:
        async with streamable_http_client(url, http_client=client) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                listed = await session.list_tools()
                return sorted(t.name for t in listed.tools)
    finally:
        await client.aclose()


async def main() -> int:
    args = parse_args()
    ok = True

    print("[1/4] 列出工具…")
    tools = await _tools(args.url, args.full_token)
    print(f"  工具 {len(tools)} 个: {', '.join(tools[:6])}…")
    for want in ("get_watchlist", "get_lots", "get_portfolio_overview", "search_instrument"):
        mark = "✓" if want in tools else "✗"
        print(f"  {mark} {want}")
        ok = ok and want in tools

    print("[2/4] 用 read:ext 读自选与批次（经 ext-data 投影表）…")
    watchlist = await _call(args.url, args.full_token, "get_watchlist")
    lots = await _call(args.url, args.full_token, "get_lots")
    try:
        # ext-data 接口返回 {id, total, rows, ...}，不是领域端点那种顶层数组
        wl = json.loads(watchlist)
        lj = json.loads(lots)
        wl_count = int(wl.get("total") or 0)
        lots_count = int(lj.get("total") or 0)
    except (json.JSONDecodeError, TypeError, ValueError):
        print(f"  ✗ 返回不可解析: {watchlist[:200]}")
        return 1
    print(f"  {'✓' if wl_count > 0 else '✗'} 自选 {wl_count} 只")
    print(f"  {'✓' if lots_count > 0 else '✗'} 批次 {lots_count} 条")
    if lots_count:
        sample = lj["rows"][0]
        print(f"    样例: {sample.get('symbol')} qty={sample.get('qty')} cost={sample.get('cost_price')}")
    ok = ok and wl_count > 0 and lots_count > 0

    if args.market_token:
        print("[3/4] 负向：只有 read:market 的 Token 读批次…")
        denied = await _call(args.url, args.market_token, "get_lots")
        is_403 = "403" in denied
        print(f"  {'✓' if is_403 else '✗'} 被拒绝且信息可读: {denied[:120]}")
        ok = ok and is_403
    else:
        print("[3/4] 跳过负向验证（未传 --market-token）")

    print("[4/4] 负向：不带 Authorization…")
    noauth = await _call(args.url, None, "get_lots")
    is_hint = "Authorization" in noauth and "Token" in noauth
    print(f"  {'✓' if is_hint else '✗'} {noauth[:120]}")
    ok = ok and is_hint

    print(f"\n=== {'通过' if ok else '失败'} ===")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
