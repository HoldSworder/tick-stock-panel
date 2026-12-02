# local-ext 部署（群晖 DS920+）

把 P0 的四项送到 NAS 上跑。前提：NAS 已部署官方镜像，容器名如 `tick-stock-panel`。

## 一键发布（无核心补丁时）

P0-1 / P0-2 / P0-4 都是**数据 + 配置 + 脚本**，不动代码，所以不需要重建镜像：

```bash
bash local-ext/deploy/push_ext.sh nas
```

它会做三件事：

1. 把 `tencent_cn.zip`、`etf-watch-rules.zip`、迁移脚本拷到 NAS；
2. 在容器内装插件、导入自选/持仓、写偏好；
3. 回读校验并打印结果。

## 核心补丁（P0-3）需要重建镜像

`read:portfolio` 这个 scope 是核心补丁（`api_tokens.py` + `api_gateway.py`），
镜像里没有。两条路：

**A. 用宿主机的 Python 直接跑（推荐先验证）**

```bash
bash local-ext/deploy/run_on_nas.sh nas
```

直接在 NAS 宿主上跑未打包的代码，不碰现有容器。

**B. 重建镜像（要正式长期跑就用这个）**

```bash
bash local-ext/deploy/build_image.sh nas
```

arm64/amd64 交叉构建 → `docker save | ssh nas docker load`，不推 registry。

## 硬约束

- **不停、不删任何现有容器**（包括 stock-agent 的 sidecar）。本脚本只做 `docker cp`
  与容器内命令，不改 compose。
- 端口冲突就换端口，不改别人的映射。
- 口令不入仓：统一走 `AUTH_PASSWORD` 环境变量，见 `docs/deploy-password.md`。
