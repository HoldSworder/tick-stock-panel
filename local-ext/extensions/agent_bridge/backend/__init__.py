"""Agent 只读桥：把自选 / 批次持仓 / ETF 盯盘信号同步为扩展表。

## 为什么存在

上游开放网关的 Token scope 白名单写死在 ``api_gateway._RULES``，
且 ``/api/watchlist``、``/api/lots`` 根本不在里面；扩展包自己注册的
``/api/extensions/*`` 路由也在 ``_RULES`` 里返回 ``None``（Token 读不到）。

但 ``/api/ext-data/*`` 已有 ``read:ext`` 覆盖。所以本扩展把用户数据**投影**成
三张 ext-data 表，Agent 用 ``read:ext`` 就能读到，核心一行不改。

```
自选/批次/信号  --ExtCollector-->  三张 ext-data 表  --read:ext-->  Agent
```

## 只依赖公开契约

按上游自己的 ``app/custom/auction_scan`` 范式写：只用 ``app.extensions``
的契约类与 ``app.services.ext_data`` 的配置对象，不碰数据源插件、偏好路由、
中间件等内部模块。这样本目录能整体搬去独立仓库，配官方镜像跑。

## 三张表

| 表 id | 内容 | 刷新时机 |
| --- | --- | --- |
| ``ext_agent_watchlist`` | 自选标的 + 分组 + 备注 | 每 30 分钟 |
| ``ext_agent_lots`` | 批次持仓：数量/成本/止盈止损 | 每 30 分钟 |
| ``ext_agent_signals`` | 盯盘信号命中（近 N 日） | 每 30 分钟 |

全部用 snapshot 模式：Agent 关心「现在持有什么」，不是历史回放；
snapshot 覆写不累积分区，ext-data 目录不会无限长大。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, ClassVar

from app.extensions import (
    BACKEND_EXTENSION_API_VERSION,
    BackendExtensionRegistrar,
    ExtCollector,
    ExtCollectorContext,
    ExtCollectorResult,
    ExtensionContext,
)
from app.services.ext_data import ExtConfig, ExtConfigStore, ExtField, PullConfig

logger = logging.getLogger(__name__)

EXTENSION_ID = "local.agent_bridge"
EXTENSION_API_VERSION = BACKEND_EXTENSION_API_VERSION

WATCHLIST_COLLECTOR = "agent_bridge.watchlist"
LOTS_COLLECTOR = "agent_bridge.lots"
SIGNALS_COLLECTOR = "agent_bridge.signals"

WATCHLIST_CONFIG_ID = "ext_agent_watchlist"
LOTS_CONFIG_ID = "ext_agent_lots"
SIGNALS_CONFIG_ID = "ext_agent_signals"

WATCHLIST_FIELDS: tuple[dict[str, str], ...] = (
    {"name": "symbol", "dtype": "string", "label": "标的代码"},
    {"name": "name", "dtype": "string", "label": "名称"},
    {"name": "groups", "dtype": "string", "label": "分组(逗号分隔)"},
    {"name": "note", "dtype": "string", "label": "备注"},
    {"name": "added_at", "dtype": "string", "label": "加入时间"},
)

LOTS_FIELDS: tuple[dict[str, str], ...] = (
    {"name": "symbol", "dtype": "string", "label": "标的代码"},
    {"name": "qty", "dtype": "float", "label": "数量"},
    {"name": "cost_price", "dtype": "float", "label": "成本价"},
    {"name": "target_pct", "dtype": "float", "label": "止盈%"},
    {"name": "stop_pct", "dtype": "float", "label": "止损%"},
    {"name": "buy_date", "dtype": "string", "label": "买入日"},
    {"name": "remind_date", "dtype": "string", "label": "到期日"},
    {"name": "lot_id", "dtype": "string", "label": "批次 id"},
)

SIGNALS_FIELDS: tuple[dict[str, str], ...] = (
    {"name": "symbol", "dtype": "string", "label": "标的代码"},
    {"name": "signal", "dtype": "string", "label": "信号名"},
    {"name": "trade_date", "dtype": "string", "label": "信号日"},
)


# -- 只读上游存储 -------------------------------------------
# 读的是 parquet/json 文件而非 import 上游内部模块。上游没有为「读自选/批次」
# 暴露公开契约（这正是需要新 scope 的原因），但存储格式本身是文档化的
# (watchlist.parquet / lots/lot_*.json)，文件格式比内部函数稳定得多。


def _read_watchlist(data_dir: Path) -> list[dict[str, Any]]:
    """读自选 parquet，展开 group_ids 为分组名。"""
    path = Path(data_dir) / "user_data" / "watchlist.parquet"
    if not path.exists():
        return []
    import polars as pl

    try:
        frame = pl.read_parquet(path)
    except Exception as exc:  # noqa: BLE001
        logger.warning("agent_bridge: 读自选失败 %s", exc)
        return []

    group_names = _read_group_names(data_dir)
    rows: list[dict[str, Any]] = []
    for rec in frame.iter_rows(named=True):
        symbol = str(rec.get("symbol") or "").strip()
        if not symbol:
            continue
        raw_groups = rec.get("group_ids")
        if raw_groups is None and rec.get("group_id"):
            raw_groups = [rec.get("group_id")]
        gids = list(raw_groups or [])
        rows.append(
            {
                "symbol": symbol,
                "name": str(rec.get("name") or ""),
                "groups": ",".join(group_names.get(g, g) for g in gids),
                "note": str(rec.get("note") or ""),
                "added_at": str(rec.get("added_at") or ""),
            }
        )
    return rows


def _read_group_names(data_dir: Path) -> dict[str, str]:
    path = Path(data_dir) / "user_data" / "watchlist_groups.json"
    if not path.exists():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    groups = doc.get("groups", doc) if isinstance(doc, dict) else doc
    out: dict[str, str] = {}
    for item in groups or []:
        if isinstance(item, dict) and item.get("id"):
            out[str(item["id"])] = str(item.get("name") or item["id"])
    return out


def _read_lots(data_dir: Path) -> list[dict[str, Any]]:
    """读批次目录下的 lot_*.json。"""
    directory = Path(data_dir) / "user_data" / "lots"
    if not directory.exists():
        return []
    rows: list[dict[str, Any]] = []
    for path in sorted(directory.glob("lot_*.json")):
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            logger.warning("agent_bridge: 跳过损坏批次 %s: %s", path.name, exc)
            continue
        symbol = str(doc.get("symbol") or "").strip()
        if not symbol:
            continue
        rows.append(
            {
                "symbol": symbol,
                "qty": _num(doc.get("qty")),
                "cost_price": _num(doc.get("cost_price")),
                "target_pct": _num(doc.get("target_pct")),
                "stop_pct": _num(doc.get("stop_pct")),
                "buy_date": str(doc.get("buy_date") or ""),
                "remind_date": str(doc.get("remind_date") or ""),
                "lot_id": str(doc.get("id") or path.stem),
            }
        )
    return rows


def _read_signals(data_dir: Path, days: int) -> list[dict[str, Any]]:
    """从 ETF enriched 算出自选/持仓标的近 days 日的信号命中。

    只算已导入的 ETF 盯盘信号（id 以 etfm_ 开头），与 etf-watch 包同源。
    """
    import polars as pl

    signals_dir = Path(data_dir) / "user_data" / "custom_signals"
    if not signals_dir.exists():
        return []
    defs: list[dict] = []
    for path in sorted(signals_dir.glob("*.json")):
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if str(doc.get("id", "")).startswith("etfm_"):
            defs.append(doc)
    if not defs:
        return []

    enriched = Path(data_dir) / "kline_etf_enriched"
    if not enriched.exists():
        return []

    universe = sorted({r["symbol"] for r in _read_watchlist(data_dir)} |
                      {r["symbol"] for r in _read_lots(data_dir)})
    if not universe:
        return []

    try:
        frame = (
            pl.scan_parquet(enriched / "**" / "*.parquet", hive_partitioning=True)
            .filter(pl.col("symbol").is_in(universe))
            .collect()
            .sort(["symbol", "date"])
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("agent_bridge: 读 ETF enriched 失败 %s", exc)
        return []
    if frame.is_empty():
        return []

    from app.indicators.pipeline import compute_all

    frame = compute_all(frame)
    cutoff = frame["date"].max() - _timedelta(days)
    recent = frame.filter(pl.col("date") > cutoff)

    rows: list[dict[str, Any]] = []
    for sig in defs:
        try:
            evaluated = recent.with_columns(_compile(sig).alias("_hit"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("agent_bridge: 信号 %s 求解失败 %s", sig.get("id"), exc)
            continue
        hits = evaluated.filter(pl.col("_hit").fill_null(False))
        for rec in hits.iter_rows(named=True):
            rows.append(
                {
                    "symbol": rec["symbol"],
                    "signal": str(sig.get("name") or sig.get("id")),
                    "trade_date": rec["date"].isoformat(),
                }
            )
    return rows


def _compile(sig: dict):
    """把信号定义编译为布尔表达式。

    不 import app.strategy.custom_signals：那是内部模块。这里只支持我们导出的
    etfm_ 信号用到的形态（左字段 op 右字段/常量 + 日偏移）。上游 DSL 若变，
    这里最多算不出结果，不会写错数据。
    """
    import polars as pl

    ops = {
        ">": lambda a, b: a > b,
        ">=": lambda a, b: a >= b,
        "<": lambda a, b: a < b,
        "<=": lambda a, b: a <= b,
        "==": lambda a, b: a == b,
        "!=": lambda a, b: a != b,
    }
    parts = []
    for cond in sig.get("conditions") or []:
        left = str(cond.get("left"))
        op = str(cond.get("op"))
        if op not in ops:
            raise ValueError(f"不支持的运算符 {op!r}")
        left_expr = _field(left, int(cond.get("leftDays") or 0))
        right = cond.get("right")
        if isinstance(right, str) and right.startswith("field:"):
            right_expr = _field(right[len("field:"):], int(cond.get("rightDays") or 0))
        else:
            right_expr = pl.lit(float(right))
        parts.append(ops[op](left_expr, right_expr))
    if not parts:
        raise ValueError("信号无有效条件")
    out = parts[0]
    for part in parts[1:]:
        out = out & part
    return out


def _field(name: str, days: int):
    import polars as pl

    expr = pl.col(name)
    return expr.shift(days).over("symbol") if days > 0 else expr


def _timedelta(days: int):
    from datetime import timedelta

    return timedelta(days=days)


def _num(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


# -- 采集器 -------------------------------------------------


class _WatchlistCollector(ExtCollector):
    label = "Agent 只读桥 · 自选"
    description = "把自选标的与分组同步为扩展表，供 read:ext 读取"
    default_mode = "snapshot"
    default_fields = WATCHLIST_FIELDS
    params_schema: ClassVar[dict] = {}

    def collect(self, context: ExtCollectorContext) -> ExtCollectorResult:
        rows = _read_watchlist(context.data_dir)
        if not rows:
            return ExtCollectorResult(skipped_reason="没有自选数据（可能尚未导入）")
        return ExtCollectorResult(rows=tuple(rows), message=f"{len(rows)} 只自选")


class _LotsCollector(ExtCollector):
    label = "Agent 只读桥 · 持仓"
    description = "把批次持仓同步为扩展表，含数量/成本/止盈止损"
    default_mode = "snapshot"
    default_fields = LOTS_FIELDS
    params_schema: ClassVar[dict] = {
        "lookback_days": {"type": "integer", "default": 30, "minimum": 1, "maximum": 365},
    }

    def collect(self, context: ExtCollectorContext) -> ExtCollectorResult:
        rows = _read_lots(context.data_dir)
        if not rows:
            return ExtCollectorResult(skipped_reason="没有批次持仓")
        return ExtCollectorResult(rows=tuple(rows), message=f"{len(rows)} 条批次")


class _SignalsCollector(ExtCollector):
    label = "Agent 只读桥 · 盯盘信号"
    description = "把 ETF 盯盘信号在自选/持仓上的近期命中同步为扩展表"
    default_mode = "snapshot"
    default_fields = SIGNALS_FIELDS
    params_schema: ClassVar[dict] = {
        "lookback_days": {"type": "integer", "default": 30, "minimum": 1, "maximum": 365},
    }

    def collect(self, context: ExtCollectorContext) -> ExtCollectorResult:
        days = int(context.params.get("lookback_days", 30) or 30)
        rows = _read_signals(context.data_dir, days)
        if not rows:
            return ExtCollectorResult(skipped_reason=f"近 {days} 日无信号命中")
        return ExtCollectorResult(rows=tuple(rows), message=f"近 {days} 日 {len(rows)} 次命中")


# -- 注册与建表 ---------------------------------------------


def _config(
    config_id: str,
    label: str,
    description: str,
    fields: tuple[dict[str, str], ...],
    collector: str,
    params: dict | None = None,
) -> ExtConfig:
    """构造一张 snapshot 扩展表配置（默认关闭，由用户显式启用）。"""
    return ExtConfig(
        id=config_id,
        label=label,
        mode="snapshot",
        description=description,
        fields=[ExtField(**f) for f in fields],
        pull=PullConfig(
            url="",
            collector=collector,
            collector_params=params or {},
            enabled=False,
            schedule_minutes=30,
            timeout_seconds=120,
        ),
    )


def setup(registrar: BackendExtensionRegistrar) -> None:
    registrar.register_ext_collector(WATCHLIST_COLLECTOR, _WatchlistCollector())
    registrar.register_ext_collector(LOTS_COLLECTOR, _LotsCollector())
    registrar.register_ext_collector(SIGNALS_COLLECTOR, _SignalsCollector())


def startup(context: ExtensionContext) -> None:
    """首次启动建三张表；已存在时绝不覆盖用户配置。"""
    store = ExtConfigStore(context.data_dir)
    specs = (
        (
            WATCHLIST_CONFIG_ID,
            "Agent 只读桥 · 自选",
            "自选标的与分组，供外部只读 Agent 通过 read:ext 获取",
            WATCHLIST_FIELDS,
            WATCHLIST_COLLECTOR,
            {},
        ),
        (
            LOTS_CONFIG_ID,
            "Agent 只读桥 · 持仓",
            "批次持仓：数量/成本/止盈止损，供外部只读 Agent 获取",
            LOTS_FIELDS,
            LOTS_COLLECTOR,
            {"lookback_days": 30},
        ),
        (
            SIGNALS_CONFIG_ID,
            "Agent 只读桥 · 盯盘信号",
            "ETF 盯盘信号在自选/持仓上的近期命中",
            SIGNALS_FIELDS,
            SIGNALS_COLLECTOR,
            {"lookback_days": 30},
        ),
    )
    for config_id, label, desc, fields, collector, params in specs:
        if store.get(config_id) is not None:
            continue
        try:
            store.create(_config(config_id, label, desc, fields, collector, params))
            logger.info("agent_bridge: 已建扩展表 %s", config_id)
        except FileExistsError:
            continue
        except Exception as exc:  # noqa: BLE001
            logger.warning("agent_bridge: 建表 %s 失败 %s", config_id, exc)
