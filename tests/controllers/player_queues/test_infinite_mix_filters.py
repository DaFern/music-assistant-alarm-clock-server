"""Exercise generated Infinite Mix leaves through queue entry, refill and recovery."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
from music_assistant_models.auth import User
from music_assistant_models.enums import QueueOption
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import Playlist, ProviderMapping, Track

from music_assistant.controllers.music.recency import RecencySnapshot
from music_assistant.controllers.player_queues.autoplay import Autoplay
from music_assistant.controllers.player_queues.managed_pool import ManagedPool
from music_assistant.controllers.player_queues.state import PlayerQueueData
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_current_user,
    user_auth_context,
)
from music_assistant.providers.builtin.constants import INFINITE_MIX, INFINITE_MIX_FAVORITES

from .test_autoplay_source_filters import SETTINGS, SOURCES
from .test_dynamic_start_during_rate_limit import _set_up_queue
from .test_play_media_access import _track
from .test_play_next_on_dynamic_queue import NOW, _controller, _ids

OWNER = User(user_id="one", username="alpha", role="user")
VIEWER = User(user_id="two", username="other", role="user")
CLOCK = "music_assistant.controllers.player_queues.autoplay.utc"


def _playlist(item_id: str, *, dynamic: bool = True) -> Playlist:
    return Playlist(
        item_id=item_id,
        provider="builtin",
        name=item_id,
        is_dynamic=dynamic,
        provider_mappings={
            ProviderMapping(item_id=item_id, provider_domain="builtin", provider_instance="builtin")
        },
    )


def _rig(tracks: list[Track], *, recent: bool = False) -> Any:
    """Use real pool allocation, owner resolution, queue mutation and source settings."""
    history = {("library", t.item_id): NOW - 10 for t in tracks} if recent else {}
    ctrl: Any = _controller(RecencySnapshot(now=NOW, song_ts=history))
    ctrl._autoplay = Autoplay(ctrl)
    ctrl._chapters = Mock()
    ctrl._cleanup_queue_audio_data = AsyncMock()
    ctrl.get_tracks_for_playback = AsyncMock(side_effect=lambda item: [item])
    _set_up_queue(ctrl, None)
    ctrl.mass.webserver.auth.get_user = AsyncMock(return_value=OWNER)
    ctrl.mass.config.get_raw_core_config_value.side_effect = lambda _, key: SETTINGS.get(key)
    music = ctrl.mass.music
    music.get_item = AsyncMock()
    music.providers = [
        SimpleNamespace(instance_id=k, name=v) for k, v in {**SOURCES, "p4": "Other"}.items()
    ]
    music.get_active_provider_instances.return_value = [p.instance_id for p in music.providers]
    music.favorites.disliked_track_keys = AsyncMock(return_value=(set(), set()))
    music.favorites.in_disliked_genres = AsyncMock(return_value=set())

    async def library_items(*, provider: list[str], favorite: bool | None, **_: Any) -> list[Track]:
        assert get_current_user() == OWNER
        return [
            t
            for t in tracks
            if (not favorite or t.favorite)
            and any(m.provider_instance in provider for m in t.provider_mappings)
        ]

    music.tracks.library_items = AsyncMock(side_effect=library_items)
    ctrl.get_dynamic_source_tracks = AsyncMock(return_value=tracks)
    return ctrl


@pytest.mark.parametrize("mix", [INFINITE_MIX, INFINITE_MIX_FAVORITES])
async def test_sparse_recency_fallback_and_restored_refill(mix: str) -> None:
    """Even an entirely recent library cannot reintroduce a forbidden mapping."""
    tracks = [
        _track("1", "library", "p1"),
        _track("2", "library", "p2"),
        _track("3", "library", "p3"),
        _track("4", "library", "p1", "p2"),
        _track("5", "library", "unknown"),
        _track("6", "library", "p1"),
        _track("7", "library", "p1"),
    ]
    for track in tracks:
        track.favorite = track.item_id != "6"
    next(iter(tracks[-1].provider_mappings)).available = False
    ctrl = _rig(tracks, recent=True)
    with user_auth_context(OWNER), patch(CLOCK, return_value=datetime(2026, 6, 1, tzinfo=UTC)):
        await ctrl._handle_play_media("q1", _playlist(mix), QueueOption.REPLACE)
        expected = {"1", "6"} if mix == INFINITE_MIX else {"1"}
        assert set(_ids(ctrl)) == expected
        data = ctrl._queue_data["q1"]
        restored = PlayerQueueData.from_cache(data.to_cache(), data.items_to_cache())
        ctrl._queue_data["q1"] = restored
        ctrl.get.return_value = restored.queue
        ctrl._managed_pool = ManagedPool(ctrl)
        tracks.append(_track("8", "library", "p1"))
        tracks[-1].favorite = True
        with user_auth_context(VIEWER):
            await ctrl._fill_dynamic_tracks("q1")
        assert set(_ids(ctrl)) == expected | {"8"}
        assert all(item.userid == OWNER.user_id for item in restored.items)


async def test_saved_owner_profile_wins_over_legacy_and_viewer_after_restore() -> None:
    """A saved profile reverses the legacy exclusion, even when another user refills."""
    tracks = [_track("1", "library", "p1"), _track("2", "library", "p2")]
    ctrl = _rig(tracks)
    profiles = {
        "autoplay_profiles/one": {
            "autoplay_filters_enabled": True,
            "autoplay_excluded_sources": "p1",
        },
        "autoplay_profiles/two": {
            "autoplay_filters_enabled": True,
            "autoplay_excluded_sources": "p2",
        },
    }
    ctrl.mass.config.get.side_effect = profiles.get
    with user_auth_context(OWNER):
        await ctrl._handle_play_media("q1", _playlist(INFINITE_MIX), QueueOption.REPLACE)
    assert _ids(ctrl) == ["2"]
    data = ctrl._queue_data["q1"]
    restored = PlayerQueueData.from_cache(data.to_cache(), data.items_to_cache())
    ctrl._queue_data["q1"] = restored
    ctrl.get.return_value = restored.queue
    ctrl._managed_pool = ManagedPool(ctrl)
    tracks.extend([_track("3", "library", "p1"), _track("4", "library", "p2")])
    with user_auth_context(VIEWER):
        await ctrl._fill_dynamic_tracks("q1")
    assert _ids(ctrl) == ["2", "4"]


@pytest.mark.parametrize(("day", "hour", "inside"), [(4, 22, False), (4, 23, True)])
async def test_pacing_spans_small_batches_and_season_boundary(
    day: int, hour: int, inside: bool
) -> None:
    """A seasonal favorite can take the fourth slot, even across a cached queue."""
    tracks = [_track(str(n), "library", "p1") for n in range(3)]
    tracks.extend([_track("10", "library", "p3"), _track("11", "library", "p3")])
    for track in tracks:
        track.favorite = track.item_id != "10"
    ctrl = _rig(tracks)
    with user_auth_context(OWNER), patch(CLOCK) as clock:
        clock.return_value = datetime(2026, 11, 4, 22, tzinfo=UTC)
        await ctrl._handle_play_media("q1", _playlist(INFINITE_MIX_FAVORITES), QueueOption.REPLACE)
        assert len(_ids(ctrl)) == 3
        data = ctrl._queue_data["q1"]
        ctrl._queue_data["q1"] = PlayerQueueData.from_cache(data.to_cache(), data.items_to_cache())
        ctrl.get.return_value = ctrl._queue_data["q1"].queue
        clock.return_value = datetime(2026, 11, day, hour, tzinfo=UTC)
        await ctrl._fill_dynamic_tracks("q1")
        assert _ids(ctrl)[3:] == (["11"] if inside else [])
        clock.return_value = datetime(2026, 12, 30, 23, tzinfo=UTC)
        await ctrl._fill_dynamic_tracks("q1")
        assert len(_ids(ctrl)) == 3 + int(inside)


@pytest.mark.parametrize("mix", [INFINITE_MIX, INFINITE_MIX_FAVORITES])
async def test_dynamic_interval_on_refill(mix: str) -> None:
    """Re-evaluate the playback owner's interval as the season advances."""
    tracks = [_track(str(n), "library", "p1") for n in range(3)]
    tracks.append(_track("10", "library", "p3"))
    for track in tracks:
        track.favorite = True
    ctrl = _rig(tracks)
    profiles = {"autoplay_profiles/one": {**SETTINGS, "autoplay_season_dynamic": True}}
    ctrl.mass.config.get.side_effect = profiles.get
    with user_auth_context(OWNER), patch(CLOCK) as clock:
        clock.return_value = datetime(2026, 11, 5, tzinfo=UTC)
        await ctrl._handle_play_media("q1", _playlist(mix), QueueOption.REPLACE)
        assert set(_ids(ctrl)) == {"0", "1", "2"}
        clock.return_value = datetime(2026, 12, 30, tzinfo=UTC)
        with user_auth_context(VIEWER):
            await ctrl._fill_dynamic_tracks("q1")
        assert _ids(ctrl)[3:] == ["10"]


