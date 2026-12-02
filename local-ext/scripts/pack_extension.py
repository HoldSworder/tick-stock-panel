#!/usr/bin/env python3
"""把后端扩展包打成上游导入中心认的 ZIP。

## 只打运行时需要的文件

上游 `ExtensionPackageStore.inspect` 有一条硬约束：**相同版本号内容不同就拒绝安装**。
而 `.md` 在上游 `SOURCE_SUFFIXES` 里（会被打进包）—— 这意味着如果 README 也进包，
改一个错字就得升版本号，否则装不上。

所以本脚本只打 `.py` / `.yaml`，文档留在仓库里自由编辑。

用法：

    backend/.venv/bin/python local-ext/scripts/pack_extension.py
"""

from __future__ import annotations

import sys
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
EXT_DIR = HERE.parent / "extensions" / "agent_bridge"
OUT = HERE.parent / "extensions" / "agent_bridge.zip"

# 运行时需要的后缀；刻意排除 .md（见模块 docstring）
PACK_SUFFIXES = {".py", ".yaml", ".yml"}


def main() -> int:
    manifest = EXT_DIR / "extension.yaml"
    if not manifest.exists():
        print(f"✗ 找不到 {manifest}", file=sys.stderr)
        return 2

    files = [
        path
        for path in sorted(EXT_DIR.rglob("*"))
        if path.is_file()
        and path.suffix in PACK_SUFFIXES
        and "__pycache__" not in path.parts
    ]
    with zipfile.ZipFile(OUT, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in files:
            archive.write(path, path.relative_to(EXT_DIR).as_posix())

    print(f"✓ {OUT.relative_to(HERE.parents[1])}（{OUT.stat().st_size} 字节，{len(files)} 个文件）")
    for path in files:
        print(f"    {path.relative_to(EXT_DIR).as_posix()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
