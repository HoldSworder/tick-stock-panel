# local-ext 部署

**核心补丁 0 处，所以不需要自己构建镜像** —— 直接用官方 GHCR 镜像。

## 部署顺序

```bash
# 1. 拉官方镜像并起容器（只在需要的机器上）
docker pull ghcr.io/shy3130/tick-stock-panel:latest

# 2. 装数据源插件 + 写偏好（不改镜像，docker cp + exec）
bash local-ext/deploy/push_ext.sh <ssh-host>

# 3. 装 agent_bridge 扩展包（三张投影表，零补丁关键）
backend/.venv/bin/python local-ext/tests/test_agent_bridge.py --data-dir <DATA_DIR>

# 4. 起 MCP 桥（给 bot 用的 HTTP 入口）
uv --directory local-ext/mcp-http run --frozen python -m tsp_mcp_http.server \
    --host 0.0.0.0 --port 9123
```

## 硬约束

- **不停、不删任何现有容器**。`push_ext.sh` 只做 `docker cp` 与容器内命令，不改 compose。
- 端口冲突就换端口，不改别人的映射。
- 口令不入仓：走 `AUTH_PASSWORD` 环境变量，见 `docs/deploy-password.md`。

## 宿主选择：注意 CPU 指令集

TSP 依赖 Polars，需要 **AVX/AVX2**。实测不满足的机型：

| 机型 | CPU | 结果 |
| --- | --- | --- |
| 群晖 DS920+ | Intel Celeron J4125 | ✗ `import polars` 直接 SIGILL（exit 132），`POLARS_SKIP_CPU_CHECK=1` 也无效 |

选宿主前先确认：

```bash
grep -o -m1 -E 'avx2?' /proc/cpuinfo   # Linux
sysctl -n machdep.cpu.features | tr ' ' '\n' | grep -i avx   # macOS
```

没输出就别在上面部署 TSP 本体。
