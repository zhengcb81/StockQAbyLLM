"""Compose published StockQA Python commands before importing their implementations."""

from collections.abc import Callable
from importlib import import_module
from typing import cast

from src.utils.logger import cli_bootstrap, record_execution_failure


def run_public_command(module: str, entry_file: str, *, attr: str = "main") -> int:
    """Open the native lifecycle before a command's optional dependencies can fail."""

    def invoke() -> int:
        try:
            command = cast(Callable[[], int | None], getattr(import_module(module), attr))
        except Exception as error:
            record_execution_failure(None, error, stage="cli.initialize")
            raise
        result = command()
        return 0 if result is None else int(result)

    return cli_bootstrap(invoke, entry_file=entry_file)
