"""String field types shared by the models."""

import re
from typing import Annotated, Any, Self

from machineplay.schemas import UciOption
from pydantic import AfterValidator, Field, GetCoreSchemaHandler, StringConstraints
from pydantic_core import CoreSchema, core_schema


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

TIME_CONTROL_RE = re.compile(
    r"(?P<base>[0-9]{1,5}(\.[0-9]{1,3})?)(\+(?P<inc>[0-9]{1,5}(\.[0-9]{1,3})?))?"
)


class TimeControl(str):
    """Seconds, e.g. "30+0.3" or "60". Stored and sent as the string it is."""

    base: float
    inc: float

    def __new__(cls, value: str) -> Self:
        match = TIME_CONTROL_RE.fullmatch(value)
        if match is None:
            raise ValueError(
                f"invalid time control {value!r} (expected 'base+inc', like '30+0.3')"
            )
        self = super().__new__(cls, value)
        self.base = float(match["base"])
        self.inc = float(match["inc"] or 0)
        return self

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source: Any, handler: GetCoreSchemaHandler
    ) -> CoreSchema:
        return core_schema.no_info_after_validator_function(
            cls, core_schema.str_schema()
        )


MIN_BASE_SECONDS = 1
MAX_BASE_SECONDS = 3600
MAX_INC_SECONDS = 60


def _check_bounds(tc: TimeControl) -> TimeControl:
    if not MIN_BASE_SECONDS <= tc.base <= MAX_BASE_SECONDS:
        raise ValueError(
            f"time control base must be {MIN_BASE_SECONDS}-{MAX_BASE_SECONDS} seconds"
        )
    if tc.inc > MAX_INC_SECONDS:
        raise ValueError(
            f"time control increment must be at most {MAX_INC_SECONDS} seconds"
        )
    return tc


# For new games only: bounds on the documents' own type would make tightening
# them break loading old games.
PlayableTimeControl = Annotated[TimeControl, AfterValidator(_check_bounds)]

# MiB one engine's container may hold, swap included. The runner's budget
# (`ENGINE_MEMORY_MB`) bounds what its games' engines hold together.
EngineMemory = Annotated[int, Field(ge=16, le=16384)]
DEFAULT_ENGINE_MEMORY_MB = 256


_OPTION_NAME_RE = re.compile(r"[^=\r\n]{1,200}")
_OPTION_VALUE_RE = re.compile(r"[^\r\n]{0,1000}")


def _check_option(option: UciOption) -> UciOption:
    """A line break would reach the engine as a command of its own, and fastchess
    splits `option.<name>=<value>` at the first `=`."""
    if not _OPTION_NAME_RE.fullmatch(option.name):
        raise ValueError(f"invalid UCI option name {option.name!r}")
    if not _OPTION_VALUE_RE.fullmatch(option.value):
        raise ValueError(
            f"invalid value {option.value!r} for UCI option {option.name!r}"
        )
    return option


UciOptions = Annotated[
    list[Annotated[UciOption, AfterValidator(_check_option)]], Field(max_length=200)
]
