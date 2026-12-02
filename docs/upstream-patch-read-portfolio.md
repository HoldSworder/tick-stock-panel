# 上游补丁草稿：新增 `read:portfolio` 只读 scope

> 状态：已在 fork（HoldSworder/tick-stock-panel）落地并验证；本文件是**向上游提 issue/PR 用的草稿**，
> 未经主人拍板不提交到上游。

## 问题

开放接口现有六档 scope，但**没有任何一档能表达「读用户自己的持仓」**：

| 现有 scope | 能读 | 为什么不够 |
| --- | --- | --- |
| `read:market` | 行情 | 看不到自选/持仓 |
| `read:analysis` | 策略/回测/环境/告警 | **过宽**：盯盘 Agent 只需知道持仓，不需要读全部策略定义与回测报告 |
| `paper:trade` | 模拟盘（含写入） | 写权限，敏感度过高，只读场景不该给 |

`/api/watchlist` 和 `/api/lots` 在 `_RULES` 里根本没有登记，所以**任何 Token 都读不到自选与批次**（一律 403）。

## 影响

外部只读 Agent（盯盘、持仓复盘、组合日报）无法回答「我持有什么、成本多少、止损线在哪」，
而这恰好是给持仓建议的最基本输入。用户只能在两个坏选项间选：给 `paper:trade` 这种带写的权限，
或者根本不给。

## 提议

最小只读一档：

```python
# api_tokens.py
SCOPES = (
    "read:market",
    "read:ext",
    "write:ext",
    "read:analysis",
    "read:portfolio",   # 新增
    "run:backtest",
    "paper:trade",
)
```

```python
# api_gateway.py 的 _RULES
    ("GET", "/api/watchlist", "read:portfolio"),
    ("GET", "/api/lots", "read:portfolio"),
```

只开 `GET`。写自选、改批次、删批次仍然 `required_scope()` 返回 `None`（不对外），
与现有「管理面永不开放给 Token」的设计一致。

## 为什么不是扩展包

试过用上游的「后端扩展包」（`extension.yaml` + `register_router`）来做，但：

1. 扩展包只能注册 `/api/extensions/<id>/` 下的新路由，**无法给已有路由加 scope**；
2. scope 列表是 `api_tokens.SCOPES` 里的硬编码元组，扩展无注册入口。

所以在 scope 可扩展之前，只能改核心。整个补丁 5 行 + 7 条测试断言。

## 验证

```bash
cd backend && uv run --frozen python -m pytest tests/test_api_gateway.py -q
# 15 passed（新增 7 条断言：正向映射 + 写操作仍为 None）
```

真机链路（面板 + HTTP MCP 桥）：

```
带 read:portfolio 的 Token → get_lots 返回 5 条批次          ✓
只有 read:market 的 Token → get_lots 返回 403 + 缺哪个 scope  ✓
POST /api/watchlist（同一 Token）→ 403                        ✓
不带 Authorization → 报错文案指回「设置 → 开放接口」          ✓
```

## 兼容性

- 纯新增：不改现有 scope 语义、不动现有路由的映射；
- 默认值不变：`ApiTokens.tsx` 新建 Token 仍只默认勾 `read:market`；
- 旧 Token 不受影响（它们的 `scopes` 不会突然变宽）。

## 建议的上游落地形式

如果维护者觉得再加一档 scope 太多，替代方案是把自选/批次归到 `read:analysis`。
但那会把「读持仓」和「读全部策略与回测」绑在一起，不符合最小权限。
如果更倾向通用化，可以考虑把 `SCOPES` 改成可注册集合（扩展包注册自定义 scope），
不过那是大改动，不适合与本补丁捆绑。
