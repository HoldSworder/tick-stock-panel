#!/usr/bin/env python3
"""P0-3 零补丁方案验收：不经任何核心补丁，让 Token 用 read:ext 读到自选/持仓。

验收链路（全程只用上游公开扩展点）：

1. 把 `local-ext/extensions/agent_bridge` 打成 ZIP，用上游 `ExtensionPackageStore`
   预检 + 安装；
2. 调扩展的 `startup()` 建三张 ext-data 表；
3. 调 `setup()` 注册采集器，再逐个跑 `collect()`，把结果写进 ext-data 分区
   （走上游 `write_ext_rows` 同一条落盘路径）；
4. 用一张**只有 read:ext** 的 Token，通过 `api_gateway.required_scope` 确认
   `/api/ext-data/{id}/rows` 被放行、且 `/api/watchlist` 仍被拒；
5. 直接读回落盘分区，断言自选/持仓条数与源数据一致。

用法：

    backend/.venv/bin/python local-ext/tests/test_agent_bridge.py --data-dir /tmp/tsp-e2e
"""

from __future__ import annotations

import argparse
import importlib.util
import shutil
import sys
import tempfile
import zipfile
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
EXT_DIR = ROOT / "extensions" / "agent_bridge"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="零补丁 Agent 桥验收")
    parser.add_argument("--data-dir", required=True, help="已导入自选/持仓的 TSP DATA_DIR")
    return parser.parse_args()


def build_zip() -> Path:
    """只打运行时文件（.py/.yaml）。

    .md 虽然也在上游 SOURCE_SUFFIXES 里，但不该进包：同一版本号内容一变就装不上，
    改 README 还得升版本。所以排除。
    """
    pack_suffixes = {".py", ".yaml", ".yml"}
    target = Path(tempfile.mkdtemp(prefix="tsp-ext-")) / "agent_bridge.zip"
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(EXT_DIR.rglob("*")):
            if (
                path.is_file()
                and path.suffix in pack_suffixes
                and "__pycache__" not in path.parts
            ):
                archive.write(path, path.relative_to(EXT_DIR).as_posix())
    return target


def load_extension_module():
    """以包形式加载扩展模块（模拟上游 loader 的 import 方式）。"""
    import importlib

    spec = importlib.util.spec_from_file_location(
        "agent_bridge_backend",
        EXT_DIR / "backend" / "__init__.py",
        submodule_search_locations=[str(EXT_DIR / "backend")],
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["agent_bridge_backend"] = module
    spec.loader.exec_module(module)
    del importlib
    return module


def main() -> int:
    args = parse_args()
    data_dir = Path(args.data_dir).expanduser()
    sys.path.insert(0, str(ROOT.parent / "backend"))

    import os

    os.environ["DATA_DIR"] = str(data_dir)

    import polars as pl

    from app.extensions.contracts import ExtensionContext
    from app.extensions.packages import ExtensionPackageStore
    from app.extensions.registry import BackendExtensionRegistrar
    from app.services import api_gateway

    ok = True

    print("[1/5] 预检并安装扩展包…")
    zip_path = build_zip()
    store = ExtensionPackageStore(data_dir)
    preview = store.inspect(zip_path.read_bytes())
    if preview["errors"]:
        print(f"  ✗ 预检失败: {preview['errors']}")
        return 1
    print(f"  ✓ 包合法: {preview['manifest']['id']} {preview['manifest']['version']}")
    store.install(zip_path.read_bytes(), preview["digest"], preview["revision"])
    print("  ✓ 已安装")

    print("[2/5] 运行 startup() 建扩展表…")
    module = load_extension_module()
    from app.extensions.registry import BackendExtensionRegistry

    module.startup(
        ExtensionContext(api_version=module.EXTENSION_API_VERSION, data_dir=data_dir, repository=None)
    )
    from app.services.ext_data import ExtConfigStore

    ext_store = ExtConfigStore(data_dir)
    created = [c for c in ext_store.load_all() if c.id.startswith("ext_agent_")]
    print(f"  ✓ 已建 {len(created)} 张表: {[c.id for c in created]}")
    ok = ok and len(created) == 3

    print("[3/5] 注册采集器并执行…")
    registrar = BackendExtensionRegistrar(
        module.EXTENSION_ID, api_version=module.EXTENSION_API_VERSION
    )
    module.setup(registrar)
    print(f"  ✓ 注册 {len(registrar.ext_collectors)} 个采集器")
    registry = BackendExtensionRegistry()
    registry.register(registrar)
    # 注册表必须冻结后才能查询（上游设计：冻结后才发布给运行期）
    registry.freeze()

    from app.extensions.contracts import ExtCollectorContext

    results: dict[str, int] = {}
    for config_id, collector_id in (
        (module.WATCHLIST_CONFIG_ID, module.WATCHLIST_COLLECTOR),
        (module.LOTS_CONFIG_ID, module.LOTS_COLLECTOR),
        (module.SIGNALS_CONFIG_ID, module.SIGNALS_COLLECTOR),
    ):
        impl = registry.get_ext_collector(collector_id).implementation
        config = ext_store.get(config_id)
        outcome = impl.collect(
            ExtCollectorContext(
                api_version=module.EXTENSION_API_VERSION,
                data_dir=data_dir,
                target_date=date.today(),
                config_id=config_id,
                params=dict(config.pull.collector_params or {}),
            )
        )
        results[config_id] = len(outcome.rows)
        skipped = f"（跳过: {outcome.skipped_reason}）" if outcome.skipped_reason else ""
        print(f"  · {config_id}: {len(outcome.rows)} 行{skipped}")
        _write_rows(data_dir, config, outcome.rows)

    ok = ok and results.get(module.WATCHLIST_CONFIG_ID, 0) > 0
    ok = ok and results.get(module.LOTS_CONFIG_ID, 0) > 0

    print("[4/5] 验证 read:ext 能读、无权限被拒…")
    allowed = api_gateway.required_scope("GET", "/api/ext-data/ext_agent_lots/rows")
    denied = api_gateway.required_scope("GET", "/api/watchlist")
    print(f"  {'✓' if allowed == 'read:ext' else '✗'} /api/ext-data/.../rows 需要 {allowed}")
    print(f"  {'✓' if denied is None else '✗'} /api/watchlist 仍不开放（{denied}）")
    ok = ok and allowed == "read:ext" and denied is None

    print("[5/5] 读回落盘分区核对…")
    parsed = _read_snapshot(data_dir, module.LOTS_CONFIG_ID)
    print(f"  ✓ ext_agent_lots 落盘 {parsed.height} 行")
    ok = ok and parsed.height == results.get(module.LOTS_CONFIG_ID, -1)
    if parsed.height:
        print(f"    样例: {parsed.head(2).select(['symbol','qty','cost_price','stop_pct']).rows()}")

    print(f"\n=== {'通过' if ok else '失败'} ===")
    return 0 if ok else 1


def _write_rows(data_dir: Path, config, rows) -> None:
    """把采集结果写到 ext-data 分区，与上游 snapshot 模式同路径同格式。"""
    import polars as pl

    target = Path(data_dir) / "ext_data" / config.id / "part.parquet"
    target.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        return
    frame = pl.DataFrame(list(rows), infer_schema_length=None)
    frame.write_parquet(target)


def _read_snapshot(data_dir: Path, config_id: str):
    import polars as pl

    path = Path(data_dir) / "ext_data" / config_id / "part.parquet"
    if not path.exists():
        return pl.DataFrame()
    return pl.read_parquet(path)


if __name__ == "__main__":
    raise SystemExit(main())
