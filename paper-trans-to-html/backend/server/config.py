"""安装级常量：路径、启动开关、解析后端枚举（不依赖任何运行时对象）。"""
from __future__ import annotations

from pathlib import Path

from ..envfile import env_value


BASE_DIR = Path(__file__).resolve().parent.parent.parent      # backend/server/config.py → 项目根
DATA_DIR = BASE_DIR / "data"
FRONTEND_DIR = BASE_DIR / "frontend"

# 未登录也能白助注册（默认开；`ALLOW_SIGNUP=0` 关闭）。本服务默认只绑 127.0.0.1，
# 若是要暴露到公网，请关掉它，改用“登录后在「账号」里新增”。
ALLOW_SIGNUP = (env_value("ALLOW_SIGNUP") or "1").strip().lower() not in (
    "0", "false", "no", "off")
MAX_ACCOUNTS = int(env_value("MAX_ACCOUNTS") or 50)   # 防白助注册无限拉账号

PARSER_BACKENDS = ("auto", "surya", "unlimited_ocr", "pymupdf")
