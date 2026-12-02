"""tencent_cn 插件的契约测试。

按 `docs/plugin-development.md` 的测试要求，覆盖：字段映射与单位换算、空结果、
上游失败（软失败/硬失败分层）、阶梯推导算法（拆分与分红两条通路）、能力声明。

全程**不访问真实网络**：所有 HTTP 入口用假 `client.fetch_kline` / `fetch_quotes` 注入。

运行：

    cd backend && uv run --frozen python -m pytest \\
        ../local-ext/tests/test_tencent_cn.py -q
"""

from __future__ import annotations

import sys
from datetime import date, datetime
from pathlib import Path

import polars as pl
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "local-ext" / "plugins"))

from app.data_providers.base import ProviderRequestError  # noqa: E402
from tencent_cn import client as tx_client  # noqa: E402
from tencent_cn import derive  # noqa: E402
from tencent_cn import provider as tx_provider  # noqa: E402


# ---------------------------------------------------------------- 伪数据构造


def _row(day: str, raw_close: float, qfq_close: float) -> tuple[list[str], list[str]]:
    """构造腾讯同形的两条行：`[date, open, close, high, low, volume]`。"""
    return (
        [day, f"{raw_close}", f"{raw_close}", f"{raw_close}", f"{raw_close}", "1000.000"],
        [day, f"{qfq_close}", f"{qfq_close}", f"{qfq_close}", f"{qfq_close}", "1000.000"],
    )


def _split_series() -> tuple[dict, dict]:
    """两只股票 1:2 拆分：拆分前 raw/qfq = 4，拆分后 = 2，再后 = 1。"""
    raw: dict[str, list[str]] = {}
    qfq: dict[str, list[str]] = {}
    plan = [
        ("2026-01-05", 4.00, 1.00),
        ("2026-01-06", 4.04, 1.01),
        ("2026-01-07", 4.08, 1.02),
        ("2026-01-08", 4.12, 1.03),
        ("2026-01-09", 2.06, 1.03),  # 1:2 拆分（raw/qfq 4→2）
        ("2026-01-12", 2.08, 1.04),
        ("2026-01-13", 2.10, 1.05),
        ("2026-01-14", 1.05, 1.05),  # 再一次 1:2 拆分（2→1）
        ("2026-01-15", 1.06, 1.06),
        ("2026-01-16", 1.07, 1.07),
    ]
    for day, raw_close, qfq_close in plan:
        r, q = _row(day, raw_close, qfq_close)
        raw[day] = r
        qfq[day] = q
    return raw, qfq


def _dividend_series() -> tuple[dict, dict]:
    """一只 ETF 两次分红：raw - qfq 从 0.30 降到 0.20 再到 0.10。"""
    raw: dict[str, list[str]] = {}
    qfq: dict[str, list[str]] = {}
    plan = [
        ("2026-02-02", 4.00, 3.70),
        ("2026-02-03", 4.02, 3.72),
        ("2026-02-04", 4.04, 3.74),
        ("2026-02-05", 4.06, 3.76),
        ("2026-02-06", 3.96, 3.76),  # 除息 0.10（差额 0.30→0.20）
        ("2026-02-09", 3.98, 3.78),
        ("2026-02-10", 4.00, 3.80),
        ("2026-02-11", 3.90, 3.80),  # 再除息 0.10（0.20→0.10）
        ("2026-02-12", 3.92, 3.82),
        ("2026-02-13", 3.94, 3.84),
    ]
    for day, raw_close, qfq_close in plan:
        r, q = _row(day, raw_close, qfq_close)
        raw[day] = r
        qfq[day] = q
    return raw, qfq


# ---------------------------------------------------------------- 推导算法


def test_split_events_use_ratio_plateau():
    """拆分：ex_factor 应为旧档/新档比值，且只在拆分日出现。"""
    raw, qfq = _split_series()
    events, warnings = derive.derive_events(raw, qfq)
    assert warnings == []
    by_day = {e.trade_date.isoformat(): e for e in events}
    assert set(by_day) == {"2026-01-09", "2026-01-14"}
    assert by_day["2026-01-09"].kind == "split"
    assert by_day["2026-01-09"].ex_factor == pytest.approx(2.0, abs=1e-6)
    assert by_day["2026-01-14"].ex_factor == pytest.approx(2.0, abs=1e-6)


