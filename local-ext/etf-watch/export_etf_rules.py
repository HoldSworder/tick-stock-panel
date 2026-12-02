#!/usr/bin/env python3
"""把 stock-agent 的 ETF 盯盘规则导出为 TSP 可导入的信号 + 监控规则。

## 源规则（只读参考，不调用它的代码）

`stock-agent/backend/src/etfwatch/{engine,macd,config}.ts`。原始设计是
**三周期 MACD 分层**：30m 金叉建 L1(40%)、60m 金叉建 L2(40%)、日线金叉建 L3(20%)，
配大周期/零轴过滤、硬止损（跌破建仓价 7% 或日线收盘破 MA20）、移动止盈（回撤 12%）、
30m 死叉且跌破近 3 根低点才撤层。

## TSP 能承载哪部分（先看限制，再看规则）

| 原规则 | TSP 能不能做 | 说明 |
| --- | --- | --- |
| 日线 MACD 金叉 / 死叉 | ✅ | `macd_dif` / `macd_dea` 是白名单字段 |
| 日线收盘破 MA20（硬止损） | ✅ | `close < ma20` |
| 日线收盘破 MA60（风险总闸） | ✅ | `close < ma60` |
| 零轴过滤 DIF>0 | ✅ | `macd_dif > 0` |
| 30m/60m MACD 分层 | ❌ | TSP 盘中特征只有 11 个（price/vwap/量比等），没有分钟级 MACD |
| 移动止盈（峰值回撤 12%） | ❌ | 需要持仓峰值状态，监控规则无状态 |
| 份额趋势 / 量比确认 | ❌ | 依赖 akshare 的 ETF 份额接口，TSP 无此数据面 |

所以本包**只包含日线可完全表达的部分**，即「日线金叉建仓 + 日线破位撤层 + MA20/MA60 风控」
三条主链。30m/60m 分层与移动止盈仍然留在 stock-agent；TSP 侧不做半成品。

## 产出

```
local-ext/etf-watch/
├── export_etf_rules.py        # 本脚本
├── etf-watch-rules.zip        # 生成物：TSP 导入中心可直接导入
└── README.md
```

ZIP 结构是上游 `tick-resource-bundle`：`manifest.json` + `user_data/custom_signals/*.json`。
导入后到「监控」页新建规则把它们启用（信号本身只是列，不自动告警）。

用法：

    backend/.venv/bin/python local-ext/etf-watch/export_etf_rules.py
"""

from __future__ import annotations

import json
import sys
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
CST = timezone(timedelta(hours=8))


# ── 信号定义 ────────────────────────────────────────────
# 字段口径与 backend/app/strategy/signal_seeds.py 的 macd_golden / macd_dead 一致：
# 当日满足 + 前一日反向 = 上升沿，避免「一直金叉」每天重复报。


def _edge(left: str, op_now: str, op_prev: str, right: str) -> list[dict]:
    """构造上升沿/下降沿条件：今日满足 op_now，昨日满足 op_prev（同一个 right）。"""
    return [
        {"left": left, "op": op_now, "right": right, "leftDays": 0, "rightDays": 0},
        {"left": left, "op": op_prev, "right": right, "leftDays": 1, "rightDays": 1},
    ]


