#!/usr/bin/env python3
"""从 stock-agent 导入自选 / ETF 池 / 持仓到 TSP。

## 数据源（严格只读）

stock-agent 的 SQLite 用 `file:<path>?immutable=1` 打开，不加写锁、不产生 WAL，
不会影响原库：

- `watchlist`（487 条，`tags` 为逗号分隔的多标签，含「我的自选」「ETF」「打板」等）
- `etf_pool`（53 条 ETF 池）
- `positions`（13 条，其中 5 只是在交易所上市的 ETF，8 只是场外基金）

## 写入 TSP 的方式

直接调用 TSP 自己的**服务层函数**（不复制它的存储格式）：

- 自选 → `app.services.watchlist.add_batch` + `create_group`
- 持仓 → `app.strategy.lots.save_one`

这样 TSP 的 schema 迁移、数据版本号、按组校验都由上游维护，脚本只做映射。

## 标签 → 分组

stock-agent 的 tags 是自由文本（`观察股,我的自选`），TSP 的分组是显式实体。
脚本把 tags 拆开，**只导入白名单里的语义分组**（`--groups`，默认为
`我的自选, ETF, 打板, 中长线, 趋势跟踪`），其余标签作为自选备注保留，
避免把几十个临时状态标签（如「等日线突破」）建成分组。

## 场外基金

TSP 的 lots 走行情/监控链路，场外基金没有交易所行情，硬塞进去只会产生
永远不触发的规则。脚本把它们**列出来但不导入**，写进 `--report` 输出。

## 可重复执行

幂等：自选用 `add_batch`（已存在则保留既有分组）、分组按名字复用、
lots 用稳定的 `id`（`imp_<code>`）做 upsert。重复跑不会产生重复数据。

用法：

    backend/.venv/bin/python local-ext/migration/import_stock_agent.py \\
        --sqlite "/path/to/stock-agent.sqlite" \\
        --data-dir /path/to/tsp/data \\
        --report local-ext/migration/import-report.json
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

DEFAULT_GROUPS = ("我的自选", "ETF", "打板", "中长线", "趋势跟踪")
# 交易所上市号段白名单：只有这些前缀的 6 位代码才有交易所行情。
# 其余（如 32xxxx 诺安混合、01xxxx 联接基金、40xxxx 债基）均为场外基金。
EXCHANGE_PREFIXES = (
    # 上交所股票
    "600", "601", "603", "605", "688", "689",
    # 深交所股票
    "000", "001", "002", "003", "300", "301",
    # 北交所
    "43", "83", "87", "88", "920",
    # ETF / LOF / 封闭式基金
    "15", "16", "18", "50", "51", "52", "56", "58",
    # 可转债 / 国债
    "11", "12", "13",
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="从 stock-agent 导入数据到 TSP")
    parser.add_argument("--sqlite", required=True, help="stock-agent 的 sqlite 路径（只读打开）")
    parser.add_argument("--data-dir", required=True, help="TSP 的 DATA_DIR")
    parser.add_argument(
        "--groups",
        default=",".join(DEFAULT_GROUPS),
        help="要建成分组的标签白名单，逗号分隔",
    )
    parser.add_argument("--report", default=None, help="导入结果报告（JSON）输出路径")
    parser.add_argument(
        "--default-stop-pct",
        type=float,
        default=7.0,
        help=(
            "stock-agent 的持仓没有止盈/止损配置，而 TSP 要求每笔批次至少有一个监控点。"
            "用 stock-agent etfwatch 自己的硬止损 7% 作为默认值（DEFAULT_CONFIG.hardStopPct）"
        ),
    )
    parser.add_argument("--dry-run", action="store_true", help="只读并打印结果，不写任何数据")
    return parser.parse_args()


def read_stock_agent(db_path: Path) -> dict:
    """只读打开 stock-agent 库并取出三张表。"""
    uri = f"file:{db_path}?immutable=1"
    conn = sqlite3.connect(uri, uri=True)
    try:
        conn.row_factory = sqlite3.Row
        watchlist = [dict(r) for r in conn.execute("select code, name, tags, note from watchlist")]
        etf_pool = [dict(r) for r in conn.execute("select code, name, tags, note from etf_pool")]
        positions = [
            dict(r)
            for r in conn.execute(
                "select code, name, qty, avg_cost, price, market_value, profit, snapshot_at "
                "from positions"
            )
        ]
    finally:
        conn.close()
    return {"watchlist": watchlist, "etf_pool": etf_pool, "positions": positions}


def split_tags(raw: str | None) -> list[str]:
    """`观察股,我的自选` → ['观察股', '我的自选']；大小写与空白归一。"""
    if not raw:
        return []
    out: list[str] = []
    for part in str(raw).split(","):
        name = part.strip()
        if name and name not in out:
            out.append(name)
    return out


def to_symbol(code: str, exchange_hint: str | None = None) -> str:
    """6 位代码 → 带交易所后缀的 TSP symbol。

    ETF/LOF 号段：15/16 深圳、51/52/56/58 上海；股票按 6/9 上海、其余深圳。
    """
    code = str(code).strip()
    if not code:
        return ""
    if "." in code:
        return code.upper()
    if exchange_hint:
        return f"{code}.{exchange_hint.upper()}"
    if code.startswith(("51", "52", "56", "58", "60", "68", "90")):
        return f"{code}.SH"
    if code.startswith(("15", "16", "00", "30", "20")):
        return f"{code}.SZ"
    if code.startswith(("4", "8")):
        return f"{code}.BJ"
    return f"{code}.SZ"


def is_off_exchange_fund(code: str) -> bool:
    """场外基金判定：不在交易所上市号段白名单内。

    白名单而非黑名单：场外基金号段散（32xxxx 混合型、01xxxx 联接、40xxxx 债基），
    用黑名单会漏；交易所号段是有限且稳定的，用白名单更安全。
    """
    code = str(code).strip()
    if not code or not code.isdigit():
        return False
    return not code.startswith(EXCHANGE_PREFIXES)


def build_watchlist_rows(
    data: dict, groups: list[str]
) -> tuple[list[str], dict[str, list[str]], dict[str, str]]:
    """返回 (全部 symbol 顺序, symbol → 分组名列表, symbol → 备注)。

    合并 watchlist 与 etf_pool（后者只补前者没有的标的，实测仅 1 只）。
    """
    order: list[str] = []
    group_of: dict[str, list[str]] = {}
    note_of: dict[str, str] = {}

    def _consume(rows: list[dict]) -> None:
        for row in rows:
            symbol = to_symbol(row["code"])
            if not symbol:
                continue
            if symbol not in group_of:
                order.append(symbol)
                group_of[symbol] = []
            tags = split_tags(row.get("tags"))
            for group in groups:
                # 标签大小写不敏感匹配（stock-agent 里既有 'ETF' 也有 'etf'）
                if any(tag.casefold() == group.casefold() for tag in tags):
                    if group not in group_of[symbol]:
                        group_of[symbol].append(group)
            note = (row.get("note") or "").strip()
            if note:
                note_of[symbol] = note
            elif symbol not in note_of:
                # 没有备注时把非分组标签留作备注，信息不丢
                extras = [t for t in tags if t not in groups]
                if extras:
                    note_of[symbol] = ",".join(extras)

    _consume(data["watchlist"])
    _consume(data["etf_pool"])
    return order, group_of, note_of


def classify_positions(data: dict) -> tuple[list[dict], list[dict]]:
    """拆成 (可导入的交易所持仓, 不支持的场外基金)。"""
    importable: list[dict] = []
    unsupported: list[dict] = []
    for row in data["positions"]:
        code = str(row["code"]).strip()
        entry = {
            "code": code,
            "name": row.get("name"),
            "qty": row.get("qty"),
            "avg_cost": row.get("avg_cost"),
            "snapshot_at": row.get("snapshot_at"),
        }
        if is_off_exchange_fund(code):
            unsupported.append(
                {**entry, "reason": "场外基金：TSP 无交易所行情，无法登记批次与监控规则"}
            )
            continue
        importable.append({**entry, "symbol": to_symbol(code)})
    return importable, unsupported


def main() -> int:
    args = parse_args()
    sqlite_path = Path(args.sqlite).expanduser()
    data_dir = Path(args.data_dir).expanduser()
    if not sqlite_path.exists():
        print(f"✗ sqlite 不存在: {sqlite_path}", file=sys.stderr)
        return 2
    if not data_dir.exists():
        print(f"✗ TSP 数据目录不存在: {data_dir}", file=sys.stderr)
        return 2

    groups = [g.strip() for g in args.groups.split(",") if g.strip()]
    data = read_stock_agent(sqlite_path)
    order, group_of, note_of = build_watchlist_rows(data, groups)
    lots_ok, lots_skipped = classify_positions(data)

    print(
        f"读到：自选 {len(data['watchlist'])}、ETF 池 {len(data['etf_pool'])}、"
        f"持仓 {len(data['positions'])}"
    )
    print(f"合并后自选 {len(order)} 只；可导入持仓 {len(lots_ok)} 条；场外基金 {len(lots_skipped)} 条")
    for row in lots_skipped:
        print(f"  · 跳过 {row['code']} {row['name']}（{row['reason']}）")

    if args.dry_run:
        print("（dry-run：未写入任何数据）")
        _write_report(
            args.report,
            {
                "dry_run": True,
                "watchlist_symbols": len(order),
                "groups": groups,
                "lots_importable": lots_ok,
                "lots_skipped": lots_skipped,
            },
        )
        return 0

    # 必须先设 DATA_DIR 再导入应用模块：settings 在导入时读环境变量
    import os

    os.environ["DATA_DIR"] = str(data_dir)
    os.environ.setdefault("TICKFLOW_API_KEY", "")
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))

    from app.config import settings
    from app.services import watchlist as watch_service
    from app.strategy import lots as lots_domain

    if Path(settings.data_dir) != data_dir:
        print(f"✗ DATA_DIR 未生效: {settings.data_dir}", file=sys.stderr)
        return 2

    # ---- 1. 分组：按名字复用或新建 ----
    existing = {g["name"]: g["id"] for g in watch_service.list_groups()}
    group_ids: dict[str, str] = {}
    created_groups = 0
    for name in groups:
        if name in existing:
            group_ids[name] = existing[name]
            continue
        try:
            _, group = watch_service.create_group(name)
        except ValueError as exc:
            print(f"  ✗ 建分组 {name} 失败: {exc}", file=sys.stderr)
            continue
        group_ids[name] = group["id"]
        created_groups += 1
    print(f"分组就绪 {len(group_ids)} 个（新建 {created_groups} 个）")

    # ---- 2. 自选：按分组批量写入 ----
    added = 0
    for name, group_id in group_ids.items():
        members = [s for s in order if name in group_of.get(s, [])]
        if not members:
            continue
        _, count = watch_service.add_batch(members, group_id=group_id)
        added += count
    # 不属于任何白名单分组的标的也要进自选（否则丢数据）
    rest = [s for s in order if not group_of.get(s)]
    if rest:
        _, count = watch_service.add_batch(rest)
        added += count
    print(f"自选写入完成，新增 {added} 只")

    # ---- 3. 持仓：写成 lots（id 稳定，重复跑走 upsert）----
    written = 0
    for row in lots_ok:
        lot = {
            # 必须 lot_ 开头：仓储层只认 user_data/lots/lot_*.json，其他前缀写进去也读不回来
            "id": f"lot_imp_{row['code']}",
            "symbol": row["symbol"],
            "qty": float(row.get("qty") or 0),
            "cost_price": float(row.get("avg_cost") or 0),
            "buy_date": None,  # stock-agent 只有快照时间，不当成买入日
            "target_pct": 0.0,
            # TSP 要求每笔批次至少一个监控点，否则 validate_lot 直接拒绝。
            # stock-agent 的持仓表不存止盈止损，但它的 etfwatch 策略本身有硬止损
            # 默认值（DEFAULT_CONFIG.hardStopPct = 7），用同一个口径落地最不意外。
            "stop_pct": float(args.default_stop_pct),
            "remind_date": None,
            "lead_days": 1,
        }
        try:
            lots_domain.validate_lot(lot)
        except ValueError as exc:
            print(f"  ✗ 批次 {row['code']} 校验失败: {exc}", file=sys.stderr)
            continue
        lots_domain.save_one(data_dir, lots_domain.normalize_lot(lot))
        written += 1
    print(f"持仓写入完成，{written} 条")

    # ---- 4. 回读核对 ----
    saved_symbols = {row["symbol"] for row in watch_service.list_symbols()}
    missing = [s for s in order if s not in saved_symbols]
    saved_lots = {lot["symbol"] for lot in lots_domain.load_all(data_dir)}
    missing_lots = [r["symbol"] for r in lots_ok if r["symbol"] not in saved_lots]

    print("\n=== 回读核对 ===")
    print(f"  自选：期望 {len(order)}，实际命中 {len(order) - len(missing)}")
    print(f"  持仓：期望 {len(lots_ok)}，实际命中 {len(lots_ok) - len(missing_lots)}")
    if missing:
        print(f"  ✗ 缺失自选: {missing[:10]}", file=sys.stderr)
    if missing_lots:
        print(f"  ✗ 缺失持仓: {missing_lots}", file=sys.stderr)

    _write_report(
        args.report,
        {
            "watchlist_expected": len(order),
            "watchlist_present": len(order) - len(missing),
            "watchlist_missing": missing,
            "groups": group_ids,
            "lots_expected": len(lots_ok),
            "lots_present": len(lots_ok) - len(missing_lots),
            "lots_missing": missing_lots,
            "lots_imported": lots_ok,
            "lots_skipped": lots_skipped,
        },
    )
    ok = not missing and not missing_lots
    print(f"\n=== {'通过' if ok else '失败'} ===")
    return 0 if ok else 1


def _write_report(path: str | None, payload: dict) -> None:
    if not path:
        return
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"报告已写入 {target}")


if __name__ == "__main__":
    raise SystemExit(main())