def test_dividend_events_use_cash_plateau():
    """分红：ex_factor = P / (P - ΔD)，ΔD 为档位降幅。"""
    raw, qfq = _dividend_series()
    events, warnings = derive.derive_events(raw, qfq)
    assert warnings == []
    by_day = {e.trade_date.isoformat(): e for e in events}
    assert set(by_day) == {"2026-02-06", "2026-02-11"}
    first = by_day["2026-02-06"]
    assert first.kind == "dividend"
    assert first.step == pytest.approx(0.10, abs=1e-6)
    # 前收盘 4.06，每股分红 0.10 → 4.06 / 3.96
    assert first.ex_factor == pytest.approx(4.06 / 3.96, abs=1e-6)


def test_no_event_returns_empty_without_warning():
    """价格连续、无除权的标的应返回空事件且不告警（不得伪造事件）。"""
    raw: dict[str, list[str]] = {}
    qfq: dict[str, list[str]] = {}
    for i in range(12):
        day = f"2026-03-{i + 2:02d}"
        raw[day], qfq[day] = _row(day, 1.00 + i * 0.01, 1.00 + i * 0.01)
    events, warnings = derive.derive_events(raw, qfq)
    assert events == []
    assert warnings == []


def test_empty_input_returns_empty():
    events, warnings = derive.derive_events({}, {})
    assert events == []
    assert warnings == []


def test_single_noisy_day_does_not_create_event():
    """单日 qfq 噪声（无后续台阶）不应被当成除权事件。"""
    raw: dict[str, list[str]] = {}
    qfq: dict[str, list[str]] = {}
    for i in range(12):
        day = f"2026-04-{i + 1:02d}"
        raw[day], qfq[day] = _row(day, 2.00, 2.00)
    # 中间一天 qfq 错成 2.01，次日恢复
    raw["2026-04-05"], qfq["2026-04-05"] = _row("2026-04-05", 2.00, 2.01)
    events, _ = derive.derive_events(raw, qfq)
    assert events == []


# ---------------------------------------------------------------- Provider


class _FakeKline:
    """按 (code, adjust) 返回预置序列；可注入异常。"""

    def __init__(self, mapping, error: Exception | None = None):
        self.mapping = mapping
        self.error = error
        self.calls: list[tuple[str, str]] = []

    def __call__(self, code, *, start="", end="", count=640, adjust=""):
        self.calls.append((code, adjust))
        if self.error:
            raise self.error
        return self.mapping.get((code, adjust), {})


def test_provider_adj_factors_maps_events(monkeypatch):
    raw, qfq = _split_series()
    fake = _FakeKline({("sz159516", ""): raw, ("sz159516", "qfq"): qfq})
    monkeypatch.setattr(tx_client, "fetch_kline", fake)
    provider = tx_provider.TencentProvider()

    frame = provider.get_adj_factors(
        ["159516.SZ"], datetime(2026, 1, 1), datetime(2026, 2, 1),
    )
    assert frame.columns == ["symbol", "trade_date", "ex_factor"]
    assert frame.height == 2
    assert frame["symbol"].unique().to_list() == ["159516.SZ"]
    assert frame["trade_date"].to_list() == [date(2026, 1, 9), date(2026, 1, 14)]
    assert frame["ex_factor"].to_list() == pytest.approx([2.0, 2.0], abs=1e-6)


def test_provider_adj_factors_filters_by_window(monkeypatch):
    """窗口外的历史事件不得写入（增量同步靠这个语义）。"""
    raw, qfq = _split_series()
    fake = _FakeKline({("sz159516", ""): raw, ("sz159516", "qfq"): qfq})
    monkeypatch.setattr(tx_client, "fetch_kline", fake)
    provider = tx_provider.TencentProvider()
    frame = provider.get_adj_factors(
        ["159516.SZ"], datetime(2026, 1, 10), datetime(2026, 2, 1),
    )
    assert frame["trade_date"].to_list() == [date(2026, 1, 14)]


