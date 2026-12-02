#!/usr/bin/env python3
"""生成 P0-4 的监控规则模板（导入信号后到「监控」页照着填）。

为什么不直接下发规则文件：TSP 的监控规则存 `user_data/monitor_rules/*.json`，
但**没有对外导入通道**（导入中心只认策略/信号/因子），只能走 UI。所以这里
把填好的参数打印出来，照抄比在界面里盲填快，也避免参数抄错。

用法：

    backend/.venv/bin/python local-ext/etf-watch/print_rule_templates.py
"""

from __future__ import annotations

import json

# 与 export_etf_rules.py 的信号 id 对应；阈值全部来自 stock-agent DEFAULT_CONFIG
RULES: list[dict] = [
    {
        "_用途": "日线金叉（零轴上方）建仓提醒 —— 对应 stock-agent 的 L3 确认仓 20%",
        "name": "ETF日线金叉-零轴上",
        "type": "signal",
        "asset_type": "etf",
        "scope": "symbols",
        "symbols": ["159516.SZ"],
        "_提示": "scope=symbols 必填；ETF 不支持 watchlist_group 作用域（仅个股）",
        "direction": "entry",
        "logic": "and",
        "conditions": [
            {"field": "signal_etfm_l3_golden_above_zero", "op": "truth"},
        ],
        "severity": "critical",
        "cooldown_seconds": 86400,
        "enabled": True,
    },
    {
        "_用途": "日线金叉但 DIF 在水下 —— 原引擎降级为 0 仓位观察，这里留痕不喊买",
        "name": "ETF日线金叉-水下观察",
        "type": "signal",
        "asset_type": "etf",
        "scope": "symbols",
        "symbols": ["159516.SZ"],
        "direction": "entry",
        "logic": "and",
        "conditions": [
            {"field": "signal_etfm_l3_golden_below_zero", "op": "truth"},
        ],
        "severity": "info",
        "cooldown_seconds": 86400,
        "enabled": True,
    },
    {
        "_用途": "日线死叉撤层 —— 对应原引擎撤 L3",
        "name": "ETF日线死叉-撤层",
        "type": "signal",
        "asset_type": "etf",
        "scope": "symbols",
        "symbols": ["159516.SZ"],
        "direction": "exit",
        "logic": "and",
        "conditions": [
            {"field": "signal_etfm_dead_cross", "op": "truth"},
        ],
        "severity": "warn",
        "cooldown_seconds": 86400,
        "enabled": True,
    },
    {
        "_用途": "硬止损：日线收盘跌破 MA20（比 7% 更早离场）",
        "name": "ETF破MA20-硬止损",
        "type": "signal",
        "asset_type": "etf",
        "scope": "symbols",
        "symbols": ["159516.SZ"],
        "direction": "exit",
        "logic": "and",
        "conditions": [
            {"field": "signal_etfm_ma20_break", "op": "truth"},
        ],
        "severity": "critical",
        "cooldown_seconds": 86400,
        "enabled": True,
    },
    {
        "_用途": "风险总闸：跌破 MA60 期间不建新仓",
        "name": "ETF破MA60-禁建仓",
        "type": "signal",
        "asset_type": "etf",
        "scope": "symbols",
        "symbols": ["159516.SZ"],
        "direction": "both",
        "logic": "and",
        "conditions": [
            {"field": "signal_etfm_below_ma60", "op": "truth"},
        ],
        "severity": "warn",
        "cooldown_seconds": 86400,
        "enabled": True,
    },
]


def main() -> None:
    _validate_rules()
    print("# 监控规则模板（信号导入后到「监控」页按此填写）")
    print("# 注意两点：")
    print("#   1) ETF 只能用 scope=symbols 显式列标的（watchlist_group 仅支持个股）；")
    print("#   2) symbols 里换成你自己的 ETF 代码，默认示例是 159516.SZ。\n")
    for i, rule in enumerate(RULES, 1):
        print(f"## 规则 {i}: {rule['name']}")
        print(f"   {rule['_用途']}")
        print(json.dumps({k: v for k, v in rule.items() if not k.startswith("_")},
                         ensure_ascii=False, indent=2))
        print()


def _validate_rules() -> None:
    """用 TSP 自己的 monitor_rules.validate 逐条验收（不自己写检查，防漂移）。

    校验时把 scope 临时换成能通过的那套：validate 只检查形状与枚举，
    真实标的 / 分组由 API 层保存时校验，所以这里用哨兵值就能覆盖模板本身的错误。
    """
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
    from app.strategy import monitor_rules

    failed = 0
    for rule in RULES:
        candidate = {k: v for k, v in rule.items() if not k.startswith("_")}
        # id 由 UI 建规则时生成，这里给个合法占位仅为了跑通校验
        candidate["id"] = rule.get("_id", "rule_sentinel")
        normalized = monitor_rules.normalize(candidate)
        try:
            monitor_rules.validate(normalized)
            print(f"  ✓ {rule['name']} 通过 TSP 校验", file=sys.stderr)
        except ValueError as exc:
            print(f"  ✗ {rule['name']}: {exc}", file=sys.stderr)
            failed += 1
    if failed:
        raise SystemExit(f"{failed} 条规则模板校验失败")


if __name__ == "__main__":
    main()
