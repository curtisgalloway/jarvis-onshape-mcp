"""Errors raised while validating and compiling a build_part tree."""

from __future__ import annotations


class BuildError(ValueError):
    """A problem in the user's tree, located by node path.

    `path` looks like `parts.base/difference[1]/translate`: the part key,
    then each ancestor node's type (with `[i]` when the node was picked out
    of a list), then the offending node's own type.
    """

    def __init__(self, path: str, message: str):
        super().__init__(f"{path}: {message}")
        self.path = path
        self.message = message
