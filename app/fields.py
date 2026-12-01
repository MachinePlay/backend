"""String field types shared by the request models."""

import re
from typing import Annotated

from pydantic import AfterValidator, StringConstraints


def matching(pattern: str, error: str) -> AfterValidator:
    """Like `Field(pattern=...)`, but with a readable error (`{!r}` in it is the
    value) and run after `to_lower`, which pydantic applies after `pattern`."""
    regex = re.compile(pattern)

    def check(value: str) -> str:
        if not regex.fullmatch(value):
            raise ValueError(error.format(value))
        return value

    return AfterValidator(check)


def stripped(min_length: int = 0, max_length: int | None = None) -> StringConstraints:
    return StringConstraints(
        strip_whitespace=True, min_length=min_length, max_length=max_length
    )


Description = Annotated[str, stripped(max_length=500)]

# Seconds, e.g. "30+0.3" or "60".
TimeControl = Annotated[
    str,
    matching(
        r"\d+(\.\d+)?(\+\d+(\.\d+)?)?",
        "invalid time control {!r} (expected 'base+inc', like '30+0.3')",
    ),
]
