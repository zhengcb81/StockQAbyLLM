#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""控制台进度报告器。

实现 ProgressReporter 接口，将进度输出到控制台。
"""

from src.config.settings import DISPLAY_LINE_WIDTH
from src.interfaces.progress_reporter import ProgressReporter


def _safe_print(*args, **kwargs) -> None:
    """Write console progress without ever crashing headless/pipe-closed runs."""
    try:
        print(*args, **kwargs)
    except OSError:
        pass


class ConsoleReporter(ProgressReporter):
    """控制台进度报告器实现。"""

    def start_batch(self, total_count: int, message: str = "") -> None:
        _safe_print(f"\n{'=' * DISPLAY_LINE_WIDTH}")
        if message:
            _safe_print(message)
        else:
            _safe_print(f"开始处理 {total_count} 个任务...")
        _safe_print(f"{'=' * DISPLAY_LINE_WIDTH}\n")

    def update_progress(self, current_idx: int, total_count: int, message: str = "") -> None:
        progress_pct = (current_idx) / total_count * 100
        _safe_print(
            f"\r[{current_idx}/{total_count}] 进度: {progress_pct:.1f}% - {message}",
            end="",
            flush=True,
        )

    def finish_batch(self, message: str = "") -> None:
        _safe_print(f"\n\n{'=' * DISPLAY_LINE_WIDTH}")
        if message:
            _safe_print(message)
        else:
            _safe_print("处理完成！")
        _safe_print(f"{'=' * DISPLAY_LINE_WIDTH}\n")

    def log_message(self, message: str, level: str = "info") -> None:
        # 记录消息，确保不破坏进度条
        _safe_print(f"\n[{level.upper()}] {message}")
