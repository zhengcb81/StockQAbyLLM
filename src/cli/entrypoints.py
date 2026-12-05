"""Installed commands whose execution lifecycle precedes runner imports."""

from src.command_app import run_public_command
from src.runner_entries import BASIC_RUNNER, LLM_RUNNER


def stockqa() -> int:
    return run_public_command("main", "main.py")


def stockqa_with_llm() -> int:
    return run_public_command("main_with_llm", "main_with_llm.py")


def stockqa_basic() -> int:
    return run_public_command(BASIC_RUNNER.module, "basic_runner.py")


def stockqa_llm() -> int:
    return run_public_command(LLM_RUNNER.module, "llm_runner.py")


def docs_serve() -> int:
    return run_public_command("mkdocs.__main__", "docs-serve", attr="serve_command")


def docs_build() -> int:
    return run_public_command("mkdocs.__main__", "docs-build", attr="build_command")
