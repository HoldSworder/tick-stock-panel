#!/usr/bin/env python3
"""用 NAS 上真实抓到的腾讯数据，在本机的 TSP 复权管道上核对 P0-1 验收值。

为什么分两步：

- 腾讯的 `web.ifzq.gtimg.cn` / `fqkline` 端点会对部分出口 IP 做 WAF 拦截
  （本机 Mac 近期返回 HTTP 501，群晖 DS920+ 正常）。插件最终就跑在群晖上，
  所以取数在群晖执行，复权管道在本机验证。

用法：

    # 1. 群晖上取数据（脚本见 local-ext/scripts/nas_dump_events.py）
    # 2. 拷回本机后：
    backend/.venv/bin/python local-ext/scripts/verify_159516_offline.py /tmp/events.json

文件格式：`{code: {"raw": {date: [date,open,close,high,low,volume]}, "events": [...]}}`。
"""

from __future__ import annotations

import json
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

import polars as pl  # noqa: E402

from app.indicators.pipeline import _apply_adj_factor  # noqa: E402

# 硬测标准（选型报告第四节）
EXPECT = {
    "sz159516": {"2026-07-09": 0.973, "2026-07-10": 0.905},
}
TOLERANCE = 0.0015  # 腾讯 qfq 只有 3 位小数，0.15% 已含舍入


def _symbol(code: str) -> str:
    return f"{code[2:]}.{code[:2].upper()}"


def check(code: str, payload: dict) -> bool:
    print(f"\n=== {code} ({_symbol(code)}) ===")
    raw = payload["raw"]
    events = payload["events"]
    print(f"  原始日K {len(raw)} 行；推导事件 {len(events)} 个")
    for event in events:
        print(
            f"    {event['trade_date']} {event['kind']:8s} "
            f"ex_factor={event['ex_factor']:.6f} step={event['step']}"
        )
    if not events:
        print("  ✗ 没有推导出任何事件")
        return False

    rows = [
        {
            "symbol": _symbol(code),
            "date": text,
            "open": float(row[1]),
            "close": float(row[2]),  # 腾讯列序 [date, open, close, high, low, volume]
            "high": float(row[3]),
            "low": float(row[4]),
            "volume": float(row[5]),
        }
        for text, row in raw.items()
    ]
    frame = pl.DataFrame(rows).with_columns(pl.col("date").str.to_date())
    factors = pl.DataFrame(
        [
            {
                "symbol": _symbol(code),
                "trade_date": event["trade_date"],
                "ex_factor": event["ex_factor"],
            }
            for event in events
        ]
    ).with_columns(pl.col("trade_date").str.to_date())

    adjusted = _apply_adj_factor(frame, factors).sort("date")
    closes = {r["date"].isoformat(): r["close"] for r in adjusted.iter_rows(named=True)}

    ok = True
    for day, expected in EXPECT.get(code, {}).items():
        actual = closes.get(day)
        if actual is None:
            print(f"  ✗ {day} 无数据")
            ok = False
            continue
        delta = abs(actual - expected)
        mark = "✓" if delta <= TOLERANCE else "✗"
        print(f"  {mark} {day} 前复权收盘 = {actual:.4f}（期望 {expected}，差 {delta:.5f}）")
        ok = ok and mark == "✓"

    # 假缺口：单日涨跌幅超过阈值即为未解释的跳空
    with_ret = adjusted.with_columns(
        (pl.col("close") / pl.col("close").shift(1) - 1).alias("ret")
    ).filter(pl.col("ret").is_not_null())
    jumps = with_ret.filter(pl.col("ret").abs() > 0.30)
    if jumps.is_empty():
        print("  ✓ 全序列无 >30% 的假缺口")
    else:
        print(f"  ✗ 发现 {jumps.height} 个 >30% 跳空")
        for row in jumps.head(5).iter_rows(named=True):
            print(f"      {row['date']} {row['ret']:+.2%}")
        ok = False

    for event in events:
        center = date.fromisoformat(event["trade_date"])
        window = adjusted.filter(
            pl.col("date").is_between(center - timedelta(days=5), center + timedelta(days=5))
        )
        if window.height < 2:
            continue
        worst = (
            window.select((pl.col("close") / pl.col("close").shift(1) - 1).alias("r"))
            .drop_nulls()["r"]
            .abs()
            .max()
        )
        mark = "✓" if worst < 0.15 else "✗"
        print(f"  {mark} 除权日 {event['trade_date']} 前后 5 日最大单日涨跌幅 {worst:.2%}")
        ok = ok and mark == "✓"
    return ok


def main() -> int:
    if len(sys.argv) < 2:
        print("用法: verify_159516_offline.py <events.json>", file=sys.stderr)
        return 2
    payloads = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    results = {code: check(code, data) for code, data in payloads.items()}
    print("\n=== 结论 ===")
    for code, passed in results.items():
        print(f"  {_symbol(code)}: {'通过' if passed else '失败'}")
    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
