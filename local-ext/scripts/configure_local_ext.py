#!/usr/bin/env python3
"""把 local-ext 需要的偏好一次性写进 TSP 的 preferences.json。

只调 `app.services.preferences` 的公开函数，不手写 JSON，不猜字段名：

| 偏好 | 值 | 为什么 |
| --- | --- | --- |
| `adj_factor_provider` | `tencent_cn` | 插件提供 adj_factor，补 TickFlow 免费档的缺口 |
| `pipeline_pull_etf` | `true` | ETF 日K与因子进盘后管道（P0-1 的落盘链路） |
| `realtime_pull_etf` | `true` | 盘中快照包含 ETF（P0-4 盯盘需要盘中价） |
| `pipeline_pull_index` | `true` | ETF 复权基准需要指数日K |

`daily_data_provider` **故意不切**：TickFlow 免费档日K已验证可用，
插件不声明 `daily`，切过去反而会因缺能力回退。

幂等：重复跑结果一致。用法：

    backend/.venv/bin/python local-ext/scripts/configure_local_ext.py --data-dir <DATA_DIR>
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="写入 local-ext 需要的 TSP 偏好")
    parser.add_argument("--data-dir", required=True, help="TSP 的 DATA_DIR")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    data_dir = Path(args.data_dir).expanduser()
    if not data_dir.exists():
        print(f"✗ 数据目录不存在: {data_dir}", file=sys.stderr)
        return 2

    # DATA_DIR 必须在导入应用模块前设好（settings 在导入时读环境变量）
    os.environ["DATA_DIR"] = str(data_dir)
    sys.path.insert(0, str(ROOT / "backend"))

    from app.config import settings
    from app.services import preferences

    if Path(settings.data_dir) != data_dir:
        print(f"✗ DATA_DIR 未生效: {settings.data_dir}", file=sys.stderr)
        return 2

    preferences.save({"adj_factor_provider": "tencent_cn"})
    preferences.set_pipeline_pull_types({"pipeline_pull_etf": True, "pipeline_pull_index": True})
    # 实时快照开关在另一个白名单里（set_pipeline_pull_types 只管盘后管道三档）
    preferences.set_realtime_quote_scope({"realtime_pull_etf": True})

    # 回读，确认写进去的就是想要的
    ok = True
    got_provider = preferences.get_adj_factor_provider()
    if got_provider != "tencent_cn":
        print(f"✗ adj_factor_provider = {got_provider}（期望 tencent_cn）", file=sys.stderr)
        ok = False
    else:
        print("✓ adj_factor_provider = tencent_cn")

    pulls = preferences.get_pipeline_pull_types()
    for key in ("pipeline_pull_etf", "pipeline_pull_index"):
        mark = "✓" if pulls.get(key) else "✗"
        print(f"{mark} {key} = {pulls.get(key)}")
        ok = ok and bool(pulls.get(key))

    rt_etf = preferences.get_realtime_pull_etf()
    print(f"{'✓' if rt_etf else '✗'} realtime_pull_etf = {rt_etf}")
    ok = ok and rt_etf

    daily = preferences.get_daily_data_provider()
    print(f"ℹ daily_data_provider = {daily}（保持 TickFlow，插件不声明 daily）")

    print(f"\n=== {'通过' if ok else '失败'} ===")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
