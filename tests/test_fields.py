import pytest
from pydantic import BaseModel

from app.fields import TimeControl


class _Model(BaseModel):
    tc: TimeControl


@pytest.mark.parametrize(
    ("raw", "base", "inc"), [("30+0.3", 30, 0.3), ("60", 60, 0), ("0.5+0", 0.5, 0)]
)
def test_time_control_parses_and_keeps_its_spelling(
    raw: str, base: float, inc: float
) -> None:
    tc = _Model.model_validate({"tc": raw}).tc
    assert (tc.base, tc.inc) == (base, inc)
    assert _Model(tc=tc).model_dump(mode="json") == {"tc": raw}


# Stored games outlive the limits on new ones.
def test_time_control_itself_is_unbounded() -> None:
    assert _Model.model_validate({"tc": "7200+90"}).tc.base == 7200
