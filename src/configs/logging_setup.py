import logging
import os
from pathlib import Path
from logging.handlers import RotatingFileHandler
from typing import Optional, Union

from src.configs.app_config import BASE_DIR

DEFAULT_LOG_FILE = "logs/pan_relay.log"
DEFAULT_LOG_MAX_BYTES = 10 * 1024 * 1024  # 10MB
DEFAULT_LOG_BACKUP_COUNT = 5


def _resolve_log_level(level: Optional[Union[int, str]] = None) -> int:
    if isinstance(level, int):
        return level
    raw = str(level if level is not None else os.getenv("LOG_LEVEL", "INFO")).strip().upper()
    if raw.isdigit():
        return int(raw)
    resolved = getattr(logging, raw, None)
    return resolved if isinstance(resolved, int) else logging.INFO


def _resolve_int_env(env_name: str, default: int, minimum: int = 0) -> int:
    raw = os.getenv(env_name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return max(int(raw), minimum)
    except (TypeError, ValueError):
        return default


def setup_logging(
    log_file: Optional[str] = None,
    level: Optional[Union[int, str]] = None,
    max_bytes: Optional[int] = None,
    backup_count: Optional[int] = None,
):
    resolved_file = (log_file or os.getenv("LOG_FILE") or DEFAULT_LOG_FILE).strip()
    log_path = Path(resolved_file)
    if not log_path.is_absolute():
        log_path = Path(BASE_DIR) / log_path
    log_path.parent.mkdir(parents=True, exist_ok=True)

    resolved_level = _resolve_log_level(level)
    resolved_max_bytes = (
        max(int(max_bytes), 1024)
        if max_bytes is not None
        else _resolve_int_env("LOG_MAX_BYTES", DEFAULT_LOG_MAX_BYTES, minimum=1024)
    )
    resolved_backup_count = (
        max(int(backup_count), 0)
        if backup_count is not None
        else _resolve_int_env("LOG_BACKUP_COUNT", DEFAULT_LOG_BACKUP_COUNT, minimum=0)
    )

    logging.basicConfig(
        level=resolved_level,
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
        handlers=[
            RotatingFileHandler(
                str(log_path),
                maxBytes=resolved_max_bytes,
                backupCount=resolved_backup_count,
                encoding='utf-8'
            ),
            logging.StreamHandler()
        ],
        force=True  # 👈 Python 3.8+ 支持，确保配置总是生效
    )
