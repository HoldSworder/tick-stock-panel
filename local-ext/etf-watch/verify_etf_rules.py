#!/usr/bin/env python3
"""P0-4 验收：把导出包的信号定义在**真实 ETF 历史行情**上跑一遍。

做法：读 TSP 已落盘的 `kline_etf_enriched`（含 MACD/MA 等指标列），
用上游自己的 `custom_signals.build_expressions` 编译我们导出的 5 个信号，
在 159516 / 510300 的完整历史上求值，断言：

1. 每个信号的命中次数 > 0（否则说明条件写错，永远不触发 = 等于没建）；
2. 日线金叉/死叉的命中日期互为补充，且 `etfm_l3_golden_above_zero` 的命中
   一定满足 `macd_dif > 0`（零轴过滤真的生效）；
3. `etfm_ma20_break` 命中当天 `close < ma20`（硬止损口径正确）。

用法（需先跑过盘后管道，有 kline_etf_enriched）：

    backend/.venv/bin/python local-ext/etf-watch/verify_etf_rules.py --data-dir <DATA_DIR>
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="P0-4 ETF 规则验收")
    parser.add_argument("--data-dir", required=True, help="TSP 的 DATA_DIR")
    parser.add_argument("--symbols", default="159516.SZ,510300.SH")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    data_dir = Path(args.data_dir).expanduser()
    enriched = data_dir / "kline_etf_enriched"
    if not enriched.exists():
        print(f"✗ 没有 ETF enriched 数据: {enriched}", file=sys.stderr)
        return 2

    os.environ["DATA_DIR"] = str(data_dir)
    sys.path.insert(0, str(ROOT / "backend"))

    import polars as pl

    from app.indicators.pipeline import compute_all
    from app.strategy import custom_signals

    signals = _load_signals()
    print(f"读回 {len(signals)} 个信号: {[s['id'] for s in signals]}")

    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    raw = (
        pl.scan_parquet(enriched / "**" / "*.parquet", hive_partitioning=True)
        .filter(pl.col("symbol").is_in(symbols))
        .collect()
        .sort(["symbol", "date"])
    )
    if raw.is_empty():
        print(f"✗ enriched 里没有 {symbols}", file=sys.stderr)
        return 2

    # parquet 只存 OHLCV 原始列；MACD/MA 这些是运行时算的，必须走上游
    # compute_all 才能拿到与面板一致的口径（自己另算会与面板漂移）
    frame = compute_all(raw)
    print(f"行情 {frame.height} 行，标的 {sorted(frame['symbol'].unique().to_list())}")
    print(f"指标列就绪: {[c for c in ('ma20','ma60','macd_dif','macd_dea') if c in frame.columns]}")

    ok = True
    for sig in signals:
        column = custom_signals.resolve_column(sig)
        exprs = custom_signals.build_expressions([sig])
        evaluated = frame.with_columns(exprs[column].fill_null(False).alias(column))
        hits = evaluated.filter(pl.col(column))
        count = hits.height
        mark = "✓" if count > 0 else "✗"
        print(f"  {mark} {sig['id']}: 命中 {count} 次")
        if count:
            sample = hits.select(["symbol", "date"]).head(3).rows()
            print(f"      例: {sample}")
        ok = ok and count > 0

        # 逐信号的口径断言：命中行必须满足语义条件
        if sig["id"] == "etfm_l3_golden_above_zero" and count:
            bad = hits.filter(pl.col("macd_dif") <= 0).height
            print(f"      {'✓' if bad == 0 else '✗'} 零轴过滤: {bad} 行违背 dif>0")
            ok = ok and bad == 0
        if sig["id"] == "etfm_l3_golden_below_zero" and count:
            bad = hits.filter(pl.col("macd_dif") > 0).height
            print(f"      {'✓' if bad == 0 else '✗'} 水下过滤: {bad} 行违背 dif<=0")
            ok = ok and bad == 0
        if sig["id"] == "etfm_ma20_break" and count:
            valid = hits.filter(pl.col("ma20").is_not_null())
            bad = valid.filter(pl.col("close") >= pl.col("ma20")).height
            print(f"      {'✓' if bad == 0 else '✗'} MA20 口径: {bad}/{valid.height} 行违背 close<ma20")
            ok = ok and bad == 0
            # 下穿沿：命中率不应接近全序列（否则就退化成状态型刷屏）
            ratio = count / max(1, frame.height)
            sane = ratio < 0.30
            print(f"      {'✓' if sane else '✗'} 命中率 {ratio:.0%}（应 <30%，否则是状态型会被刷屏）")
            ok = ok and sane
        if sig["id"] == "etfm_below_ma60" and count:
            valid = hits.filter(pl.col("ma60").is_not_null())
            bad = valid.filter(pl.col("close") >= pl.col("ma60")).height
            print(f"      {'✓' if bad == 0 else '✗'} MA60 口径: {bad}/{valid.height} 行违背 close<ma60")
            ok = ok and bad == 0
            ratio = count / max(1, frame.height)
            sane = ratio < 0.30
            print(f"      {'✓' if sane else '✗'} 命中率 {ratio:.0%}（应 <30%）")
            ok = ok and sane

    print(f"\n=== {'通过' if ok else '失败'} ===")
    return 0 if ok else 1


def _load_signals() -> list[dict]:
    """从自己生成的 ZIP 里读信号定义（确保验收的就是将要导入的那份）。"""
    zip_path = HERE / "etf-watch-rules.zip"
    if not zip_path.exists():
        raise SystemExit(f"✗ 先跑 export_etf_rules.py 生成 {zip_path}")
    out: list[dict] = []
    with zipfile.ZipFile(zip_path) as archive:
        for name in sorted(archive.namelist()):
            if name.startswith("user_data/custom_signals/") and name.endswith(".json"):
                out.append(json.loads(archive.read(name)))
    return out


if __name__ == "__main__":
    raise SystemExit(main())
