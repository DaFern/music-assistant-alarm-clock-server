"""Test the reusable Autoplay source policy."""

from datetime import UTC, datetime
from unittest import TestCase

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


class TestSourceFilters(TestCase):
    """Check scoped, recurring, whole-source filters and restrained blending."""

    def test_disabled_or_unlisted(self) -> None:
        for settings, user in (({}, "alpha"), (SETTINGS, None), (SETTINGS, "other")):
            self.assertEqual(SourceFilters.from_settings(settings, user, SOURCES, NOW), SourceFilters())

    def test_local_boundaries(self) -> None:
        for month, day, hour, allowed in (
            (11, 4, 22, False), (11, 4, 23, True),
            (12, 30, 22, True), (12, 30, 23, False),
        ):
            utc = datetime(2026, month, day, hour, tzinfo=UTC)
            self.assertEqual(in_season(utc, "11-05", "12-30", "Europe/Paris"), allowed)

    def test_year_wrap(self) -> None:
        for month, day, allowed in ((12, 1, True), (1, 5, True), (1, 6, False), (8, 1, False)):
            utc = datetime(2027, month, day, tzinfo=UTC)
            self.assertEqual(in_season(utc, "12-01", "01-05", "UTC"), allowed)

    def test_invalid_season(self) -> None:
        for start, end, tz in (("02-30", "12-30", "UTC"), ("11-05", "12-30", "Not/Real")):
            self.assertFalse(in_season(NOW, start, end, tz))

    def test_source_matching(self) -> None:
        self.assertEqual(source_ids(" p1, Seasonal ", SOURCES), {"p1", "p3"})
        self.assertEqual(source_ids("Duplicate", {"one": "Duplicate", "two": "Duplicate"}), set())

    def test_source_precedence(self) -> None:
        policy = SourceFilters.from_settings(SETTINGS, "BETA", SOURCES, NOW)
        self.assertEqual(policy.kind(["p2", "p3"]), "excluded")
        self.assertEqual(policy.kind(["p3"]), "seasonal")
        self.assertEqual(policy.kind(["p1"]), "normal")
        june = datetime(2026, 6, 1, tzinfo=UTC)
        summer = SourceFilters.from_settings(SETTINGS, "beta", SOURCES, june)
        self.assertEqual(summer.kind(["p3"]), "excluded")

    def test_pacing_and_small_queue(self) -> None:
        policy = SourceFilters.from_settings(SETTINGS, "alpha", SOURCES, NOW)
        self.assertEqual(policy.blend([1, 2, 3, 4, 5, 6], [90, 91, 92]), [1, 2, 3, 90, 4, 5, 6, 91])
        self.assertEqual(policy.blend([1, 2], [90, 91]), [1, 2])
        self.assertEqual(policy.blend([], [90]), [])
