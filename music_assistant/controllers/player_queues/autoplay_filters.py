"""Opt-in source filters for background music Autoplay."""

from __future__ import annotations

from calendar import isleap
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from music_assistant.constants import CONF_PLAYER_QUEUES

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from music_assistant_models.auth import User
    from music_assistant_models.config_entries import ConfigValueType

    from music_assistant import MusicAssistant

CONF_AUTOPLAY_FILTERS_ENABLED = "autoplay_filters_enabled"
CONF_AUTOPLAY_FILTER_USERS = "autoplay_filter_users"
CONF_AUTOPLAY_EXCLUDED_SOURCES = "autoplay_excluded_sources"
CONF_AUTOPLAY_SEASONAL_SOURCES = "autoplay_seasonal_sources"
CONF_AUTOPLAY_SEASON_START = "autoplay_season_start"
CONF_AUTOPLAY_SEASON_END = "autoplay_season_end"
CONF_AUTOPLAY_SEASON_TIMEZONE = "autoplay_season_timezone"
CONF_AUTOPLAY_SEASON_DYNAMIC = "autoplay_season_dynamic"
CONF_AUTOPLAY_SEASON_INTERVAL = "autoplay_season_interval"
CONF_AUTOPLAY_SEASON_INTERVAL_START = "autoplay_season_interval_start"
CONF_AUTOPLAY_SEASON_INTERVAL_END = "autoplay_season_interval_end"
DEFAULT_SEASON_INTERVAL = 8
DEFAULT_SEASON_INTERVAL_START = 12
DEFAULT_SEASON_INTERVAL_END = 3
PROFILE_ROOT = "autoplay_profiles"
FILTER_DEFAULTS: dict[str, ConfigValueType] = {
    CONF_AUTOPLAY_FILTERS_ENABLED: False,
    CONF_AUTOPLAY_EXCLUDED_SOURCES: "",
    CONF_AUTOPLAY_SEASONAL_SOURCES: "",
    CONF_AUTOPLAY_SEASON_START: "",
    CONF_AUTOPLAY_SEASON_END: "",
    CONF_AUTOPLAY_SEASON_TIMEZONE: "UTC",
    CONF_AUTOPLAY_SEASON_DYNAMIC: False,
    CONF_AUTOPLAY_SEASON_INTERVAL: DEFAULT_SEASON_INTERVAL,
    CONF_AUTOPLAY_SEASON_INTERVAL_START: DEFAULT_SEASON_INTERVAL_START,
    CONF_AUTOPLAY_SEASON_INTERVAL_END: DEFAULT_SEASON_INTERVAL_END,
}


def autoplay_profile(mass: MusicAssistant, owner: User) -> dict[str, ConfigValueType]:
    """Read an independent profile, inheriting legacy rules only until the first edit."""
    profile = mass.config.get(f"{PROFILE_ROOT}/{owner.user_id}")
    if isinstance(profile, dict):
        return {**FILTER_DEFAULTS, **profile}
    get = mass.config.get_raw_core_config_value
    if owner.username.casefold() not in split_setting(
        get(CONF_PLAYER_QUEUES, CONF_AUTOPLAY_FILTER_USERS)
    ):
        return FILTER_DEFAULTS.copy()
    return {
        key: default if (value := get(CONF_PLAYER_QUEUES, key)) is None else value
        for key, default in FILTER_DEFAULTS.items()
    }


def split_setting(value: object) -> frozenset[str]:
    """Read comma-separated settings; whitespace and empty entries are ignored."""
    if not isinstance(value, str):
        return frozenset()
    return frozenset(part.strip().casefold() for part in value.split(",") if part.strip())


def source_ids(value: object, names: Mapping[str, str]) -> frozenset[str]:
    """Resolve stable IDs or unique source names, not a whole provider domain."""
    tokens = split_setting(value)
    counts = Counter(name.casefold() for name in names.values())
    ids = set(tokens) - {name.casefold() for name in names.values()}
    for instance, name in names.items():
        label = name.casefold()
        if instance.casefold() in tokens or (label in tokens and counts[label] == 1):
            ids.add(instance.casefold())
    return frozenset(ids)


def _month_day(value: object) -> tuple[int, int]:
    if not isinstance(value, str) or len(value) != 5 or value[2] != "-":
        raise ValueError("Use MM-DD")
    month, day = int(value[:2]), int(value[3:])
    date(2000, month, day)
    return month, day


