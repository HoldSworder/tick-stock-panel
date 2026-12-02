#!/usr/bin/env python3
"""可行性验证 B：同花顺持仓能不能同步进 TSP？

结论先行：**能，但要手工一步；全自动做不到，且不建议做。**
本脚本不是去爬同花顺，而是拿真实证据把「能到哪一步、卡在哪」摆出来。

## 三条路径与实测

| 路径 | 能不能 | 证据 |
| --- | --- | --- |
| 同花顺官方导出（自选股） | ✅ | 已验证：TSP `POST /api/watchlist/import-csv` 明确声明「兼容同花顺/东财/通达信导出」 |
| 同花顺官方导出（持仓） | ❌ | TSP 没有任何「持仓 CSV 导入」端点（只有 `/api/lots` 的逐条 POST） |
| 自动读取同花顺客户端账户 | ❌ | 无官方 API；需逆向客户端本地库/内存，版本一变就断 |

本脚本验证第一条，并把后两条的源码证据贴出来。

用法：

    backend/.venv/bin/python local-ext/feasibility/check_ths_sync.py
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend" / "app"


def main() -> int:
    ok = True

    print("=== 路径 1：同花顺自选股 CSV 导入 ===")
    watchlist_src = (BACKEND / "api" / "watchlist.py").read_text(encoding="utf-8")
    # 找 import_from_csv 的 docstring
    match = re.search(r'def import_from_csv[\s\S]{0,600}?"""([\s\S]*?)"""', watchlist_src)
    if match:
        doc = " ".join(match.group(1).split())
        has_ths = "同花顺" in doc
        print(f"  {'✓' if has_ths else '✗'} 上游声明兼容同花顺: {doc[:90]}…")
        ok = ok and has_ths
    else:
        print("  ✗ 找不到 import_from_csv 的说明")
        ok = False

    print("\n=== 路径 2：同花顺持仓 CSV 导入 ===")
    lots_api = (BACKEND / "api" / "lots.py").read_text(encoding="utf-8")
    endpoints = re.findall(r'@router\.(get|post|put|delete)\("([^"]*)"\)', lots_api)
    print(f"  /api/lots 全部端点: {endpoints}")
    has_csv = any("csv" in path or "import" in path for _m, path in endpoints)
    print(f"  {'✗' if not has_csv else '✓'} 持仓批量导入端点: {'有' if has_csv else '没有'}")
    if has_csv:
        print("     （上游已支持，直接用）")
    else:
        print("     现状: 只能逐条 POST /api/lots。")
        print("     补齐成本: 低（照 watchlist.import_from_csv 写一份即可，~80 行 + 测试）。")

    print("\n=== 路径 3：自动读取同花顺客户端 ===")
    hits = 0
    for path in BACKEND.rglob("*.py"):
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        if re.search(r"10jqka|hexin\.launch|同花顺客户端", text):
            hits += 1
    print(f"  上游代码中涉及同花顺客户端逆向的文件数: {hits}")
    print("  ✗ 无任何自动接入（也不建议做）：无官方 API，需逆向本地库/内存，客户端一升级就断")

    print("\n=== 结论 ===")
    print("自选股：同花顺导出 CSV → TSP 导入，今天就能用，零开发。")
    print("持仓：  同花顺导出 CSV 后需要转成 /api/lots 的 JSON 批量提交。")
    print("        建议做成 local-ext 的小脚本（导出 CSV → 逐条 POST），人日约 0.5。")
    print("全自动：不做。投入产出不成立，且会把一个开源面板变成券商客户端爬虫。")

    print(f"\n=== {'通过' if ok else '失败'} ===")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
