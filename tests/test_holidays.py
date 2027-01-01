import logging
from datetime import date, datetime, time, timezone

import pytest
from pydantic import ValidationError

from tg_signer.automation.models import RuleStateStore
from tg_signer.config import HolidayTriggerParams
from tg_signer.holidays import (
    holiday_date,
    next_holiday,
    normalize_holiday_time,
    resolve_holiday,
    resolve_holidays,
)


def test_resolve_holiday_accepts_name_id_and_alias():
    assert resolve_holiday("春节").id == "spring_festival"
    assert resolve_holiday("spring_festival").name == "春节"
    assert resolve_holiday("Chinese New Year").id == "spring_festival"
    assert resolve_holiday("除夕").id == "new_years_eve"


def test_holiday_date_known_lunar_dates():
    assert holiday_date(resolve_holiday("春节"), 2025) == date(2025, 1, 29)
    assert holiday_date(resolve_holiday("春节"), 2026) == date(2026, 2, 17)
    assert holiday_date(resolve_holiday("除夕"), 2026) == date(2026, 2, 16)
    assert holiday_date(resolve_holiday("端午节"), 2026) == date(2026, 6, 19)
    assert holiday_date(resolve_holiday("中秋节"), 2026) == date(2026, 9, 25)


def test_next_holiday_rolls_to_next_year():
    holiday = resolve_holiday("春节")
    after = datetime(2026, 2, 17, 10, 0, tzinfo=timezone.utc)
    assert next_holiday([holiday], after, time(9, 0)) == (
        datetime(2027, 2, 6, 9, 0, tzinfo=timezone.utc),
        holiday,
    )


def test_next_holiday_uses_selected_holidays():
    holidays = resolve_holidays(["国庆节", "中秋节"])
    after = datetime(2026, 9, 1, 0, 0, tzinfo=timezone.utc)
    result = next_holiday(holidays, after, time(8, 30))
    assert result is not None
    assert result[1].id == "mid_autumn_festival"
    assert result[0] == datetime(2026, 9, 25, 8, 30, tzinfo=timezone.utc)


def test_holiday_params_normalizes_values():
    params = HolidayTriggerParams(
        holidays=["春节", "春节", "mid_autumn_festival"], time="9:05"
    )
    assert params.holidays == ["spring_festival", "mid_autumn_festival"]
    assert params.time == "09:05"
    assert normalize_holiday_time("09:05:30") == "09:05:30"


def test_holiday_params_rejects_empty_and_unknown():
    with pytest.raises(ValidationError):
        HolidayTriggerParams(holidays=[])
    with pytest.raises(ValidationError):
        HolidayTriggerParams(holidays=["不存在的节日"])
    with pytest.raises(ValidationError):
        HolidayTriggerParams(time="25:00")


def test_holiday_schedule_sync_only_clears_when_timing_changes(tmp_path):
    store = RuleStateStore(tmp_path / "state.json", logging.getLogger("test"))
    pending = datetime(2026, 2, 17, 9, 0, tzinfo=timezone.utc)
    params = HolidayTriggerParams(
        chat_id=-1001, holidays=["spring_festival"], time="09:00"
    )
    store.sync_holiday_schedule("r", "h", params)
    store.set_trigger_next_run("r", "h", pending)

    store.sync_holiday_schedule(
        "r",
        "h",
        HolidayTriggerParams(chat_id=-1001, holidays=["spring_festival"], time="09:00"),
    )
    assert store.get_trigger_next_run("r", "h") == pending

    store.sync_holiday_schedule(
        "r",
        "h",
        HolidayTriggerParams(
            chat_id=-1001, holidays=["mid_autumn_festival"], time="09:00"
        ),
    )
    assert store.get_trigger_next_run("r", "h") is None