def test_provider_adj_factors_empty_source_returns_empty(monkeypatch):
    """腾讯返回空（停牌/退市）时返回空表，不抛异常（上层据此回退）。"""
    fake = _FakeKline({})
    monkeypatch.setattr(tx_client, "fetch_kline", fake)
    provider = tx_provider.TencentProvider()
    frame = provider.get_adj_factors(
        ["159516.SZ"], datetime(2026, 1, 1), datetime(2026, 2, 1),
    )
    assert frame.is_empty()
    assert frame.columns == ["symbol", "trade_date", "ex_factor"]


def test_provider_adj_factors_all_failed_raises(monkeypatch):
    """全部标的取数失败必须报错，不能伪装成「无除权」。"""
    fake = _FakeKline({}, error=tx_client.TencentError("boom"))
    monkeypatch.setattr(tx_client, "fetch_kline", fake)
    provider = tx_provider.TencentProvider()
    with pytest.raises(ProviderRequestError):
        provider.get_adj_factors(["159516.SZ"], datetime(2026, 1, 1), datetime(2026, 2, 1))


def test_provider_adj_factors_partial_failure_keeps_success(monkeypatch):
    """部分标的失败只影响自己，成功标的仍应返回。"""
    raw, qfq = _split_series()

    def fake(code, *, start="", end="", count=640, adjust=""):
        if code == "sh600519":
            raise tx_client.TencentError("boom")
        return ({("sz159516", ""): raw, ("sz159516", "qfq"): qfq}).get((code, adjust), {})

    monkeypatch.setattr(tx_client, "fetch_kline", fake)
    provider = tx_provider.TencentProvider()
    frame = provider.get_adj_factors(
        ["159516.SZ", "600519.SH"], datetime(2026, 1, 1), datetime(2026, 2, 1),
    )
    assert set(frame["symbol"].unique().to_list()) == {"159516.SZ"}


def test_provider_symbol_format():
    provider = tx_provider.TencentProvider()
    assert provider._to_tx("600519.SH") == "sh600519"
    assert provider._to_tx("159516.SZ") == "sz159516"
    assert provider._to_tx("600519") == "sh600519"
    assert provider._to_tx("159516") == "sz159516"
    assert provider._to_tx("") == ""


def test_provider_dataset_declaration():
    """只声明真实提供的数据集；未声明的数据集不得出现。"""
    provider = tx_provider.TencentProvider()
    assert set(provider.config.datasets) == {"adj_factor", "realtime"}
    assert provider.name == "tencent_cn"


# ---------------------------------------------------------------- realtime 映射


def _snapshot(fields: dict[int, str]) -> list[str]:
    """构造最少 60 列的腾讯快照行。"""
    row = [""] * 60
    for index, value in fields.items():
        row[index] = value
    return row


def test_realtime_unit_conversion():
    """百分数→小数制、万元→元、volume 保持手。"""
    fields = _snapshot({
        1: "贵州茅台",
        3: "1481.78",
        4: "1481.06",
        5: "1470.58",
        6: "39828",
        30: "20261202161448",
        31: "0.72",
        32: "2.45",
        33: "1494.74",
        34: "1462.00",
        37: "589756",
        38: "0.32",
        43: "2.21",
    })
    record = tx_provider._map_quote("600519.SH", fields, 1_700_000_000_000, "stock")
    assert record is not None
    assert record["symbol"] == "600519.SH"
    assert record["last_price"] == pytest.approx(1481.78)
    assert record["prev_close"] == pytest.approx(1481.06)
    assert record["volume"] == pytest.approx(39828.0)  # 腾讯本身就是手
    assert record["amount"] == pytest.approx(5_897_560_000.0)  # 万元→元
    assert record["change_pct"] == pytest.approx(0.0245)  # 2.45% → 小数制
    assert record["turnover_rate"] == pytest.approx(0.0032)
    assert record["amplitude"] == pytest.approx(0.0221)
    assert record["timestamp"] == 1_700_000_000_000


