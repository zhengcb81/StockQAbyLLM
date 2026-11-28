"""Compose published StockQA Python commands before importing their implementations."""

from collections.abc import Callable
from importlib import import_module
from typing import cast

from src.utils.logger import native_cli_exit, observed_command, record_execution_failure


def run_public_command(module: str, entry_file: str) -> int:
    """Open the native lifecycle before a command's optional dependencies can fail."""

    @observed_command(entry_file=entry_file)
    def invoke() -> int:
        try:
            command = cast(Callable[[], int], import_module(module).main)
        except Exception as error:
            record_execution_failure(None, error, stage="cli.initialize")
            raise
        return command()

    return cast(int, native_cli_exit(invoke))
