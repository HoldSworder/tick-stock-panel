"""腾讯行情 HTTP 客户端（纯标准库，runtime: none）。

只做两件事：取日 K（原始价 / 前复权）与取实时快照，并把腾讯的字段口径
（GBK 编码、`~` 分隔、复权参数）收在这里，不向上层泄漏。

接口说明（实测 2026-12-02）：

- 日 K 原始价：`/appstock/app/kline/kline?param=<code>,day,<start>,<end>,<count>`
- 日 K 前复权：`/appstock/app/fqkline/get?param=<code>,day,<start>,<end>,<count>,qfq`
  返回键为 `day` / `qfqday`；两者价格列顺序为
  `[date, open, close, high, low, volume]`（注意 close 在第二位）。
- 实时快照：`https://qt.gtimg.cn/q=<code1>,<code2>...`，GBK 编码，`v_<code>="..."`

同一接口在腾讯三个自有域名上都可用，但**可用性反过来**：实测 2026-12-02 本机
`web.ifzq.gtimg.cn` 两个端点都 200，而 `ifzq.gtimg.cn` 与
`proxy.finance.qq.com/ifzqgtimg` 一律 501（WAF），群晖 NAS 上恰好相反。
因此三个主机全列上，按「web → ifzq → proxy」顺序探测，单个失败只记错误
再换下一个，不跳供应商。
"""

from __future__ import annotations

import json
import logging
import time
import urllib.parse
import urllib.request

logger = logging.getLogger(__name__)

# 日 K 主机，按顺序尝试。三个都是腾讯自有域名的同一接口，只是不同网络环境下
# 被 WAF 放行的那个不同：本机 `web.` 通、NAS 上 `ifzq.` 通，所以全列上逐个探测。
_KLINE_HOSTS = (
    "https://web.ifzq.gtimg.cn",
    "https://ifzq.gtimg.cn",
    "https://proxy.finance.qq.com/ifzqgtimg",
)
_QUOTE_HOST = "https://qt.gtimg.cn/q="

_USER_AGENT = "Mozilla/5.0 (compatible; tsp-tencent-cn/1.0)"
_TIMEOUT = 15.0
# 腾讯单次最多返回 640 根日 K，窗口再大也只截尾
_MAX_ROWS = 640


class TencentError(RuntimeError):
    """腾讯接口不可用或返回结构异常。"""


def _get(url: str, *, encoding: str = "utf-8", retries: int = 2, timeout: float = _TIMEOUT) -> str:
    """带退避重试的 GET；非 2xx 与网络异常统一抛 TencentError。"""
    last: Exception | None = None
    for attempt in range(retries):
        request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read().decode(encoding, "ignore")
        except Exception as exc:  # noqa: BLE001 - 统一转成 TencentError
            last = exc
            if attempt + 1 < retries:
                time.sleep(0.6 * (attempt + 1))
    raise TencentError(f"{url.split('?')[0]} 请求失败: {last}")


def _kline_url(host: str, code: str, start: str, end: str, count: int, adjust: str) -> str:
    """拼日 K 请求 URL；adjust 为空串表示原始价。"""
    endpoint = "fqkline/get" if adjust else "kline/kline"
    suffix = f",{adjust}" if adjust else ""
    param = f"{code},day,{start or ''},{end or ''},{min(count, _MAX_ROWS)}{suffix}"
    return f"{host}/appstock/app/{endpoint}?param={param}"


def fetch_kline(
    code: str,
    *,
    start: str = "",
    end: str = "",
    count: int = _MAX_ROWS,
    adjust: str = "",
) -> dict[str, list[str]]:
    """取日 K，返回 `{date: [date, open, close, high, low, volume]}`。

    `adjust` 取空串（原始价）或 `"qfq"`（前复权）。空结果返回空 dict，
    接口结构异常抛 TencentError——调用方据此区分「该标的无数据」与「接口变了」。
    """
    key = f"{adjust}day" if adjust else "day"
    errors: list[str] = []
    for host in _KLINE_HOSTS:
        try:
            payload = json.loads(_get(_kline_url(host, code, start, end, count, adjust)))
        except (TencentError, ValueError) as exc:
            errors.append(str(exc))
            continue
        data = (payload or {}).get("data") or {}
        block = data.get(code)
        if not isinstance(block, dict):
            # 未知代码时腾讯返回 data=[] 或空对象，属正常空结果
            errors.append(f"{host} 无 {code} 数据块")
            continue
        rows = block.get(key) or []
        if not rows:
            return {}
        out: dict[str, list[str]] = {}
        for row in rows:
            if not isinstance(row, list) or len(row) < 6:
                continue
            out[str(row[0])] = [str(x) for x in row[:6]]
        if not out:
            errors.append(f"{host} 返回 {len(rows)} 行但全部无法解析")
            continue
        return out
    raise TencentError(f"{code} 日K取数失败: {'; '.join(errors[-2:])}")


def fetch_quotes(codes: list[str]) -> tuple[dict[str, list[str]], int]:
    """批量取实时快照，返回 `({code: fields}, 服务端时间戳ms)`。

    `qt.gtimg.cn` 单次可带数百个代码（实测 800 个仍返回 754 条有效行），
    调用方按块调用。服务端时间戳取任意一行的 `fields[30]`
    （形如 `20261202161448`），解析失败退本地时间。
    """
    if not codes:
        return {}, int(time.time() * 1000)
    text = _get(_QUOTE_HOST + ",".join(codes), encoding="gbk", retries=2)
    out: dict[str, list[str]] = {}
    server_ms = 0
    for chunk in text.split(";"):
        chunk = chunk.strip()
        if not chunk.startswith("v_") or "=" not in chunk:
            continue
        name, _, raw = chunk.partition("=")
        code = name[2:].strip()
        fields = raw.strip().strip('"').split("~")
        out_code = code
        if len(fields) < 33:
            # 退市/停牌代码腾讯返回极短行，跳过而不是伪造
            logger.debug("腾讯快照短行跳过: %s", out_code)
            continue
        out[out_code] = fields
        if not server_ms:
            server_ms = _parse_quote_time(fields[30])
    if not out:
        raise TencentError("实时快照返回 0 行，疑似接口结构变化")
    return out, server_ms or int(time.time() * 1000)


def _parse_quote_time(raw: str) -> int:
    """`20261202161448` → 毫秒时间戳；解析失败返回 0。"""
    digits = "".join(ch for ch in raw if ch.isdigit())
    if len(digits) < 14:
        return 0
    try:
        parsed = time.strptime(digits[:14], "%Y%m%d%H%M%S")
    except ValueError:
        return 0
    # 腾讯给的是北京墙钟，按东八区折算成 epoch 毫秒
    return int(time.mktime(parsed) * 1000) - _tz_offset_ms()


def _tz_offset_ms() -> int:
    """本地时区相对 UTC 的偏移（毫秒）；用 time 模块避免依赖 tzdata。"""
    return -time.timezone * 1000 if not time.daylight else -time.altzone * 1000


def quote_symbols_url(codes: list[str]) -> str:
    """调试用：返回快照请求 URL（不含凭据）。"""
    return _QUOTE_HOST + urllib.parse.quote(",".join(codes), safe=",")
