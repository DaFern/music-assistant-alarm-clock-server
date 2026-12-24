"""Opt-in source filters for background music Autoplay."""

from __future__ import annotations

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
CONF_AUTOPLAY_SEASON_INTERVAL = "autoplay_season_interval"
DEFAULT_SEASON_INTERVAL = 8
PROFILE_ROOT = "autoplay_profiles"
FILTER_DEFAULTS: dict[str, ConfigValueType] = {
    CONF_AUTOPLAY_FILTERS_ENABLED: False,
    CONF_AUTOPLAY_EXCLUDED_SOURCES: "",
    CONF_AUTOPLAY_SEASONAL_SOURCES: "",
    CONF_AUTOPLAY_SEASON_START: "",
    CONF_AUTOPLAY_SEASON_END: "",
    CONF_AUTOPLAY_SEASON_TIMEZONE: "UTC",
    CONF_AUTOPLAY_SEASON_INTERVAL: DEFAULT_SEASON_INTERVAL,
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


def in_season(now: datetime, start: object, end: object, timezone: object) -> bool:
    """Use recurring, inclusive calendar dates in the configured local timezone."""
    try:
        if not isinstance(timezone, str) or now.tzinfo is None:
            return False
        first, last = _month_day(start), _month_day(end)
        local = now.astimezone(ZoneInfo(timezone))
    except ValueError, ZoneInfoNotFoundError:
        return False
    day = local.month, local.day
    return first <= day <= last if first <= last else day >= first or day <= last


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
        return cls(
            excluded,
            seasonal,
            in_season(
                now,
                settings.get(CONF_AUTOPLAY_SEASON_START),
                settings.get(CONF_AUTOPLAY_SEASON_END),
                settings.get(CONF_AUTOPLAY_SEASON_TIMEZONE),
            ),
            interval,
        )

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