async def test_shared_blend_explicit_picks_and_replace() -> None:
    """A guest adding a mix uses the owner; manual leaves and a new owner's mix still play."""
    blocked = _track("2", "library", "p2")
    tracks = [_track("1", "library", "p1"), blocked]
    ctrl = _rig(tracks)
    with user_auth_context(OWNER):
        await ctrl._handle_play_media("q1", _playlist(INFINITE_MIX), QueueOption.REPLACE)
    tracks.append(_track("3", "library", "p1"))
    tracks[-1].favorite = blocked.favorite = True
    with user_auth_context(VIEWER):
        await ctrl._handle_play_media("q1", _playlist(INFINITE_MIX_FAVORITES), QueueOption.ADD)
        assert set(_ids(ctrl)) == {"1", "3"}
        assert ctrl._queue_data["q1"].userid == OWNER.user_id
        ctrl.get_tracks_for_playback = AsyncMock(return_value=[blocked])
        await ctrl._handle_play_media("q1", _playlist("manual", dynamic=False), QueueOption.ADD)
        await ctrl._handle_play_media("q1", _track("4", "library", "p3"), QueueOption.NEXT)
        await asyncio.create_task(ctrl._fill_dynamic_tracks("q1"))
        assert sorted(_ids(ctrl)) == ["1", "2", "3", "4"]
        await ctrl._handle_play_media("q1", _playlist(INFINITE_MIX), QueueOption.REPLACE)
        assert "2" in _ids(ctrl)
        assert ctrl._queue_data["q1"].userid == VIEWER.user_id
        ctrl.get_dynamic_source_tracks.assert_awaited_once()