def test_realtime_missing_fields_are_none_not_zero():
    """缺失字段置 None，不启发式补 0。"""
    fields = _snapshot({1: "X", 3: "10.0", 4: "9.8"})
    record = tx_provider._map_quote("159516.SZ", fields, 1, "etf")
    assert record is not None
    assert record["amount"] is None
    assert record["turnover_rate"] is None
    assert record["amplitude"] is None
    # 可推导字段按口径补：change_pct = (last-prev)/prev（小数制）
    assert record["change_pct"] == pytest.approx(0.2 / 9.8)
    assert record["change_amount"] == pytest.approx(0.2)


def test_realtime_missing_price_returns_none():
    assert tx_provider._map_quote("159516.SZ", _snapshot({1: "X"}), 1, "stock") is None


def test_provider_realtime_empty_universe_returns_empty():
    provider = tx_provider.TencentProvider()
    assert provider.get_realtime() == []
    assert provider.get_realtime_symbols([]) == []
    assert provider.get_realtime_indices([]) == []


def test_provider_realtime_soft_fail_returns_none(monkeypatch):
    """快照接口报错返回 None（保留上轮缓存），不抛异常、不跨源回退。"""
    def boom(codes):
        raise tx_client.TencentError("boom")

    monkeypatch.setattr(tx_client, "fetch_quotes", boom)
    provider = tx_provider.TencentProvider()
    assert provider.get_realtime_symbols(["600519.SH"]) is None
    assert provider.get_realtime_indices(["000001.SH"]) is None


def test_provider_realtime_maps_codes(monkeypatch):
    def fake(codes):
        return (
            {
                "sh600519": _snapshot({1: "贵州茅台", 3: "1481.78", 4: "1481.06"}),
            },
            1_700_000_000_000,
        )

    monkeypatch.setattr(tx_client, "fetch_quotes", fake)
    provider = tx_provider.TencentProvider()
    records = provider.get_realtime_symbols(["600519.SH", "159516.SZ"])
    assert records is not None
    assert [r["symbol"] for r in records] == ["600519.SH"]


def test_test_dataset_unknown_dataset_reports_fallback(monkeypatch):
    provider = tx_provider.TencentProvider()
    result = provider.test_dataset("daily")
    assert "error" in result
    assert "TickFlow" in result["error"]


# ---------------------------------------------------------------- client 解析


def test_client_parses_kline_row_order(monkeypatch):
    """腾讯行顺序是 [date, open, close, high, low, volume]，close 在第二位。"""
    payload = (
        '{"code":0,"data":{"sz159516":{"qfqday":['
        '["2026-07-09","0.903","0.973","0.973","0.889","51677053.000"]]}}}'
    )

    def fake_get(url, *, encoding="utf-8", retries=2, timeout=15.0):
        return payload

    monkeypatch.setattr(tx_client, "_get", fake_get)
    rows = tx_client.fetch_kline("sz159516", adjust="qfq")
    assert rows["2026-07-09"][1] == "0.903"  # open
    assert rows["2026-07-09"][2] == "0.973"  # close


def test_client_raises_on_all_hosts_failing(monkeypatch):
    def boom(*args, **kwargs):
        raise tx_client.TencentError("down")

    monkeypatch.setattr(tx_client, "_get", boom)
    with pytest.raises(tx_client.TencentError):
        tx_client.fetch_kline("sz159516")


def test_client_empty_data_block_returns_empty(monkeypatch):
    monkeypatch.setattr(tx_client, "_get", lambda *a, **k: '{"code":0,"data":{}}')
    monkeypatch.setattr(tx_client, "_KLINE_HOSTS", ("https://a",))
    # 所有主机都无数据块 → 抛错（区分「接口变了」与「无数据」）
    with pytest.raises(tx_client.TencentError):
        tx_client.fetch_kline("sz159516")


def test_client_quote_time_parsing():
    assert tx_client._parse_quote_time("20261202161448") > 0
    assert tx_client._parse_quote_time("") == 0
    assert tx_client._parse_quote_time("abc") == 0
