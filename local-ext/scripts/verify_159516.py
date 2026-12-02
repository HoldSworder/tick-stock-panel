#!/usr/bin/env python3
"""P0-1 验收：用腾讯推导的因子，在 TSP 自己的复权管道上核对 159516 / 510300。

用法（在仓库根目录）：

    backend/.venv/bin/python local-ext/scripts/verify_159516.py

它走三步：

1. 用插件的 `client` + `derive` 从腾讯拉真实日K并推导事件（就是插件在线上跑的代码）；
2. 把事件交给 TSP 自己的 `_apply_adj_factor`；
3. 断言 159516 的 2026-07-09 = 0.973、2026-07-10 = 0.905，并检查全序列无假缺口。

脚本不依赖线上数据目录，也不写任何文件。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "local-ext" / "plugins"))

import polars as pl  # noqa: E402

from app.indicators.pipeline import _apply_adj_factor  # noqa: E402
from tencent_cn import client as tx_client  # noqa: E402
from tencent_cn import derive  # noqa: E402

# 硬测标准（选型报告第四节）
TARGET = {
    "159516.SZ": {"2026-07-09": 0.973, "2026-07-10": 0.905},
}
# 分红回归样例：510300 在 2026-01-19 与 2025-06-18 各分红一次
DIVIDEND_SAMPLE = "510300.SH"
START, END = "2024-06-01", "2026-12-02"


def _to_symbol(code: str) -> str:
    """`sz159516` → `159516.SZ`。"""
    return f"{code[2:]}.{code[:2].upper()}"


def load_frame(code: str) -> tuple[pl.DataFrame, list[derive.Event]]:
    """拉真实日K并推导事件，返回 (原始价 DataFrame, 事件)。"""
    raw = tx_client.fetch_kline(code, start=START, end=END, adjust="")
    qfq = tx_client.fetch_kline(code, start=START, end=END, adjust="qfq")
    if not raw or not qfq:
        raise SystemExit(f"{code} 日K为空，检查腾讯接口可达性")

    rows = []
    for text, row in raw.items():
        rows.append(
            {
                "symbol": _to_symbol(code),
                "date": text,
                "open": float(row[1]),
                # 腾讯列顺序 [date, open, close, high, low, volume]
                "close": float(row[2]),
                "high": float(row[3]),
                "low": float(row[4]),
                "volume": float(row[5]),
            }
        )
    frame = pl.DataFrame(rows).with_columns(pl.col("date").str.to_date())
    events, warnings = derive.derive_events(raw, qfq)
    for message in warnings:
        print(f"  [告警] {message}")
    return frame, events


def check(code: str) -> bool:
    print(f"\n=== {code} ===")
    frame, events = load_frame(code)
    print(f"  原始日K {frame.height} 行；推导事件 {len(events)} 个")
    for event in events:
        print(f"    {event.trade_date} {event.kind:8s} ex_factor={event.ex_factor:.6f} "
              f"step={event.step}")

    if not events:
        print("  ✗ 没有推导出任何事件")
        return False

    factors = pl.DataFrame(
        [
            {
                "symbol": _to_symbol(code),
                "trade_date": event.trade_date,
                "ex_factor": event.ex_factor,
            }
            for event in events
        ]
    )
    adjusted = _apply_adj_factor(frame, factors).sort("date")
    closes = {row["date"].isoformat(): row["close"] for row in adjusted.iter_rows(named=True)}

    ok = True
    for day, expected in TARGET.get(_to_symbol(code), {}).items():
        actual = closes.get(day)
        if actual is None:
            print(f"  ✗ {day} 无数据")
            ok = False
            continue
        delta = abs(actual - expected)
        mark = "✓" if delta <= 0.0015 else "✗"
        print(f"  {mark} {day} 前复权收盘 = {actual:.4f}（期望 {expected}，差 {delta:.5f}）")
        ok = ok and mark == "✓"

    # 假缺口检查：前复权日收益绝对值不得出现「单日跌超 30%」这种未解释的跳空
    pct = (
        adjusted.with_columns(
            (pl.col("close") / pl.col("close").shift(1) - 1).alias("ret")
        )
        .filter(pl.col("ret").is_not_null())
    )
    jumps = pct.filter(pl.col("ret").abs() > 0.30)
    if jumps.is_empty():
        print("  ✓ 全序列无 >30% 的假缺口")
    else:
        print(f"  ✗ 发现 {jumps.height} 个 >30% 跳空：")
        for row in jumps.head(5).iter_rows(named=True):
            print(f"      {row['date']} {row['ret']:+.2%}")
        ok = False

    # 除权日连续性：除权次日的复权涨跌幅应与原始涨跌幅同量级（不应出现 -50%）
    from datetime import date as _date
    from datetime import timedelta

    for event in events:
        day = event.trade_date.isoformat()
        center = _date.fromisoformat(day)
        window = adjusted.filter(
            pl.col("date").is_between(center - timedelta(days=5), center + timedelta(days=5))
        )
        if window.height < 2:
            continue
        rets = window.select(
            (pl.col("close") / pl.col("close").shift(1) - 1).alias("r")
        ).drop_nulls()
        worst = rets["r"].abs().max()
        mark = "✓" if worst < 0.15 else "✗"
        print(f"  {mark} 除权日 {day} 附近 5 日最大单日涨跌幅 {worst:.2%}")
        ok = ok and mark == "✓"
    return ok


def main() -> int:
    results = {code: check(code) for code in ("sz159516", "sh510300")}
    print("\n=== 结论 ===")
    for code, passed in results.items():
        print(f"  {code}: {'通过' if passed else '失败'}")
    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
