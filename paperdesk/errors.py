"""The one exception whose text is meant for the user."""
from __future__ import annotations


class ActionError(ValueError):
    """Something the user asked for cannot be done. The message says what happened and what to do about it.

    The web app shows it as a toast and the command line prints it, so it must never contain a token or a password.
    """


class RecordError(ActionError):
    """A paper's file cannot be used. `file` is its name in the data folder, `problems` says what is wrong with it."""

    def __init__(self, file: str, problems: list[str]):
        self.file = file
        self.problems = problems
        super().__init__(f"{file} cannot be read: {'; '.join(problems)}")
