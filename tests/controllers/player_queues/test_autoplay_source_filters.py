"""Test the reusable Autoplay source policy."""

from datetime import UTC, datetime

from music_assistant.controllers.player_queues.autoplay_filters import (
    SourceFilters,
    in_season,
    source_ids,
)

NOW = datetime(2026, 12, 4, tzinfo=UTC)
SOURCES = {"p1": "Regular", "p2": "Excluded", "p3": "Seasonal"}
SETTINGS = {
    "autoplay_filters_enabled": True,
    "autoplay_filter_users": "alpha, beta",
    "autoplay_excluded_sources": "Excluded",
    "autoplay_seasonal_sources": "Seasonal, Excluded",
    "autoplay_season_start": "11-05",
    "autoplay_season_end": "12-30",
    "autoplay_season_timezone": "Europe/Paris",
    "autoplay_season_interval": 4,
}


def test_disabled_or_unlisted() -> None:
    """Keep default behavior for disabled, unknown and unlisted queue owners."""
    for settings, user in (({}, "alpha"), (SETTINGS, None), (SETTINGS, "other")):
        assert SourceFilters.from_settings(settings, user, SOURCES, NOW) == SourceFilters()


def test_local_boundaries() -> None:
    """Use inclusive local calendar boundaries rather than UTC dates."""
    for month, day, hour, allowed in (
        (11, 4, 22, False),
        (11, 4, 23, True),
        (12, 30, 22, True),
        (12, 30, 23, False),
    ):
        utc = datetime(2026, month, day, hour, tzinfo=UTC)
        assert in_season(utc, "11-05", "12-30", "Europe/Paris") == allowed


def test_year_wrap() -> None:
    """Keep recurring seasons valid across New Year."""
    for month, day, allowed in ((12, 1, True), (1, 5, True), (1, 6, False), (8, 1, False)):
        utc = datetime(2027, month, day, tzinfo=UTC)
        assert in_season(utc, "12-01", "01-05", "UTC") == allowed


def test_dynamic_spacing_is_opt_in_and_uses_local_days() -> None:
    """Check the advertised progression and actual insertion slots."""
    settings = {**SETTINGS, "autoplay_season_dynamic": True}
    for month, day, interval in ((11, 5, 12), (11, 23, 9), (12, 12, 6), (12, 30, 3)):
        now = datetime(2026, month, day, tzinfo=UTC)
        policy = SourceFilters.from_profile(settings, SOURCES, now)
        assert policy.interval == interval
        assert policy.blend(list(range(12)), [99]).index(99) == interval - 1
        assert SourceFilters.from_profile(SETTINGS, SOURCES, now).interval == 4
    first = datetime(2026, 11, 4, 23, tzinfo=UTC)
    assert SourceFilters.from_profile(settings, SOURCES, first).interval == 12
    after = datetime(2026, 12, 30, 23, tzinfo=UTC)
    assert SourceFilters.from_profile(settings, SOURCES, after).kind(["p3"]) == "excluded"


def test_custom_intervals_wrap_and_leap_days() -> None:
    """Count actual calendar days across New Year and February."""
    settings = {
        **SETTINGS,
        "autoplay_season_dynamic": True,
        "autoplay_season_interval_start": 10,
        "autoplay_season_interval_end": 2,
    }
    for first, last, today, expected in (
        ("12-30", "01-03", "2026-12-30", 10),
        ("12-30", "01-03", "2027-01-01", 6),
        ("12-30", "01-03", "2027-01-03", 2),
        ("02-28", "03-01", "2028-02-29", 6),
        ("02-29", "03-03", "2027-03-01", 10),
        ("02-01", "02-29", "2027-02-28", 2),
        ("12-25", "12-25", "2026-12-25", 2),
    ):
        now = datetime.fromisoformat(today + "T12:00:00+00:00")
        profile = {**settings, "autoplay_season_start": first, "autoplay_season_end": last}
        assert SourceFilters.from_profile(profile, SOURCES, now).interval == expected


def test_invalid_season() -> None:
    """Exclude seasonal sources for invalid dates or timezones."""
    for start, end, tz in (("02-30", "12-30", "UTC"), ("11-05", "12-30", "Not/Real")):
        assert not in_season(NOW, start, end, tz)


def test_source_matching() -> None:
    """Resolve source IDs and unique names without guessing duplicate names."""
    assert source_ids(" p1, Seasonal ", SOURCES) == {"p1", "p3"}
    assert source_ids("Duplicate", {"one": "Duplicate", "two": "Duplicate"}) == set()


def test_source_precedence() -> None:
    """Apply exclusions before seasonal eligibility and restrict out-of-season tracks."""
    policy = SourceFilters.from_settings(SETTINGS, "BETA", SOURCES, NOW)
    assert policy.kind(["p2", "p3"]) == "excluded"
    assert policy.kind(["p3"]) == "seasonal"
    assert policy.kind(["p1"]) == "normal"
    june = datetime(2026, 6, 1, tzinfo=UTC)
    summer = SourceFilters.from_settings(SETTINGS, "beta", SOURCES, june)
    assert summer.kind(["p3"]) == "excluded"


def test_pacing_and_small_queue() -> None:
    """Limit seasonal density without allowing it to take over small queues."""
    policy = SourceFilters.from_settings(SETTINGS, "alpha", SOURCES, NOW)
    assert policy.blend([1, 2, 3, 4, 5, 6], [90, 91, 92]) == [1, 2, 3, 90, 4, 5, 6, 91]
    assert policy.blend([1, 2], [90, 91]) == [1, 2]
    assert policy.blend([], [90]) == []
