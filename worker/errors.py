"""Task failures that retrying cannot fix."""


class CommandRejected(Exception):
    """The payload can never run as given, so the worker does not retry it."""

    reason = "command_rejected"


class HttpRejected(CommandRejected):
    """An HTTP task failed in a way a retry cannot fix (4xx, redirect, blocked host)."""

    reason = "http_rejected"
