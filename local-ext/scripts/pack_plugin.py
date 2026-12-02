#!/usr/bin/env python3
"""把关卡插件打成上游导入中心认的 ZIP。

上游契约（`docs/external-data-source-packages.md`）：包根目录直接是 `plugin.yaml`，
不带外层文件夹。本脚本只是把 `local-ext/plugins/tencent_cn/` 压成那个形状，
不自己另定格式。

用法：

    backend/.venv/bin/python local-ext/scripts/pack_plugin.py
"""

from __future__ import annotations

import sys
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLUGIN_DIR = HERE.parent / "plugins" / "tencent_cn"
OUT = HERE.parent / "plugins" / "tencent_cn.zip"


def main() -> int:
    if not (PLUGIN_DIR / "plugin.yaml").exists():
        print(f"✗ 找不到 {PLUGIN_DIR / 'plugin.yaml'}", file=sys.stderr)
        return 2

    files = [
        path
        for path in sorted(PLUGIN_DIR.rglob("*"))
        if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc"
    ]
    with zipfile.ZipFile(OUT, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in files:
            archive.write(path, path.relative_to(PLUGIN_DIR).as_posix())

    print(f"✓ {OUT.relative_to(HERE.parents[1])}（{OUT.stat().st_size} 字节，{len(files)} 个文件）")
    for path in files:
        print(f"    {path.relative_to(PLUGIN_DIR).as_posix()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
