# P0-4 ETF 盯盘规则

把 stock-agent 的 ETF 多周期盯盘规则搬到 TSP 的信号 + 监控体系。

## 先说清楚搬了什么、没搬什么

原系统（`stock-agent/backend/src/etfwatch/`）是**三周期 MACD 分层**：
30m 金叉买 L1(40%)、60m 金叉买 L2(40%)、日线金叉买 L3(20%)，配零轴/大周期过滤、
硬止损（7% 或破 MA20）、移动止盈（回撤 12%）、30m 死叉跌破近 3 根低点才撤层。

TSP 搬不了的部分有硬约束，不是懒：

| 原规则 | TSP | 为什么 |
| --- | --- | --- |
| 日线 MACD 金叉/死叉 | ✅ | `macd_dif`/`macd_dea` 是信号白名单字段 |
| 日线破 MA20/MA60 | ✅ | `ma20`/`ma60` 白名单字段 |
| 零轴过滤 DIF>0 | ✅ | 常量比较即可 |
| 30m/60m MACD 分层 | ❌ | TSP 盘中特征只有 11 个（price/vwap/量比），**没有分钟级 MACD** |
| 移动止盈（峰值回撤） | ❌ | 监控规则无持仓峰值的持久状态 |
| 份额/量比确认层 | ❌ | 依赖 akshare 的 ETF 份额接口，TSP 无此数据面 |

所以本包只做一个**完整、可验证的子集**：日线金叉建仓 + 日线死叉撤层 + MA20/MA60 风控。
30m/60m 分层与移动止盈继续留在 stock-agent。做半成品比不做更坑。

## 五个信号

| 信号 | 方向 | 含义 |
| --- | --- | --- |
| `etfm_l3_golden_above_zero` | 建仓 | 日线 MACD 金叉且 DIF>0（对应原 L3 确认仓） |
| `etfm_l3_golden_below_zero` | 观察 | 金叉但在水下 —— 原引擎降级为 0 仓位观察 |
| `etfm_dead_cross` | 撤层 | 日线死叉 |
| `etfm_ma20_break` | 止损 | 收盘下穿 MA20 |
| `etfm_below_ma60` | 风控 | 收盘下穿 MA60（逆势禁建仓） |

## 一个容易踩的坑：用「沿」不用「状态」

第一版把「跌破 MA20」写成 `close < ma20`，实测 **104/242 天都命中**（43%）。
这不是 bug，是语义错了：它是一种**状态**，下跌趋势里天天成立。做成监控规则会在
冷却期一过就重报，变成噪声。

改成下穿沿（今日跌破 + 昨日未破）后命中 11 次（5%），只在真的破位那天报一次。
验收脚本里有命中率断言（<30%）守着这一点。

## 怎么用

```bash
# 1. 生成规则包
backend/.venv/bin/python local-ext/etf-watch/export_etf_rules.py

# 2. 在面板「设置 → 导入与备份」导入 etf-watch-rules.zip

# 3. 看监控规则怎么写（参数已填好，照抄）
backend/.venv/bin/python local-ext/etf-watch/print_rule_templates.py
```

## 验收

```bash
backend/.venv/bin/python local-ext/etf-watch/verify_etf_rules.py --data-dir <DATA_DIR>
```

它会读真实的 `kline_etf_enriched`，走上游 `compute_all` 算指标，再用上游
`build_expressions` 编译我们的信号求值，检查：

1. 每个信号命中数 > 0（否则就是条件写错、永远不触发）；
2. 零轴 / 水下 / MA20 / MA60 的口径逐行校验（0 行违背）；
3. 破位类信号命中率 < 30%（防状态型刷屏）。

实测（159516.SZ 242 个交易日）：金叉零轴上 3 次、水上 6 次、死叉 8 次、
破 MA20 11 次、破 MA60 7 次，全部口径断言通过。

## 一个已知限制

ETF 不能绑「自选分组」作用域 —— 上游 `monitor_rules.validate` 明确限制
`watchlist_group` 仅支持个股。所以 ETF 规则必须用 `scope=symbols` 显式列标的，
新增 ETF 时要回来改规则。模板里已经写明。
