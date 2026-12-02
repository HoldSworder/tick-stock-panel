#!/usr/bin/env python3
"""P0-1 端到端验收：把插件装成 TSP 的外部数据源，跑真实盘后管道，读 TSP 自己的接口。

验证链路（全部走 TSP 自己的代码，不绕过任何一层）：

1. 把 `local-ext/plugins/tencent_cn` 打成 ZIP，用 `app.data_providers.custom.packages`
   安装到 `DATA_DIR/plugins/tencent_cn`；
2. 把 `adj_factor` 数据源切成 `tencent_cn`（写 `preferences.json`）；
3. 跑 `kline_sync.sync_adj_factor` + `index_sync.sync_etf_adj_factor`，让因子落到
   `DATA_DIR/adj_factor_etf/all.parquet`；
4. 拉 ETF 日K（`index_sync.sync_and_persist_etf_daily`）；
5. 读 `kline_etf_enriched` 落盘分区，断言 159516 的 2026-07-09 = 0.973、07-10 = 0.905。

用法（本地或群晖都能跑，用 `--data-dir` 指定干净目录）：

    backend/.venv/bin/python local-ext/scripts/e2e_pipeline.py --data-dir /tmp/tsp-e2e

退出码 0 = 通过。脚本会打印每一步的实际行数与最终断言值。
"""

from __future__ import annotations

import argparse
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PLUGIN_DIR = ROOT / "local-ext" / "plugins" / "tencent_cn"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="P0-1 端到端验收")
    parser.add_argument("--data-dir", default=None, help="TSP 数据目录（默认新建临时目录）")
    parser.add_argument("--keep", action="store_true", help="保留数据目录供人工检查")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    data_dir = Path(args.data_dir) if args.data_dir else Path(tempfile.mkdtemp(prefix="tsp-e2e-"))
    data_dir.mkdir(parents=True, exist_ok=True)
    print(f"数据目录: {data_dir}")

    # 必须先设 DATA_DIR 再导入应用模块：settings 在导入时读环境变量
    import os

    os.environ["DATA_DIR"] = str(data_dir)
    os.environ.setdefault("TICKFLOW_API_KEY", "")
    os.environ.setdefault("AI_API_KEY", "")
    sys.path.insert(0, str(ROOT / "backend"))

    import polars as pl

    from app.config import settings

    assert Path(settings.data_dir) == data_dir, f"DATA_DIR 未生效: {settings.data_dir}"

    from app.data_providers import custom as custom_sources
    from app.data_providers.custom import packages

    print("[1/5] 安装插件…")
    zip_path = _build_zip()
    preview, _files = packages.inspect_archive(zip_path.read_bytes())
    if preview["errors"]:
        print(f"  ✗ 预检失败: {preview['errors']}")
        return 1
    packages.install(zip_path.read_bytes(), preview["digest"], revision=preview["revision"])
    custom_sources.load_all()
    installed = [p for p in custom_sources.list_plugins() if p.get("name") == "tencent_cn"]
    if not installed or not installed[0].get("available", True):
        print(f"  ✗ 插件未就绪: {installed}")
        return 1
    print(f"  ✓ 已安装 {installed[0].get('version')}，能力 {installed[0].get('datasets')}")

    print("[2/5] 切换 adj_factor 数据源…")
    from app.services import preferences

    preferences.save({"adj_factor_provider": "tencent_cn"})
    assert preferences.get_adj_factor_provider() == "tencent_cn"
    print("  ✓ adj_factor_provider = tencent_cn")

    print("[3/5] 同步 ETF 除权因子（走插件）…")
    from app.repository import DataStore, KlineRepository
    from app.services import index_sync
    from app.tickflow import policy

    repo = KlineRepository(DataStore())
    capset = policy.detect_capabilities(force=False)
    etf_count = index_sync.sync_etf_instruments(repo)
    print(f"  ETF 维表 {etf_count} 只")
    if not etf_count:
        print("  ✗ ETF 维表为空（TickFlow 免费档的 exchanges.get_instruments 不可用？）")
        return 1
    etf_symbols = sorted(set(repo.get_etf_instruments()["symbol"].to_list()))
    adj_end = datetime.now()
    adj_start = adj_end.replace(year=adj_end.year - 1)
    _, affected = index_sync.sync_etf_adj_factor(
        etf_symbols, repo, capset, start_time=adj_start, end_time=adj_end,
    )
    factor_path = data_dir / "adj_factor_etf" / "all.parquet"
    if not factor_path.exists():
        print("  ✗ 除权因子文件未生成")
        return 1
    factors = pl.read_parquet(factor_path)
    print(f"  ✓ 因子 {factors.height} 行，受影响 {len(affected)} 只")
    sample = factors.filter(pl.col("symbol") == "159516.SZ").sort("trade_date")
    print(f"  159516 事件: {[(str(r['trade_date']), round(r['ex_factor'], 6)) for r in sample.iter_rows(named=True)]}")

    print("[4/5] 同步 ETF 日K并计算 enriched…")
    rows = index_sync.sync_and_persist_etf_daily(
        repo, capset, start_date=adj_start, end_date=adj_end,
        symbols_override=["159516.SZ"],
    )
    print(f"  ✓ 写入日K {rows} 行")

    print("[5/5] 读取 enriched 落盘分区并断言…")
    enriched_dir = data_dir / "kline_etf_enriched"
    if not enriched_dir.exists():
        print("  ✗ enriched 目录不存在")
        return 1
    frame = (
        pl.scan_parquet(enriched_dir / "**" / "*.parquet", hive_partitioning=True)
        .filter(pl.col("symbol") == "159516.SZ")
        .collect()
        .sort("date")
    )
    if frame.is_empty():
        print("  ✗ enriched 中没有 159516.SZ")
        return 1
    closes = {r["date"].isoformat(): r["close"] for r in frame.iter_rows(named=True)}
    expected = {"2026-07-09": 0.973, "2026-07-10": 0.905}
    ok = True
    for day, want in expected.items():
        got = closes.get(day)
        if got is None:
            print(f"  ✗ {day} 缺失")
            ok = False
            continue
        mark = "✓" if abs(got - want) <= 0.0015 else "✗"
        print(f"  {mark} {day} enriched 前复权收盘 = {got:.4f}（期望 {want}）")
        ok = ok and mark == "✓"

    jumps = frame.with_columns(
        (pl.col("close") / pl.col("close").shift(1) - 1).alias("ret")
    ).filter(pl.col("ret").is_not_null() & (pl.col("ret").abs() > 0.30))
    if jumps.is_empty():
        print("  ✓ 无 >30% 假缺口")
    else:
        print(f"  ✗ {jumps.height} 个假缺口")
        ok = False

    if not args.keep and not args.data_dir:
        shutil.rmtree(data_dir, ignore_errors=True)
    print(f"\n=== {'通过' if ok else '失败'} ===")
    return 0 if ok else 1


def _build_zip() -> Path:
    """把插件目录打成上游要求的 ZIP（根直接是 plugin.yaml）。"""
    import zipfile

    target = Path(tempfile.mkdtemp(prefix="tsp-plugin-")) / "tencent_cn.zip"
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(PLUGIN_DIR.rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                archive.write(path, path.relative_to(PLUGIN_DIR).as_posix())
    return target


def _make_repo():
    """构造仓库实例。DATA_DIR 已在 main() 开头设好，这里跟随 settings。"""
    from app.repository import DataStore, KlineRepository

    return KlineRepository(DataStore())


if __name__ == "__main__":
    raise SystemExit(main())
