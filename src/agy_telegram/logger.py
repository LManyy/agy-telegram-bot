"""agy-telegram-bot 统一日志配置：完整运行日志写入 bot.log，终端仅输出错误与警告。"""

from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOGGER_NAME = "agy_telegram"
_LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"


def setup_logging(log_path: Path, level: int = logging.INFO) -> logging.Logger:
    """初始化全局日志：文件记录 INFO+ 全量日志，stderr 仅输出 WARNING+ 错误。"""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    root_logger = logging.getLogger(LOGGER_NAME)
    root_logger.setLevel(level)
    root_logger.propagate = False

    for handler in list(root_logger.handlers):
        root_logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass

    formatter = logging.Formatter(_LOG_FORMAT, datefmt="%Y-%m-%d %H:%M:%S")

    file_handler = RotatingFileHandler(
        log_path,
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setLevel(level)
    file_handler.setFormatter(formatter)
    root_logger.addHandler(file_handler)

    console_handler = logging.StreamHandler(sys.stderr)
    console_handler.setLevel(logging.WARNING)
    console_handler.setFormatter(formatter)
    root_logger.addHandler(console_handler)

    return root_logger


def get_logger(module_name: str = "") -> logging.Logger:
    """获取子模块 logger。"""
    if not module_name:
        return logging.getLogger(LOGGER_NAME)
    short = module_name.rsplit(".", 1)[-1]
    if short == LOGGER_NAME:
        return logging.getLogger(LOGGER_NAME)
    return logging.getLogger(f"{LOGGER_NAME}.{short}")