def _season_progress(now: datetime, start: object, end: object, timezone: object) -> float | None:
    """Return progress across inclusive local dates, or None outside the season."""
    try:
        if not isinstance(timezone, str) or now.tzinfo is None:
            return None
        first, last = _month_day(start), _month_day(end)
        local = now.astimezone(ZoneInfo(timezone)).date()
    except ValueError, ZoneInfoNotFoundError:
        return None
    day = local.month, local.day
    wraps = first > last
    active = day >= first or day <= last if wraps else first <= day <= last
    if not active:
        return None
    start_year = local.year - int(wraps and day <= last)
    end_year = start_year + int(wraps)
    # Preserve month/day comparisons at a leap-day boundary in ordinary years.
    if first == (2, 29) and not isleap(start_year):
        first = (3, 1)
    if last == (2, 29) and not isleap(end_year):
        last = (2, 28)
    start_date = date(start_year, *first)
    span = (date(end_year, *last) - start_date).days
    return (local - start_date).days / span if span else 1.0


def in_season(now: datetime, start: object, end: object, timezone: object) -> bool:
    """Use recurring, inclusive calendar dates in the configured local timezone."""
    return _season_progress(now, start, end, timezone) is not None


def dynamic_intervals(settings: Mapping[str, object]) -> tuple[int, int] | None:
    """Return valid intervals for an increasing seasonal share."""
    start = settings.get(CONF_AUTOPLAY_SEASON_INTERVAL_START, DEFAULT_SEASON_INTERVAL_START)
    end = settings.get(CONF_AUTOPLAY_SEASON_INTERVAL_END, DEFAULT_SEASON_INTERVAL_END)
    if type(start) is int and type(end) is int and 2 <= end < start <= 25:
        return start, end
    return None


@dataclass(frozen=True, slots=True)
class SourceFilters:
    """A resolved set of source rules for the owner of a music queue."""

    excluded: frozenset[str] = frozenset()
    seasonal: frozenset[str] = frozenset()
    seasonal_now: bool = False
    interval: int = DEFAULT_SEASON_INTERVAL

    @classmethod
    def from_settings(
        cls,
        settings: Mapping[str, object],
        username: str | None,
        sources: Mapping[str, str],
        now: datetime,
    ) -> SourceFilters:
        """Keep existing behavior unless enabled for the identified queue owner."""
        if (
            settings.get(CONF_AUTOPLAY_FILTERS_ENABLED) is not True
            or not username
            or username.casefold() not in split_setting(settings.get(CONF_AUTOPLAY_FILTER_USERS))
        ):
            return cls()
        return cls.from_profile(settings, sources, now)

    @classmethod
    def from_profile(
        cls, settings: Mapping[str, object], sources: Mapping[str, str], now: datetime
    ) -> SourceFilters:
        """Resolve the rules already selected for one playback account."""
        if settings.get(CONF_AUTOPLAY_FILTERS_ENABLED) is not True:
            return cls()
        excluded = source_ids(settings.get(CONF_AUTOPLAY_EXCLUDED_SOURCES), sources)
        seasonal = source_ids(settings.get(CONF_AUTOPLAY_SEASONAL_SOURCES), sources) - excluded
        interval = settings.get(CONF_AUTOPLAY_SEASON_INTERVAL)
        interval = (
            interval if type(interval) is int and 2 <= interval <= 25 else DEFAULT_SEASON_INTERVAL
        )
        progress = _season_progress(
            now,
            settings.get(CONF_AUTOPLAY_SEASON_START),
            settings.get(CONF_AUTOPLAY_SEASON_END),
            settings.get(CONF_AUTOPLAY_SEASON_TIMEZONE),
        )
        if (
            progress is not None
            and settings.get(CONF_AUTOPLAY_SEASON_DYNAMIC) is True
            and (bounds := dynamic_intervals(settings))
        ):
            start, end = bounds
            interval = round(start + (end - start) * progress)
        return cls(excluded, seasonal, progress is not None, interval)

    def kind(self, sources: Iterable[str]) -> str:
        """Prioritize excluded mappings and restrict seasonal tracks to the paced pool."""
        matched = {source.casefold() for source in sources}
        if matched & self.excluded:
            return "excluded"
        if matched & self.seasonal:
            return "seasonal" if self.seasonal_now else "excluded"
        return "normal"

    def blend[T](self, normal: Sequence[T], seasonal: Sequence[T]) -> list[T]:
        """Insert at most one seasonal selection after each interval minus one regular tracks."""
        if not self.seasonal_now or not seasonal:
            return list(normal)
        output: list[T] = []
        queued = iter(seasonal)
        for index, track in enumerate(normal, 1):
            output.append(track)
            if index % (self.interval - 1) == 0:
                next_track = next(queued, None)
                if next_track is not None:
                    output.append(next_track)
        return output
