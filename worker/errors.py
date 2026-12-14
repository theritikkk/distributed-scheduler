"""Task failures that retrying cannot fix."""


class CommandRejected(Exception):
    """The payload can never run as given, so the worker does not retry it."""

    reason = "command_rejected"
