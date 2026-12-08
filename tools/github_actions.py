"""Workflow commands that put messages on a GitHub Actions run's page."""

from collections.abc import Generator
from contextlib import contextmanager
from uuid import uuid4


def escape_data(text: str) -> str:
    """Escape a workflow command's message, so a multi-line one stays one command"""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def error_annotation(title: str, message: str) -> str:
    return f"::error title={title}::{escape_data(message)}"


@contextmanager
def workflow_commands_paused() -> Generator[None]:
    """Print another program's output inside, so none of its lines runs as a workflow command"""
    token = uuid4().hex
    print(f"::stop-commands::{token}", flush=True)
    try:
        yield
    finally:
        print(f"::{token}::", flush=True)
