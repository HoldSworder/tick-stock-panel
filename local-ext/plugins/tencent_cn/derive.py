"""从腾讯 raw/qfq 双序列推导单事件除权因子（ex_factor）。

## 腾讯的两种复权口径（这是本模块存在的全部理由）

腾讯不提供除权事件表，只给两条日 K：原始价 raw 与前复权价 qfq。实测（2026-12-02）
发现它对两类事件用**两套不同算法**，因此两条派生序列各自是阶梯：

- **现金分红：等差**。同一档内 `D = raw - qfq` 恒定，等于「未来累计每股分红」。
  600519 的 D 只有 5 个取值：`{0, 28.024, 51.981, 79.581, 103.463}`（越早越大）。
- **拆股/份额拆分：等比**。同一档内 `R = raw / qfq` 恒定。159516 两次 1:2 拆分，
  档内比值恰为 4 与 2 与 1。

只看 D 会把拆分读成「每天漂移」，只看 R 会把分红读成「每天漂移」。做法是**两条
都对台阶跑段检测，取台阶更平的那条**作为主信号（另一条在极平的时候一并补）。

## 为什么用「台阶跑段」而不是「单日跳变」

腾讯 qfq 价格只有 3 位小数，低价 ETF 的量化噪声单边可达 0.1%。单日差分阈值法会
在同日噪声与真事件之间反复误判（实测在 159516 上产生 100+ 个假事件）。改成：

1. 把序列按固定量化步长归并成「档位 id」；
2. 扫描连续同 id 的跑段（一档至少 MIN_RUN 天）；
3. 相邻两档的档位值差异就是一次事件，档位内噪声被中位数吃掉。

拆分步长量化到水平值的 0.5%（真拆分 ≥ 1.1 倍，小额分红交给现金通路），
现金步长量化到 0.0005 元（腾讯价格的最小变动单位的一半）。

## 事件与 TSP 契约

`app.indicators.pipeline._apply_adj_factor` 要「单事件比值、非累积」的 `ex_factor`，
用 ``adjusted = raw × cumprod(截至该日) / cumprod(全部)`` 还原前复权。于是：

- 拆分：``ex_factor = 旧档 R ÷ 新档 R``
- 现金分红：``ex_factor = P / (P − ΔD)``，P 为除权日前收盘，ΔD 为档位降幅

159516 → 事件 2.0 与 1.99897，前复权 2026-07-09 = 0.973、07-10 = 0.905。
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from datetime import date

# 拆分主信号量化步长（相对水平值）：真拆分为整数倍，0.5% 足够区分台阶与舍入噪声
SPLIT_QUANTUM_RATIO = 0.005
# 现金主信号量化步长（元/股）：腾讯价格 3 位小数，取半分为最小可分辨档位
CASH_QUANTUM = 0.0005
# 一档至少需要连续多少个交易日（防止单日噪声自成档）
MIN_RUN = 3
# 阶梯判据：跑段数上限。真阶梯约为「事件数」量级（两年十几个），漂移序列是行数量级
MAX_RUNS_ABS = 48
MAX_RUNS_RATIO = 0.10
# 档内离散度上限：腾讯真阶梯那侧档内恒等（离散度 ≈ 0），0.2% 足够区分
PLATEAU_TIGHTNESS = 0.002
# 拆分步长的有效范围（20:1 并股到 1:20 拆分）
_MIN_RATIO_STEP, _MAX_RATIO_STEP = 0.05, 20.0
# 拆分最小步进：真拆分为整数倍，1.8% 以下一律当作单边漂移不计事件
MIN_SPLIT_STEP = 0.018
# 单次每股分红上限：不超过前收盘的 60%（覆盖高分红 ETF 与大额特别分红）
MAX_CASH_FRACTION = 0.6


@dataclass(frozen=True)
class Event:
    """一个除权事件。"""

    trade_date: date
    ex_factor: float
    prev_close: float  # 除权日前一交易日原始收盘
    kind: str  # "split" 或 "dividend"
    step: float  # 主信号步进（拆分是比值，现金是每股金额）


@dataclass(frozen=True)
class _Run:
    """一段同档位的交易日区间。"""

    start: int  # 闭区间起点（closes 下标）
    end: int  # 闭区间终点
    level: float  # 该档位的中位值


def _to_date(text: str) -> date | None:
    try:
        return date.fromisoformat(text[:10])
    except (TypeError, ValueError):
        return None


def _closes(raw: dict[str, list[str]], qfq: dict[str, list[str]]) -> list[tuple[date, float, float]]:
    """取两条序列都有的收盘价（正数），按日期升序。"""
    out: list[tuple[date, float, float]] = []
    for text in sorted(set(raw) & set(qfq)):
        try:
            raw_close = float(raw[text][2])
            qfq_close = float(qfq[text][2])
        except (IndexError, TypeError, ValueError):
            continue
        if raw_close <= 0 or qfq_close <= 0:
            continue
        trade_date = _to_date(text)
        if trade_date is None:
            continue
        out.append((trade_date, raw_close, qfq_close))
    return out


def _runs(values: list[float], quantum: float) -> list[_Run]:
    """把序列切成同档位跑段；短于 MIN_RUN 的碎片并入较长的邻居。

    `quantum` 为量化步长，决定「多少差异算换档」——它必须按信号量级给出，
    否则会把舍入噪声当成新档位。
    """
    if not values or quantum <= 0:
        return []
    ids = [round(value / quantum) for value in values]
    runs: list[_Run] = []
    start = 0
    for i in range(1, len(ids) + 1):
        if i == len(ids) or ids[i] != ids[start]:
            runs.append(
                _Run(start=start, end=i - 1, level=statistics.median(values[start:i]))
            )
            start = i
    # 碎片合并：太短的跑段并入前一段（无法判断归属时宁可少报事件）
    merged: list[_Run] = []
    for run in runs:
        if merged and (run.end - run.start + 1) < MIN_RUN:
            prev = merged[-1]
            merged[-1] = _Run(start=prev.start, end=run.end, level=prev.level)
            continue
        merged.append(run)
    if len(merged) > 1 and (merged[0].end - merged[0].start + 1) < MIN_RUN:
        first = merged.pop(0)
        merged[0] = _Run(start=first.start, end=merged[0].end, level=merged[0].level)
    return merged


def _density(values: list[float], quantum: float) -> float:
    """档位数 / 行数；接近 0 是纯阶梯，接近 1 是连续漂移。

    实际判定用 `_is_plateau`（跑段数与长度无关），本函数仅保留给调试输出。
    """
    if not values or quantum <= 0:
        return 1.0
    return len({round(value / quantum) for value in values}) / len(values)


def _tightness(values: list[float], runs: list[_Run]) -> float:
    """档内离散度：每个跑段内各值相对该档中位数的中位偏差，再跨跑段取中位。

    这才是区分「真阶梯」与「碰巧分段」的判据：腾讯真阶梯那一侧跑段内是**恒等**的
    （现金差额恒为每股已分红、拆分比恒为整数倍），而另一侧只是价格变化的副产品，
    档内会持续漂移。值接近 0 为真阶梯。
    """
    if not runs:
        return 1.0
    per_run = []
    for run in runs:
        level = run.level
        if abs(level) < 1e-12:
            # 现金差额为 0 的档（尚未分红）离散度按 0 计
            per_run.append(0.0)
            continue
        deviations = [abs(values[i] / level - 1) for i in range(run.start, run.end + 1)]
        per_run.append(statistics.median(deviations))
    return statistics.median(per_run)


def _is_plateau(values: list[float], quantum: float, runs: list[_Run] | None = None) -> bool:
    """是否是真阶梯：跑段数受控 且 档内离散度极低。

    用跑段数而不是「档位数/行数」密度，是因为后者在短序列上对噪声过度敏感
    （10 行里 2 个事件也算 0.2），而真阶梯在两年窗口内跑段数量级恒定。
    行数少时相对比失去意义，所以只在行数足够时才施加相对约束。

    档内离散度是第二个必要条件：腾讯真阶梯那侧档内是恒等的，而另一侧只是价格
    变化的副产品。少了这一条，连续下跌但恰好被量化切成几段也会被判成阶梯。
    """
    runs = runs if runs is not None else _runs(values, quantum)
    if not runs:
        return False
    if len(runs) > MAX_RUNS_ABS:
        return False
    if len(values) >= 100 and len(runs) > len(values) * MAX_RUNS_RATIO:
        return False
    return _tightness(values, runs) <= PLATEAU_TIGHTNESS


def derive_events(
    raw: dict[str, list[str]],
    qfq: dict[str, list[str]],
) -> tuple[list[Event], list[str]]:
    """推导单事件因子。返回 (事件列表, 告警列表)。

    入参是 `client.fetch_kline` 的结构：`{date: [date, open, close, high, low, volume]}`。
    无事件返回空列表；告警只描述被丢弃或跳过的原因。
    """
    warnings: list[str] = []
    closes = _closes(raw, qfq)
    if len(closes) < MIN_RUN * 2:
        return [], warnings

    diffs = [c[1] - c[2] for c in closes]  # raw - qfq：现金分红阶梯
    ratios = [c[1] / c[2] for c in closes]  # raw / qfq：拆分阶梯
    ratio_quantum = max(statistics.median(ratios) * SPLIT_QUANTUM_RATIO, 1e-6)
    cash_runs = _runs(diffs, CASH_QUANTUM)
    split_runs = _runs(ratios, ratio_quantum)
    cash_tight = _tightness(diffs, cash_runs)
    split_tight = _tightness(ratios, split_runs)
    cash_plateau = _is_plateau(diffs, CASH_QUANTUM, cash_runs)
    split_plateau = _is_plateau(ratios, ratio_quantum, split_runs)

    if not cash_plateau and not split_plateau:
        warnings.append(
            "两条复权序列都不是阶梯（现金档跑段 "
            f"{len(cash_runs)} 离散 {cash_tight:.4f}、拆分档跑段 {len(split_runs)} "
            f"离散 {split_tight:.4f} / {len(closes)} 行），本标的跳过复权因子推导"
        )
        return [], warnings

    # 只采用「档内最紧」的那条作为主信号：腾讯对每个标的只用其中一种口径，
    # 另一条是价格变化的副产品（档内持续漂移）。只有两条同样紧（差距不到一倍）
    # 才认为可能同时存在拆分与分红，此时两条都算。
    events: list[Event] = []
    both = (
        cash_plateau
        and split_plateau
        and max(cash_tight, split_tight) <= min(cash_tight, split_tight) * 2 + 1e-6
    )
    if both or (split_plateau and split_tight <= cash_tight):
        events.extend(_split_events(closes, ratios, ratio_quantum, warnings))
    if both or (cash_plateau and cash_tight < split_tight):
        events.extend(_dividend_events(closes, diffs, warnings))

    # 同一交易日只保留一个事件（拆分与分红同日时以主信号为准）
    unique: dict[date, Event] = {}
    for event in events:
        unique.setdefault(event.trade_date, event)
    return [unique[d] for d in sorted(unique)], warnings


def _split_events(
    closes: list[tuple[date, float, float]],
    ratios: list[float],
    quantum: float,
    warnings: list[str],
) -> list[Event]:
    """拆分/份额拆分：raw/qfq 档位往下走（历史档更高）。"""
    events: list[Event] = []
    runs = _runs(ratios, quantum)
    for prev, cur in zip(runs, runs[1:]):
        if cur.level <= 0:
            continue
        step = prev.level / cur.level
        if abs(step - 1.0) <= quantum / max(cur.level, 1e-9):
            continue
        if not (_MIN_RATIO_STEP < step < _MAX_RATIO_STEP):
            warnings.append(f"{closes[cur.start][0]} 拆分步进 {step:.4f} 超出合理范围，已丢弃")
            continue
        if abs(step - 1.0) <= MIN_SPLIT_STEP:
            # 拆分必须明显大于量化噪声（真拆分 ≥1.1 倍），否则只是单边漂移
            continue
        events.append(
            Event(
                trade_date=closes[cur.start][0],
                ex_factor=round(step, 8),
                prev_close=closes[cur.start - 1][1],
                kind="split",
                step=round(step, 8),
            )
        )
    return events


def _dividend_events(
    closes: list[tuple[date, float, float]],
    diffs: list[float],
    warnings: list[str],
) -> list[Event]:
    """现金分红：raw-qfq 档位往下走（历史档更高），降幅即每股分红。"""
    events: list[Event] = []
    runs = _runs(diffs, CASH_QUANTUM)
    for prev, cur in zip(runs, runs[1:]):
        step = prev.level - cur.level
        if step <= CASH_QUANTUM:
            continue
        prev_close = closes[cur.start - 1][1]
        if prev_close <= 0 or step >= prev_close * MAX_CASH_FRACTION:
            warnings.append(
                f"{closes[cur.start][0]} 每股分红 {step:.4f} 相对前收盘 {prev_close:.3f} 不合理，已丢弃"
            )
            continue
        events.append(
            Event(
                trade_date=closes[cur.start][0],
                ex_factor=round(prev_close / (prev_close - step), 8),
                prev_close=prev_close,
                kind="dividend",
                step=round(step, 6),
            )
        )
    return events


def rebuild_deviation(
    closes: list[tuple[date, float, float]],
    events: list[Event],
) -> float:
    """用推导因子重建前复权序列，返回与腾讯 qfq 的最大相对偏差（自检用）。

    重建口径与 TSP `_apply_adj_factor` 一致。腾讯现金分红算等差、这里是等比，
    远期历史天然有 0.1%–0.3% 的口径差，属模型差异而非错误。
    """
    if not events:
        return 0.0
    total = 1.0
    for event in events:
        total *= event.ex_factor
    biggest = 0.0
    cumulative = 1.0
    pointer = 0
    for trade_date, raw_close, qfq_close in closes:
        while pointer < len(events) and events[pointer].trade_date <= trade_date:
            cumulative *= events[pointer].ex_factor
            pointer += 1
        rebuilt = raw_close * cumulative / total
        biggest = max(biggest, abs(rebuilt - qfq_close) / qfq_close)
    return biggest
