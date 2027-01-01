import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Iterable, Optional

from lunardate import LunarDate


@dataclass(frozen=True)
class Holiday:
    id: str
    name: str
    month: int
    day: int
    lunar: bool = False
    day_offset: int = 0
    aliases: tuple[str, ...] = ()


HOLIDAYS: tuple[Holiday, ...] = (
    Holiday("new_year", "元旦", 1, 1, aliases=("new year", "yuandan")),
    Holiday(
        "new_years_eve",
        "除夕",
        1,
        1,
        lunar=True,
        day_offset=-1,
        aliases=("chuxi",),
    ),
    Holiday(
        "spring_festival",
        "春节",
        1,
        1,
        lunar=True,
        aliases=("chunjie", "chinese new year"),
    ),
    Holiday(
        "lantern_festival",
        "元宵节",
        1,
        15,
        lunar=True,
        aliases=("元宵", "yuanxiao"),
    ),
    Holiday(
        "valentines_day",
        "情人节",
        2,
        14,
        aliases=("valentine", "valentines day"),
    ),
    Holiday("womens_day", "妇女节", 3, 8, aliases=("womens day",)),
    Holiday("labor_day", "劳动节", 5, 1, aliases=("labour day", "五一")),
    Holiday("childrens_day", "儿童节", 6, 1, aliases=("childrens day", "六一")),
    Holiday(
        "dragon_boat_festival",
        "端午节",
        5,
        5,
        lunar=True,
        aliases=("端午", "duanwu"),
    ),
    Holiday(
        "qixi_festival",
        "七夕节",
        7,
        7,
        lunar=True,
        aliases=("七夕", "qixi"),
    ),
    Holiday("teachers_day", "教师节", 9, 10, aliases=("teachers day",)),
    Holiday(
        "mid_autumn_festival",
        "中秋节",
        8,
        15,
        lunar=True,
        aliases=("中秋", "zhongqiu"),
    ),
    Holiday("national_day", "国庆节", 10, 1, aliases=("国庆",)),
    Holiday(
        "double_ninth_festival",
        "重阳节",
        9,
        9,
        lunar=True,
        aliases=("重阳", "chongyang"),
    ),
    Holiday("christmas_eve", "平安夜", 12, 24, aliases=("christmas eve",)),
    Holiday("christmas", "圣诞节", 12, 25),
)

DEFAULT_HOLIDAY_IDS: tuple[str, ...] = (
    "new_year",
    "new_years_eve",
    "spring_festival",
    "lantern_festival",
    "labor_day",
    "dragon_boat_festival",
    "mid_autumn_festival",
    "national_day",
)


def _normalize_key(value: str) -> str:
    text = value.strip().lower().replace("’", "").replace("'", "")
    return re.sub(r"[\s-]+", "_", text)


_HOLIDAYS_BY_ALIAS: dict[str, Holiday] = {}
for _holiday in HOLIDAYS:
    for _alias in (_holiday.id, _holiday.name, *_holiday.aliases):
        _HOLIDAYS_BY_ALIAS[_normalize_key(_alias)] = _holiday


def resolve_holiday(value: str) -> Holiday:
    key = _normalize_key(str(value))
    if not key:
        raise ValueError("节日名称不能为空")
    holiday = _HOLIDAYS_BY_ALIAS.get(key)
    if holiday is None:
        names = "、".join(item.name for item in HOLIDAYS)
        raise ValueError(f"不支持的节日: {value!r}；可选: {names}")
    return holiday


def resolve_holidays(values: Iterable[str]) -> list[Holiday]:
    result: list[Holiday] = []
    seen: set[str] = set()
    for value in values:
        holiday = resolve_holiday(value)
        if holiday.id in seen:
            continue
        seen.add(holiday.id)
        result.append(holiday)
    if not result:
        raise ValueError("至少需要选择一个节日")
    return result


def parse_holiday_time(value: str) -> time:
    text = str(value).strip().replace("：", ":")
    match = re.fullmatch(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", text)
    if not match:
        raise ValueError(f"发送时间格式应为 HH:MM 或 HH:MM:SS: {value!r}")
    hour, minute, second = (
        int(match.group(1)),
        int(match.group(2)),
        int(match.group(3) or 0),
    )
    try:
        return time(hour, minute, second)
    except ValueError as exc:
        raise ValueError(f"发送时间无效: {value!r}") from exc


def normalize_holiday_time(value: str) -> str:
    parsed = parse_holiday_time(value)
    if parsed.second:
        return parsed.strftime("%H:%M:%S")
    return parsed.strftime("%H:%M")


def holiday_date(holiday: Holiday, year: int) -> date:
    if not holiday.lunar:
        return date(year, holiday.month, holiday.day)
    solar = LunarDate(year, holiday.month, holiday.day).to_solar_date()
    return solar + timedelta(days=holiday.day_offset)


def next_holiday(
    holidays: Iterable[Holiday], after: datetime, at: time
) -> Optional[tuple[datetime, Holiday]]:
    candidates: list[tuple[datetime, Holiday]] = []
    for holiday in holidays:
        for year in range(after.year - 1, after.year + 3):
            try:
                day = holiday_date(holiday, year)
            except ValueError:
                continue
            candidate = datetime.combine(day, at, tzinfo=after.tzinfo)
            if candidate > after:
                candidates.append((candidate, holiday))
    if not candidates:
        return None
    return min(candidates, key=lambda item: (item[0], item[1].id))
