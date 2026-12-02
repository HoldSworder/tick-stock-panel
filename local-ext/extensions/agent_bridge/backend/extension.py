"""入口模块：按 extension.yaml 的 `backend: backend.extension` 指向。"""

from backend import EXTENSION_ID, EXTENSION_API_VERSION, setup, startup

__all__ = ["EXTENSION_ID", "EXTENSION_API_VERSION", "setup", "startup"]