SIGNALS: list[dict] = [
    {
        # L3：日线 MACD 金叉 + 零轴之上（对应 stock-agent 的 L3 确认仓 20%）
        "id": "etfm_l3_golden_above_zero",
        "name": "ETF日线金叉(零轴上)",
        "kind": "entry",
        "timeframe": "daily",
        "enabled": True,
        "column": "signal_etfm_l3_golden_above_zero",
        "conditions": _edge("macd_dif", ">", "<=", "field:macd_dea")
        + [{"left": "macd_dif", "op": ">", "right": "0", "leftDays": 0, "rightDays": 0}],
    },
    {
        # L3 降级观察：金叉但在水下（原引擎降级为 0 仓位「观察」）
        "id": "etfm_l3_golden_below_zero",
        "name": "ETF日线金叉(水下观察)",
        "kind": "entry",
        "timeframe": "daily",
        "enabled": True,
        "column": "signal_etfm_l3_golden_below_zero",
        "conditions": _edge("macd_dif", ">", "<=", "field:macd_dea")
        + [{"left": "macd_dif", "op": "<=", "right": "0", "leftDays": 0, "rightDays": 0}],
    },
    {
        # 撤层：日线死叉（对应 stock-agent 撤 L3）
        "id": "etfm_dead_cross",
        "name": "ETF日线死叉",
        "kind": "exit",
        "timeframe": "daily",
        "enabled": True,
        "column": "signal_etfm_dead_cross",
        "conditions": _edge("macd_dif", "<", ">=", "field:macd_dea"),
    },
    {
        # 硬止损之一：日线收盘跌破 MA20（下穿沿，不是「在 MA20 下方」状态）。
        # 必须做成沿：「close < ma20」作为状态在下跌趋势里天天成立，104/242 天都命中，
        # 做监控规则会在冷却期一过就重报，等于噪声。下穿沿只报一次破位那一天。
        "id": "etfm_ma20_break",
        "name": "ETF收盘破MA20",
        "kind": "exit",
        "timeframe": "daily",
        "enabled": True,
        "column": "signal_etfm_ma20_break",
        "conditions": [
            {"left": "close", "op": "<", "right": "field:ma20", "leftDays": 0, "rightDays": 0},
            {"left": "close", "op": ">=", "right": "field:ma20", "leftDays": 1, "rightDays": 1},
        ],
    },
    {
        # 风险总闸：日线收盘跌破 MA60，同样用下穿沿
        "id": "etfm_below_ma60",
        "name": "ETF跌破MA60(禁建仓)",
        "kind": "exit",
        "timeframe": "daily",
        "enabled": True,
        "column": "signal_etfm_below_ma60",
        "conditions": [
            {"left": "close", "op": "<", "right": "field:ma60", "leftDays": 0, "rightDays": 0},
            {"left": "close", "op": ">=", "right": "field:ma60", "leftDays": 1, "rightDays": 1},
        ],
    },
]


def build_bundle() -> bytes:
    """把信号定义打成上游 tick-resource-bundle ZIP。"""
    manifest = {
        "format": "tick-resource-bundle",
        "version": 1,
        "created_at": datetime.now(CST).isoformat(timespec="seconds"),
        "app_version": "local-ext",
        "roots": [f"signal:{sig['id']}" for sig in SIGNALS],
        "inputs": {},
    }
    target = HERE / "etf-watch-rules.zip"
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        for sig in SIGNALS:
            path = f"user_data/custom_signals/{sig['id']}.json"
            archive.writestr(path, json.dumps(sig, ensure_ascii=False, indent=2))
    return target.read_bytes()


def validate_with_tsp(zip_path: Path) -> int:
    """用 TSP 自己的校验器验收，不自己写一套规则检查（会与上游漂移）。"""
    sys.path.insert(0, str(ROOT / "backend"))
    from app.strategy import custom_signals

    failed = 0
    for sig in SIGNALS:
        try:
            custom_signals.validate(sig)
            print(f"  ✓ {sig['id']} 通过 TSP 校验")
        except ValueError as exc:
            print(f"  ✗ {sig['id']} 校验失败: {exc}", file=sys.stderr)
            failed += 1

    import io

    from app.services import resource_bundle

    data = zip_path.read_bytes()
    try:
        # 只做预检，不写盘（install_bundle 会落文件，验收阶段不落）
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            manifest = json.loads(archive.read("manifest.json"))
        assert manifest["format"] == resource_bundle.RESOURCE_FORMAT, manifest["format"]
        print(f"  ✓ 包清单合法，{len(manifest['roots'])} 个根节点")
    except Exception as exc:  # noqa: BLE001
        print(f"  ✗ 包清单不合法: {exc}", file=sys.stderr)
        failed += 1
    return failed


def main() -> int:
    zip_path = HERE / "etf-watch-rules.zip"
    build_bundle()
    print(f"已生成 {zip_path.relative_to(ROOT)}（{zip_path.stat().st_size} 字节，{len(SIGNALS)} 个信号）")
    print("验收：")
    failed = validate_with_tsp(zip_path)
    print(f"\n=== {'通过' if not failed else '失败'} ===")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
