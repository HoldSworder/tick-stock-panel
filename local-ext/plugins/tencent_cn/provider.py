"""腾讯 A 股 / ETF 数据源 provider。

只声明两个数据集，且都不依赖第三方库（runtime: none）：

- `adj_factor`：个股与 ETF 都覆盖。腾讯不提供事件表，用 raw/qfq 双序列的阶梓跑段
  推导单事件 `ex_factor`（算法与验证见 `derive.py`）。
- `realtime`：腾讯 `qt.gtimg.cn` 快照。个股全市场走快照分块，指数与自选/详情
  按码补拉（`get_realtime_symbols` / `get_realtime_indices`）。

单位与口径严格按 `docs/plugin-development.md`：

| 字段 | 腾讯原始 | 本项目契约 |
| --- | --- | --- |
| volume（日K、快照） | 手 | 手（腾讯本身就是手，实测 `amount/volume/100 ≈ 当日均价`） |
| amount | 万元（快照 `fields[37]`） | 元 → ×10000 |
| change_pct | 百分数（`fields[32]`） | 小数制 → ÷100 |
| 日K OHLC | — | 不复权原始价（复权交给 adj_factor + enriched 管道） |

不声明 `daily`：TickFlow 免费档的日 K 已验证可用（159516 原始价 1.945 → 0.905，
只是缺复权因子），所以 P0 只补缺的那一块，避免多维护一个全市场日 K 源。
需要的部署可以打开 `--enable-daily` 开关（见 README）。
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import polars as pl

from app.data_providers.base import ProviderRequestError

from . import client as tx_client
from . import derive

logger = logging.getLogger(__name__)

_NAME = "tencent_cn"
_DATASETS = ("adj_factor", "realtime")

# 日K推导因子的默认回看窗口：一年足够覆盖 A 股年报+中期分红，且单标的只需 2 次请求
DERIVE_LOOKBACK_DAYS = 400
# 快照分块：qt.gtimg.cn 实测 800 个代码单请求仍正常，取 300 留余量
QUOTE_BATCH = 300
# 并发度：实测 16 并发 200 请求 2.3s，取 8 更保守
WORKERS = 8
# 推导因子的本地缓存有效期（同一天内重复同步不重复抓取）
DERIVE_CACHE_TTL_S = 6 * 3600


def availability() -> tuple[bool, str]:
    """loader 启动自检：只检查本地配置，不做慢网络请求。"""
    return True, "ok"


@dataclass
class _Config:
    """轻量 config shim：loader 的 provider_has_dataset 靠这个 dict 判能力。"""

    datasets: dict = field(default_factory=lambda: dict.fromkeys(_DATASETS))


@dataclass(frozen=True)
class _CachedEvents:
    """因子推导缓存条目。"""

    events: list[derive.Event]
    warnings: tuple[str, ...]
    fetched_at: float


class TencentProvider:
    """腾讯行情 provider（个股 + ETF + 指数）。"""

    name = _NAME

    def __init__(self) -> None:
        self.config = _Config()
        self._cache: dict[str, _CachedEvents] = {}
        self._cache_lock = threading.Lock()

    def close(self) -> None:
        with self._cache_lock:
            self._cache.clear()

    # ---------------------------------------------------------------- 代码格式

    @staticmethod
    def _to_tx(symbol: str) -> str:
        """`600519.SH` → `sh600519`；腾讯不接受带后缀的代码。"""
        text = str(symbol or "").strip().upper()
        if not text:
            return ""
        if "." in text:
            code, _, exchange = text.partition(".")
            prefix = exchange.lower()
            if prefix in {"sh", "sz", "bj"}:
                return f"{prefix}{code}"
            return ""
        # 裸代码：按号段推断交易所（6/9/5 开头上海，其余深圳/北京）
        if text[0] in {"6", "9"} or text.startswith("5"):
            return f"sh{text}"
        if text.startswith(("4", "8")):
            return f"bj{text}"
        return f"sz{text}"

    # ---------------------------------------------------------------- adj_factor

    def get_adj_factors(
        self,
        symbols: list[str],
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        asset_type: str = "stock",
        on_chunk_done=None,
    ) -> pl.DataFrame:
        """除权因子 → `[symbol, trade_date, ex_factor]`（单事件比值，非累积）。

        个股与 ETF 同一套逻辑（腾讯对两类标的都是 raw/qfq 双序列）。
        单标的推导失败只影响自己，不中止整批；全批无数据返回空表（由上层回退）。
        """
        schema = {
            "symbol": pl.String,
            "trade_date": pl.Date,
            "ex_factor": pl.Float64,
        }
        wanted = [s for s in symbols if s]
        if not wanted:
            return pl.DataFrame(schema=schema)

        begin = (start_time or datetime.now() - timedelta(days=DERIVE_LOOKBACK_DAYS)).date()
        end = (end_time or datetime.now()).date()
        total = len(wanted)
        rows: list[dict] = []
        failed = 0

        def _one(symbol: str) -> list[dict]:
            events = self._events_for(symbol, begin, end)
            return [
                {
                    "symbol": symbol,
                    "trade_date": event.trade_date,
                    "ex_factor": event.ex_factor,
                }
                for event in events
                if begin <= event.trade_date <= end
            ]

        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            for index, (symbol, result) in enumerate(zip(wanted, pool.map(_safe(_one), wanted))):
                if result is None:
                    failed += 1
                else:
                    rows.extend(result)
                if on_chunk_done:
                    on_chunk_done(index + 1, total)

        if failed and failed == total:
            raise ProviderRequestError("腾讯除权因子取数全部失败，请检查网络与接口可达性")
        if failed:
            logger.warning("腾讯除权因子: %d/%d 只标的推导失败，已跳过", failed, total)
        if not rows:
            return pl.DataFrame(schema=schema)
        return pl.DataFrame(rows, schema=schema).sort(["symbol", "trade_date"])

    def _events_for(self, symbol: str, begin: date, end: date) -> list[derive.Event]:
        """单标的除权事件（带进程内缓存，同一标的同日不重复抓取）。"""
        key = f"{symbol}:{begin.isoformat()}:{end.isoformat()}"
        now = time.monotonic()
        with self._cache_lock:
            cached = self._cache.get(key)
        if cached is not None and now - cached.fetched_at < DERIVE_CACHE_TTL_S:
            return cached.events

        code = self._to_tx(symbol)
        if not code:
            return []
        # 多取 40 天缓冲：腾讯按窗口返回，边界日缺一天会让首个事件失锚
        span_start = (begin - timedelta(days=40)).isoformat()
        raw = tx_client.fetch_kline(code, start=span_start, end=end.isoformat(), adjust="")
        if not raw:
            return []
        qfq = tx_client.fetch_kline(code, start=span_start, end=end.isoformat(), adjust="qfq")
        if not qfq:
            return []
        events, warnings = derive.derive_events(raw, qfq)
        for message in warnings:
            logger.warning("腾讯除权因子 %s: %s", symbol, message)
        with self._cache_lock:
            self._cache[key] = _CachedEvents(
                events=events,
                warnings=tuple(warnings),
                fetched_at=time.monotonic(),
            )
        return events

    # ------------------------------------------------------------------ realtime

    def get_realtime(self) -> list[dict]:
        """全市场快照。腾讯没有「一次拉全市场」的公开端点，所以这里返回空列表，
        由 `get_realtime_symbols` 按自选/详情/监控的实际需求按码补拉。

        契约允许软失败返回 `[]`：`quote_service` 会把"没覆盖到的标的"交给
        `get_realtime_symbols`，因此返回空不会抹掉已有行情。
        """
        return []

    def get_realtime_symbols(
        self,
        symbols: list[str],
        *,
        asset_type: str = "stock",
    ) -> list[dict] | None:
        """按码补拉自选/详情行情。失败返回 None（保留上轮有效缓存），
        成功但无数据返回 `[]`。不在这里跨源回退。"""
        wanted = [s for s in symbols if s]
        if not wanted:
            return []
        return self._fetch_quotes(wanted, asset_label=asset_type)

    def get_realtime_indices(self, symbols: list[str]) -> list[dict] | None:
        """指数快照（上证/深证/沪深300/创业板等）。腾讯指数与个股同一端点。"""
        wanted = [s for s in symbols if s]
        if not wanted:
            return []
        return self._fetch_quotes(wanted, asset_label="index")

    def _fetch_quotes(self, symbols: list[str], *, asset_label: str) -> list[dict] | None:
        """分块拉快照并映射为内部 realtime record。"""
        code_map = {self._to_tx(s): s for s in symbols}
        codes = [c for c in code_map if c]
        if not codes:
            return []
        try:
            records: list[dict] = []
            server_ms = 0
            for offset in range(0, len(codes), QUOTE_BATCH):
                chunk = codes[offset:offset + QUOTE_BATCH]
                rows, chunk_ms = tx_client.fetch_quotes(chunk)
                server_ms = server_ms or chunk_ms
                for code, fields in rows.items():
                    symbol = code_map.get(code)
                    if not symbol:
                        continue
                    record = _map_quote(symbol, fields, server_ms, asset_label)
                    if record is not None:
                        records.append(record)
        except tx_client.TencentError as exc:
            logger.warning("腾讯实时行情拉取失败（保留上轮缓存）: %s", exc)
            return None
        return records

    # ------------------------------------------------------------------ 试拉

    def test_dataset(self, dataset: str, symbols=None) -> dict:
        """设置页「试拉」：有界样本，不触发全量同步。"""
        sample = list(symbols or ["159516.SZ", "600519.SH"])[:5]
        try:
            if dataset == "adj_factor":
                frame = self.get_adj_factors(sample, None, None)
            elif dataset == "realtime":
                records = self.get_realtime_symbols(sample) or []
                frame = pl.DataFrame(records) if records else pl.DataFrame()
            else:
                return {
                    "provider": self.name,
                    "dataset": dataset,
                    "error": "本插件未声明该数据集，会回退 TickFlow",
                }
        except Exception as exc:  # noqa: BLE001 - 试拉把异常转成可读结果
            return {
                "provider": self.name,
                "dataset": dataset,
                "error": f"试拉失败: {exc}",
            }
        return {
            "provider": self.name,
            "dataset": dataset,
            "rows": frame.height if frame is not None else 0,
            "columns": frame.columns if frame is not None else [],
            "preview": frame.head(5).to_dicts() if frame is not None and not frame.is_empty() else [],
        }


def _safe(fn):
    """把线程池里的异常转成 None，避免一个标的废掉整批。"""

    def wrapper(arg):
        try:
            return fn(arg)
        except Exception as exc:  # noqa: BLE001
            logger.warning("腾讯取数失败（%s）: %s", arg, exc)
            return None

    return wrapper


# ---------------------------------------------------------------------- 快照映射

# qt.gtimg.cn 快照字段下标（实测，1-based 序号见注释）
_F_NAME = 1
_F_CODE = 2
_F_LAST = 3
_F_PREV_CLOSE = 4
_F_OPEN = 5
_F_VOLUME_HAND = 6  # 累计成交量（手）
_F_TIME = 30
_F_CHANGE = 31
_F_CHANGE_PCT = 32  # 百分数，如 2.45 = +2.45%
_F_HIGH = 33
_F_LOW = 34
_F_AMOUNT_WAN = 37  # 成交额（万元）
_F_TURNOVER = 38  # 换手率（百分数）
_F_AMPLITUDE = 43  # 振幅（百分数）


def _num(fields: list[str], index: int) -> float | None:
    """取数值字段；空串/异常返回 None（不伪造 0）。"""
    if index >= len(fields):
        return None
    text = fields[index].strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _map_quote(symbol: str, fields: list[str], server_ms: int, asset_label: str) -> dict | None:
    """腾讯快照行 → 内部 realtime record。

    单位口径：`change_pct` 百分数→小数制；`volume` 腾讯本身就是手，直接透传；
    `amount` 万元→元；`turnover_rate` 百分数→小数制。缺失字段置 None，不补 0。
    """
    last = _num(fields, _F_LAST)
    prev_close = _num(fields, _F_PREV_CLOSE)
    if last is None or prev_close is None:
        return None

    change_amount = _num(fields, _F_CHANGE)
    change_pct = _num(fields, _F_CHANGE_PCT)
    if change_pct is None and prev_close:
        change_pct = (last - prev_close) / prev_close * 100.0
    if change_amount is None and prev_close:
        change_amount = last - prev_close

    amount_wan = _num(fields, _F_AMOUNT_WAN)
    turnover = _num(fields, _F_TURNOVER)
    amplitude = _num(fields, _F_AMPLITUDE)

    return {
        "symbol": symbol,
        "name": (fields[_F_NAME].strip() or None) if len(fields) > _F_NAME else None,
        "last_price": last,
        "prev_close": prev_close,
        "open": _num(fields, _F_OPEN),
        "high": _num(fields, _F_HIGH),
        "low": _num(fields, _F_LOW),
        "volume": _num(fields, _F_VOLUME_HAND),
        "amount": None if amount_wan is None else amount_wan * 10_000.0,
        "change_amount": change_amount,
        # 契约：小数制（0.0245 = 2.45%）
        "change_pct": None if change_pct is None else change_pct / 100.0,
        # 腾讯振幅口径为百分数，转小数制与 enriched 管道一致
        "amplitude": None if amplitude is None else amplitude / 100.0,
        # 腾讯换手率口径为百分数，入口契约为小数制
        "turnover_rate": None if turnover is None else turnover / 100.0,
        "timestamp": server_ms,
        "session": asset_label,
    }