async def test_library_mapping_smart_fade_and_blended_favorites() -> None:
    """A second mix cannot use a shuffled or library-mapped tail to restart the interval."""
    regular = [_track(str(n), "library", "p1") for n in range(20)]
    seasonal = [_track(str(n), "library", "p3") for n in range(100, 112)]
    tracks = [*regular, *seasonal, _track("200", "library", "p2", "p3")]
    ctrl = _rig(tracks)
    data = ctrl._queue_data["q1"]
    data.queue.smart_fades_active = True
    source = replace(_playlist(INFINITE_MIX), provider="library", item_id="80", uri=None)
    with (
        user_auth_context(OWNER),
        patch(CLOCK, return_value=datetime(2026, 12, 30, 22, tzinfo=UTC)),
        patch(
            "music_assistant.controllers.player_queues.managed_pool.order_tracks",
            side_effect=lambda _, batch, **_kwargs: batch[::-1],
        ) as order,
    ):
        await ctrl._handle_play_media("q1", source, QueueOption.REPLACE)
        order.assert_awaited_once()
        first = _ids(ctrl)
        assert len(first) == 25
        assert "200" not in first
        assert [i for i, key in enumerate(first, 1) if int(key) >= 100] == list(range(4, 25, 4))
        tracks.extend(_track(str(n), "library", "p1") for n in range(30, 34))
        for track in tracks:
            track.favorite = True
        with user_auth_context(VIEWER):
            await ctrl._handle_play_media("q1", _playlist(INFINITE_MIX_FAVORITES), QueueOption.ADD)
        assert _ids(ctrl)[:25] == first
        # One of the original twenty regular tracks was displaced by pacing;
        # it and the four new ones bring the next two seasonal slots into reach.
        assert [i for i, key in enumerate(_ids(ctrl)[25:], 26) if int(key) >= 100] == [28, 32]


@pytest.mark.parametrize(
    "settings", [{}, {**SETTINGS, "autoplay_excluded_sources": "", "autoplay_seasonal_sources": ""}]
)
async def test_unrestricted_mix_uses_provider(settings: dict[str, object]) -> None:
    """Disabled or empty settings keep the provider's original candidate path."""
    ctrl = _rig([_track("2", "library", "p2")])
    ctrl.mass.config.get_raw_core_config_value.side_effect = lambda _, key: settings.get(key)
    with user_auth_context(OWNER):
        await ctrl._handle_play_media("q1", _playlist(INFINITE_MIX), QueueOption.REPLACE)
    assert _ids(ctrl) == ["2"]
    ctrl.mass.music.tracks.library_items.assert_not_awaited()
    ctrl.get_dynamic_source_tracks.assert_awaited_once()


