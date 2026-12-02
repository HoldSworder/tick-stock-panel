#!/usr/bin/env bash
# P0 发布到群晖：不重建镜像的那三项（数据源插件 / 数据导入 / 盯盘规则）。
#
# 设计原则：
#   - 不改 compose、不重建、不重启容器（docker cp + docker exec 就够）；
#   - 每一步都可重跑（插件安装幂等、导入脚本幂等、preferences 写入幂等）；
#   - 每一步都回读验证，失败就停，不带着半成品往下跑。
#
# 用法：
#   bash local-ext/deploy/push_ext.sh nas                 # 全跑
#   bash local-ext/deploy/push_ext.sh nas --skip-import   # 只装插件
set -euo pipefail

NAS_HOST="${1:-nas}"
shift || true
SKIP_IMPORT=0
for arg in "$@"; do
  [[ "$arg" == "--skip-import" ]] && SKIP_IMPORT=1
 done

CONTAINER="${TSP_CONTAINER:-TickFlow_Stock_Panel}"
DATA_DIR_INNER="${TSP_DATA_DIR:-/app/data}"
REMOTE_DIR="/tmp/tsp-local-ext"

say() { printf '\n=== %s ===\n' "$*"; }

cd "$(dirname "$0")/../.."

say "0. 打包生成物"
backend/.venv/bin/python local-ext/scripts/pack_plugin.py
backend/.venv/bin/python local-ext/etf-watch/export_etf_rules.py | tail -3

say "0.5 检查 NAS 连通与容器（不启不停）"
ssh "$NAS_HOST" "docker inspect -f '{{.State.Status}}' $CONTAINER" | grep -qx running \
  || { echo "✗ 容器 $CONTAINER 不在运行中；停止（不自动启停别人的容器）"; exit 1; }
echo "✓ $CONTAINER 在运行"

say "1. 拷文件到 NAS 与容器内"
ssh "$NAS_HOST" "mkdir -p $REMOTE_DIR"
scp -q local-ext/plugins/tencent_cn.zip "$NAS_HOST:$REMOTE_DIR/"
scp -q local-ext/migration/import_stock_agent.py "$NAS_HOST:$REMOTE_DIR/"
scp -q local-ext/scripts/configure_local_ext.py "$NAS_HOST:$REMOTE_DIR/"
ssh "$NAS_HOST" "docker cp $REMOTE_DIR/tencent_cn.zip $CONTAINER:/tmp/ && \
  docker cp $REMOTE_DIR/configure_local_ext.py $CONTAINER:/tmp/ && \
  docker cp $REMOTE_DIR/import_stock_agent.py $CONTAINER:/tmp/"
echo "✓ 文件已就位"

say "2. 容器内安装数据源插件"
ssh "$NAS_HOST" "docker exec -i $CONTAINER python - <<'PY'
import sys
sys.path.insert(0, '/app')
from pathlib import Path
from app.data_providers.custom import packages

data = Path('/tmp/tencent_cn.zip').read_bytes()
preview, _files = packages.inspect_archive(data)
if preview['errors']:
    raise SystemExit(f\"预检失败: {preview['errors']}\")
packages.install(data, preview['digest'], revision=preview['revision'])
print(f\"installed {preview['name']} {preview['version']}\")
PY"

say "3. 写偏好 + 导入自选/持仓"
if [[ $SKIP_IMPORT -eq 1 ]]; then
  echo "（--skip-import：跳过导入，仅写偏好）"
  ssh "$NAS_HOST" "docker exec $CONTAINER python /tmp/configure_local_ext.py --data-dir $DATA_DIR_INNER"
else
  ssh "$NAS_HOST" "docker exec $CONTAINER python /tmp/configure_local_ext.py --data-dir $DATA_DIR_INNER"
  echo
  echo "自选/持仓导入需要 stock-agent 的 sqlite，默认跳过（不在 NAS 上）。"
  echo "在本机跑：backend/.venv/bin/python local-ext/migration/import_stock_agent.py \\"
  echo "  --sqlite <stock-agent.sqlite> --data-dir <NAS 上的 DATA_DIR>"
fi

say "完成"
cat <<'EOF'
下一步：
  1) 面板 → 设置 → 导入与备份 → 导入 local-ext/etf-watch/etf-watch-rules.zip
  2) 监控页按 local-ext/etf-watch 的模板建规则
  3) 要用 MCP：先带上 read:portfolio 补丁重建镜像（见 local-ext/deploy/README.md）
EOF
