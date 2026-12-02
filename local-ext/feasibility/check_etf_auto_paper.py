#!/usr/bin/env python3
"""可行性验证 A：ETF 能不能自动进模拟盘？

不靠读代码推论，直接建一个临时模拟账户，把一个 ETF 监控规则事件喂给
`paper_auto.on_rule_events`，看它能不能生成订单、什么时候成交。

验证四件事：

1. `match_kind="rule"` 的自动规则能被监控事件触发；
2. ETF 的 `market` 即时单会被改写成 `next_open`（因为盘中钩子只喂股票快照）；
3. 订单数量按 reference price 取整到百股（ETF 最小单位）；
4. 同规则同标的在冷却期内不重复下单。

用法：

    backend/.venv/bin/python local-ext/feasibility/check_etf_auto_paper.py
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def main() -> int:
    data_dir = Path(tempfile.mkdtemp(prefix="tsp-feas-"))
    os.environ["DATA_DIR"] = str(data_dir)
    sys.path.insert(0, str(ROOT / "backend"))

    from app.strategy import paper, paper_auto

    ok = True
    try:
        paper.create_account(data_dir, name="可行性验证", initial_cash=100_000.0)
        print(f"临时账户已建: {data_dir}")

        # 规则：匹配监控规则事件，买 20000 元
        rule = paper_auto.create_auto_rule(
            data_dir,
            {
                "name": "ETF 日线金叉自动买入",
                "match_kind": "rule",
                "match_id": "rule_etfm_l3",
                "side": "buy",
                "size_mode": "fixed_amount",
                "size_value": 20000.0,
                "order_type": "market",
                "cooldown_days": 5,
                "max_positions": 3,
            },
        )
        print(f"✓ 自动规则已建: {rule['id']}（match_kind=rule）")

        # 一条 ETF 监控事件（带价格，这是 on_rule_events 的硬前置）
        event = {
            "rule_id": "rule_etfm_l3",
            "symbol": "159516.SZ",
            "price": 0.973,
            "event_type": "signal",
        }
        created = paper_auto.on_rule_events(data_dir, [event])
        if not created:
            print("✗ 事件没有生成订单")
            return 1
        order = created[0]
        print(f"✓ 事件→订单: {order['symbol']} {order['side']} {order.get('qty')} 股 @ {order.get('ref_price')}")

        # 断言 1: ETF 即时单被改写成 next_open
        is_next_open = order.get("order_type") == "next_open"
        print(f"  {'✓' if is_next_open else '✗'} order_type = {order.get('order_type')}（ETF 即时单应转 next_open）")
        ok = ok and is_next_open

        # 断言 2: 数量按百股取整
        qty = order.get("qty") or 0
        is_lot = qty > 0 and qty % 100 == 0
        print(f"  {'✓' if is_lot else '✗'} qty = {qty}（应为 100 的整数倍）")
        ok = ok and is_lot

        # 断言 3: 冷却期内不重复下单
        again = paper_auto.on_rule_events(data_dir, [event])
        no_dup = len(again) == 0
        print(f"  {'✓' if no_dup else '✗'} 冷却期内重复事件生成 {len(again)} 个订单（应为 0）")
        ok = ok and no_dup

        # 断言 4: 事件价格与订单参考价一致（不拍脑袋用昨收）
        same_price = abs(float(order.get("ref_price") or 0) - 0.973) < 1e-9
        print(f"  {'✓' if same_price else '✗'} ref_price = {order.get('ref_price')}（应等于事件价 0.973）")
        ok = ok and same_price

        # 结论：能否“盘中即时成交”
        print("\n=== 关键限制 ===")
        print("ETF 无法盘中即时成交：market 被强制转 next_open。")
        print("原因（源码证据 backend/app/strategy/paper.py:404）：")
        print('  "ETF 即时单 → 次日开盘 (盘中钩子只喂股票快照)"')
        print("即：ETF 自动单最早要到次日开盘才成交，想做日内 ETF 信号跟单必须改核心。")

    finally:
        shutil.rmtree(data_dir, ignore_errors=True)

    print(f"\n=== {'通过' if ok else '失败'} ===")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
