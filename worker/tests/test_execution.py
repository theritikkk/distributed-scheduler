import pytest

from main import (
    CommandRejected,
    _max_retries,
    _truncate_output,
    command_argv,
    execute_task,
    is_command_allowed,
)


def test_execute_task_returns_combined_output() -> None:
    output, error = execute_task('{"command": "printf hello"}')

    assert output == "hello"
    assert error is None


def test_execute_task_rejects_missing_command() -> None:
    output, error = execute_task('{"not_command": "true"}')

    assert output == ""
    assert isinstance(error, CommandRejected)


def test_execute_task_runs_argv_without_splitting_arguments() -> None:
    output, error = execute_task('{"argv": ["printf", "%s|", "two words"]}')

    assert error is None
    assert output == "two words|"


def test_command_string_is_split_on_whitespace_without_a_shell() -> None:
    assert command_argv('{"command": "  echo a   b "}') == ["echo", "a", "b"]
    output, error = execute_task('{"command": "echo $HOME | wc"}')
    assert error is None
    assert output == "$HOME | wc\n"


@pytest.mark.parametrize(
    "payload",
    [
        "not json",
        "[]",
        '{"command": ""}',
        '{"command": 5}',
        '{"argv": []}',
        '{"argv": "echo hi"}',
        '{"argv": ["echo", 3]}',
        '{"argv": [""]}',
    ],
)
def test_invalid_payloads_are_rejected(payload: str) -> None:
    with pytest.raises(CommandRejected):
        command_argv(payload)


def test_allowlist_matches_the_first_argument_exactly() -> None:
    allow = ("echo", "/usr/bin/printf")

    assert command_argv('{"command": "echo hi"}', allow) == ["echo", "hi"]
    assert command_argv('{"argv": ["/usr/bin/printf", "x"]}', allow) == [
        "/usr/bin/printf",
        "x",
    ]
    for blocked in (
        '{"command": "/tmp/evil/echo hi"}',
        '{"command": "printf x"}',
        '{"argv": ["rm", "-rf", "/"]}',
    ):
        with pytest.raises(CommandRejected, match="COMMAND_ALLOWLIST"):
            command_argv(blocked, allow)


def test_empty_allowlist_allows_everything() -> None:
    assert is_command_allowed("anything", ())


def test_max_retries_uses_message_then_default() -> None:
    assert _max_retries({"maxRetries": 7}) == 7
    assert _max_retries({}) == 3
    assert _max_retries({"maxRetries": "not-a-number"}) == 3


def test_truncate_output_caps_large_results() -> None:
    output = _truncate_output("x" * 2_000, limit=1_024)

    assert output.startswith("x" * 1_024)
    assert "output truncated" in output
    assert len(output) < 2_000