async def test_family_mode_precedes_mix_recency_fallback() -> None:
    """An entirely recent mix still cannot reintroduce an explicit track."""
    tracks = [_track(str(i), "library", "p1") for i in range(3)]
    tracks[0].metadata.explicit = True
    tracks[1].metadata.lrc_lyrics = "[00:01]shit"
    ctrl = _rig(tracks, recent=True)
    ctrl._queue_data["q1"].queue.extra_attributes["family_mode"] = True
    with user_auth_context(OWNER):
        await ctrl._handle_play_media("q1", _playlist(INFINITE_MIX), QueueOption.REPLACE)
    assert _ids(ctrl) == ["2"]


async def test_no_eligible_tracks_and_dislikes() -> None:
    """Empty selection fails clearly and cannot leak through the start retry."""
    ctrl = _rig(
        [_track("1", "library", "p2"), _track("2", "library", "p1"), _track("3", "library", "p1")]
    )
    ctrl.mass.music.is_item_playable_for_user.side_effect = lambda track, _: track.item_id != "3"
    ctrl.mass.music.favorites.in_disliked_genres.return_value = {("library", "2")}
    with user_auth_context(OWNER), pytest.raises(MediaNotFoundError, match="No playable items"):
        await ctrl._handle_play_media("q1", _playlist(INFINITE_MIX), QueueOption.REPLACE)
    assert not _ids(ctrl)
    ctrl.play_index.assert_not_awaited()


async def test_refill_discards_previous_owners_candidates() -> None:
    """An unrestricted refill in progress cannot append into a newly restricted queue."""
    blocked = _track("2", "library", "p2")
    ctrl = _rig([_track("1", "library", "p1")])
    with user_auth_context(VIEWER):
        await ctrl._handle_play_media("q1", _playlist(INFINITE_MIX), QueueOption.REPLACE)
    ctrl.mass.webserver.auth.get_user.return_value = VIEWER

    async def change_owner(_source: Playlist) -> list[Track]:
        ctrl._queue_data["q1"].userid = OWNER.user_id
        return [blocked]

    ctrl.get_dynamic_source_tracks.side_effect = change_owner
    await asyncio.create_task(ctrl._fill_dynamic_tracks("q1"))
    assert ctrl._queue_data["q1"].userid == OWNER.user_id
    assert _ids(ctrl) == ["1"]


@pytest.mark.parametrize("guarded", [False, True])
async def test_end_of_queue_recovery_and_shared_access(guarded: bool) -> None:
    """An end-of-queue recovery stays in the playback profile's catalogue."""
    tracks = [
        _track("1", "library", "p1"),
        _track("2", "library", "p2"),
        _track("3", "library", "p4"),
    ]
    ctrl = _rig(tracks)
    settings = {**SETTINGS, "library_guard": guarded}
    ctrl.mass.config.get_raw_core_config_value.side_effect = lambda _, key: settings.get(key)
    source = _playlist(INFINITE_MIX)
    ctrl.mass.music.get_item_by_uri = AsyncMock(return_value=source)
    with user_auth_context(OWNER):
        await ctrl._handle_play_media("q1", _track("9", "library", "p1"), QueueOption.REPLACE)
    data = ctrl._queue_data["q1"]
    data.queue.current_index = 0
    with user_auth_context(
        User(user_id="guest", username="guest", role="user", provider_filter=["p1"])
    ):
        await ctrl._handle_play_media("q1", source, QueueOption.ADD)
    assert "1" in _ids(ctrl)
    assert ("3" in _ids(ctrl)) is not guarded
    assert "2" not in _ids(ctrl)
    # Give recovery a fresh owner-only candidate even if the initial mix used p4.
    tracks.append(_track("4", "library", "p4"))
    before = len(data.items)
    data.queue.current_index = len(data.items) - 1
    ctrl._still_at_its_end = AsyncMock(return_value=True)
    ctrl._media_resolver.get_dynamic_source_tracks = AsyncMock(return_value=tracks)
    with user_auth_context(VIEWER):
        await ctrl._continue_from_dynamic_source(data.queue, data, None)
    assert "4" in _ids(ctrl)[before:]
    assert "2" not in _ids(ctrl)
    ctrl._media_resolver.get_dynamic_source_tracks.assert_not_called()
