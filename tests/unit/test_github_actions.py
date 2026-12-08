import logging
import sys

import pytest

from tools.github_actions import (
    error_annotation,
    escape_data,
    log_to_run_page,
    workflow_commands_paused,
)


def test_a_multi_line_message_stays_one_command():
    assert escape_data("50% done\r\nnext") == "50%25 done%0D%0Anext"
    assert error_annotation("Can't deploy", "one\ntwo") == (
        "::error title=Can't deploy::one%0Atwo"
    )


def test_commands_resume_even_when_the_output_inside_fails(capsys):
    with pytest.raises(RuntimeError):
        with workflow_commands_paused():
            print("inside")
            raise RuntimeError
    start, inside, end = capsys.readouterr().out.splitlines()
    token = start.removeprefix("::stop-commands::")
    assert len(token) == 32 and inside == "inside" and end == f"::{token}::"


def test_each_pause_uses_a_new_token(capsys):
    for _ in range(2):
        with workflow_commands_paused():
            pass
    first, _, second, _ = capsys.readouterr().out.splitlines()
    assert first != second


def test_logs_go_to_stdout_with_the_printed_lines(monkeypatch):
    monkeypatch.setattr(logging.root, "handlers", [])
    monkeypatch.setattr(logging.root, "level", logging.root.level)
    log_to_run_page()
    [handler] = logging.root.handlers
    assert handler.stream is sys.stdout
