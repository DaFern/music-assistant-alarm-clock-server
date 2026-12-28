"""Family Mode across the queue lifecycle, with synthetic track metadata."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from music_assistant_models.enums import PlaybackState, RepeatMode
from music_assistant_models.errors import InvalidDataError, MediaNotFoundError, QueueEmpty
from music_assistant_models.media_items import ProviderMapping, Track
from music_assistant_models.player_queue import PlayerQueue, PlayLogEntry

from music_assistant.controllers.player_queues.controller import PlayerQueuesController
from music_assistant.controllers.player_queues.helpers import build_queue_item
from music_assistant.controllers.player_queues.state import PlayerQueueData
from music_assistant.helpers.family_mode import (
    CURRENT_EXPLICIT,
    FAMILY_MODE,
    blocked_item,
    explicit_status,
    family_candidates,
    family_mode_enabled,
)


def _track(name: str, **metadata: Any) -> Track:
    track = Track(item_id=name, name=name, provider="library", provider_mappings=set())
    for key, value in metadata.items():
        setattr(track.metadata, key, value)
    return track


def _controller(*tracks: Track) -> Any:
    ctrl: Any = PlayerQueuesController.__new__(PlayerQueuesController)
    ctrl.logger = Mock()
    ctrl.mass = MagicMock()
    saved: dict[str, Any] = {}
    ctrl.mass.config.get.side_effect = saved.get
    ctrl.mass.config.set.side_effect = lambda key, value, **_: saved.update({key: value})
    ctrl.mass.music.get_library_item_by_prov_id = AsyncMock(
        side_effect=lambda _, name, _provider: _track(name)
    )
    ctrl.mass.streams.audio.get_stream_details = AsyncMock(return_value=MagicMock(duration=None))
    ctrl.mass.streams.audio.get_audio_buffer = AsyncMock()
    ctrl._abort_superseded_source_buffers = AsyncMock()
    ctrl._check_player_permission = Mock()
    ctrl._get_resume_position = AsyncMock(return_value=0)
    ctrl._end_failed_start = AsyncMock()
    ctrl._make_start_item_current = Mock()
    ctrl._handle_stop = AsyncMock()
    ctrl._play_index = AsyncMock()
    ctrl.signal_update = Mock()
    ctrl.update_next_item_on_player = Mock()
    ctrl.release_unneeded_audio = Mock()
    ctrl._queue_data = {}
    for key in ("car", "home"):
        items = (
            [build_queue_item(key, track, userid=None) for track in tracks] if key == "car" else []
        )
        queue = PlayerQueue(
            queue_id=key, active=True, display_name=key, available=True, items=len(items)
        )
        if items:
            queue.current_index = 0
            queue.current_item = items[0]
        ctrl._queue_data[key] = PlayerQueueData(queue=queue, items=items)
    return ctrl


@pytest.mark.parametrize(
    ("field", "value", "expected"),
    [
        ("explicit", True, True),
        ("explicit", False, False),
        ("explicit", None, False),
        ("lyrics", "class; pass; Scunthorpe; Dickens", False),
        ("lyrics", "Bullshit!", True),
        ("lrc_lyrics", "[00:00.01]FUCKING!", True),
        ("lrc_lyrics", "[00:22.33]wanker", True),
    ],
)
async def test_listing_evidence_survives_cache(field: str, value: Any, expected: bool) -> None:
    """A slim cached queue can be screened after enabling the switch."""
    ctrl = _controller(_track("listed", **{field: value}))
    data = ctrl._queue_data["car"]
    assert not blocked_item(ctrl.mass, data.queue, data.items[0])
    await ctrl.set_family_mode("car", True)
    restored = PlayerQueueData.from_cache(data.to_cache(), data.items_to_cache())
    assert family_mode_enabled(restored.queue)
    assert blocked_item(ctrl.mass, restored.queue, restored.items[0]) is expected
    assert not family_mode_enabled(ctrl.get("home"))
    ctrl._play_index.assert_not_awaited()
    ctrl._check_player_permission.assert_called_once_with("car")


@pytest.mark.parametrize("flow", [True, False])
@pytest.mark.parametrize("state", [PlaybackState.PLAYING, PlaybackState.PAUSED])
async def test_guard_keeps_clean_buffer_and_playback_state(
    flow: bool, state: PlaybackState
) -> None:
    """Clean audio stays in place even with crossfade and a handed-off successor."""
    ctrl = _controller(_track("current"), _track("safe"), _track("later", explicit=True))
    data = ctrl._queue_data["car"]
    queue = data.queue
    queue.state = state
    queue.flow_mode = flow
    queue.crossfade_enabled = True
    queue.next_item = data.items[1]
    queue.index_in_buffer = 1
    data.next_item_id_enqueued = data.items[1].queue_item_id
    ctrl._preload_next_item = Mock()
    await ctrl.set_family_mode("car", True)
    ctrl._handle_stop.assert_not_awaited()
    ctrl._play_index.assert_not_awaited()
    ctrl._preload_next_item.assert_not_called()
    assert queue.state == state
    assert queue.next_item is data.items[1]
    assert family_mode_enabled(queue)


async def test_guard_replaces_only_preloaded_explicit_successor() -> None:
    """Source preparation is not a commitment to mix or play a song."""
    ctrl = _controller(_track("current"), _track("flagged", explicit=True), _track("safe"))
    data = ctrl._queue_data["car"]
    queue = data.queue
    queue.state = PlaybackState.PLAYING
    queue.flow_mode = queue.crossfade_enabled = True
    queue.index_in_buffer = 0
    queue.next_item = data.items[1]
    data.next_item_id_preparing = data.items[1].queue_item_id
    data.flow_mode_stream_log = [PlayLogEntry(item.queue_item_id) for item in data.items[:2]]
    ctrl._preload_next_item = Mock()
    await ctrl.set_family_mode("car", True)
    ctrl._handle_stop.assert_not_awaited()
    ctrl._play_index.assert_not_awaited()
    ctrl._preload_next_item.assert_called_once_with("car", data.items[0].queue_item_id)
    assert queue.next_item is data.items[2]


async def test_guard_during_source_resolution_rescreens_in_flight_selection() -> None:
    """An outstanding next-item request must return the new safe successor."""
    ctrl = _controller(_track("current"), _track("flagged", explicit=True), _track("safe"))
    data = ctrl._queue_data["car"]

    async def resolve(**_kwargs: Any) -> MagicMock:
        await ctrl.set_family_mode("car", True)
        return MagicMock(duration=None)

    ctrl.mass.streams.audio.get_stream_details.side_effect = resolve
    assert await ctrl.load_next_queue_item("car", data.items[0].queue_item_id) is data.items[2]
    assert data.items[1].available


@pytest.mark.parametrize("future", [False, True])
async def test_guard_checks_only_unplayed_flow_entries(future: bool) -> None:
    """A blocked item between two clean repeats matters only ahead of playback."""
    ctrl = _controller(_track("current"), _track("flagged", explicit=True), _track("safe"))
    data = ctrl._queue_data["car"]
    data.queue.state = PlaybackState.PLAYING
    data.queue.flow_mode = True
    data.queue.index_in_buffer = 2
    data.flow_mode_stream_log = [
        PlayLogEntry(data.items[i].queue_item_id, seconds_streamed=10) for i in (0, 1, 0, 2)
    ]
    data.flow_log_entry_playing = data.flow_mode_stream_log[0 if future else 2]
    ctrl._item_position = Mock(return_value=4)
    await ctrl.set_family_mode("car", True)
    assert ctrl._handle_stop.await_count == int(future)
    assert ctrl._play_index.await_count == int(future)


@pytest.mark.parametrize("handoff", [True, False])
async def test_repeated_listing_keeps_evidence_and_resumes_clean_flow(handoff: bool) -> None:
    """A repeated track keeps its rating, and a buffered flow resumes at its position."""
    repeated = _track("same", explicit=True)
    ctrl = _controller(_track("current"), repeated, repeated, _track("next"))
    data = ctrl._queue_data["car"]
    data.queue.state = PlaybackState.PLAYING
    if handoff:
        data.next_item_id_enqueued = data.items[1].queue_item_id
    else:
        data.queue.flow_mode = True
        data.queue.index_in_buffer = 1
    ctrl._item_position = Mock(return_value=23.5)
    await ctrl.set_family_mode("car", True)
    ctrl._handle_stop.assert_awaited_once()
    ctrl._play_index.assert_awaited_once_with("car", data.items[0].queue_item_id, 23, False)
    assert data.queue.next_item is data.items[-1]
    assert repeated.metadata.explicit is True


async def test_toggle_during_repeat_skips_long_run_and_preserves_items() -> None:
    """Filtered skips bypass repeat-one without exhausting the stream retry budget."""
    first = _track("first")
    first.version = "ExPLiCit edit"
    ctrl = _controller(first, *[_track(f"explicit {i}") for i in range(15)], _track("unknown"))
    data = ctrl._queue_data["car"]
    queue = data.queue
    queue.repeat_mode = RepeatMode.ONE
    queue.state = PlaybackState.PLAYING
    await ctrl.set_family_mode("car", True)
    ctrl._handle_stop.assert_awaited_once()
    ctrl._play_index.assert_awaited_once_with("car", data.items[-1].queue_item_id, 0, False)
    assert (await ctrl.load_next_queue_item("car", data.items[0].queue_item_id)) is data.items[-1]
    assert all(item.available for item in data.items)
    await ctrl.set_family_mode("car", False)
    assert ctrl.get_next_item("car", 0) is data.items[0]


async def test_full_metadata_changes_start_and_preload() -> None:
    """Rescreen library copies before opening a stream, resetting a skipped seek."""
    ctrl = _controller(_track("old"), _track("new"), _track("ok"))
    data = ctrl._queue_data["car"]
    data.queue.extra_attributes[FAMILY_MODE] = True
    ctrl.mass.music.get_library_item_by_prov_id.side_effect = [
        _track("new", lyrics="shit", explicit=False),
        _track("ok"),
        _track("ok"),
    ]
    assert await ctrl.load_next_queue_item("car", data.items[0].queue_item_id) is data.items[2]
    assert data.items[1].available
    assert await ctrl._load_start_item("car", data, 1, 42, True) == (2, data.items[2])
    details = ctrl.mass.streams.audio.get_stream_details
    assert details.await_count == 2
    assert all(call.kwargs["queue_item"] is data.items[2] for call in details.await_args_list)
    assert details.await_args.kwargs["seek_position"] == 0


@pytest.mark.parametrize("state", [PlaybackState.PLAYING, PlaybackState.PAUSED])
async def test_all_flagged_stops_even_on_repeat_all(state: PlaybackState) -> None:
    """No wraparound loop and no automatic start of paused audio."""
    ctrl = _controller(_track("only", explicit=True))
    data = ctrl._queue_data["car"]
    data.queue.state = state
    data.queue.repeat_mode = RepeatMode.ALL
    await ctrl.set_family_mode("car", True)
    ctrl._handle_stop.assert_awaited_once()
    ctrl._play_index.assert_not_awaited()
    with pytest.raises(QueueEmpty):
        await ctrl.load_next_queue_item("car", data.items[0].queue_item_id)
    with pytest.raises(MediaNotFoundError, match="Family Mode"):
        await ctrl._load_start_item("car", data, 0, 0, False)
    ctrl.mass.streams.audio.get_stream_details.assert_not_awaited()


async def test_household_mark_survives_restart_and_undo_from_source_copy() -> None:
    """Use exact recording identities across queues, not titles or cached metadata."""
    track = _track("Same title")
    track.provider_mappings = {
        ProviderMapping(item_id="42", provider_domain="plex", provider_instance="plex-a"),
        ProviderMapping(item_id="99", provider_domain="plex", provider_instance="plex-b"),
    }
    ctrl = _controller(track)
    item = ctrl.get("car").current_item
    await ctrl.mark_explicit("car", item.queue_item_id, True)
    await ctrl.mark_explicit("car", item.queue_item_id, True)
    ctrl.mass.config.set.assert_called_once()
    ctrl._handle_stop.assert_not_awaited()
    assert not blocked_item(ctrl.mass, ctrl.get("car"), item)
    assert explicit_status(ctrl.mass, item) == "manual"
    assert not item.extra_attributes

    source = Track(item_id="42", name=track.name, provider="plex-a", provider_mappings=set())
    clean = Track(item_id="43", name=track.name, provider="plex-a", provider_mappings=set())
    other = Track(item_id="42", name=track.name, provider="plex-c", provider_mappings=set())
    restarted = _controller(source, clean, other)
    key, value = ctrl.mass.config.set.call_args.args
    restarted.mass.config.set(key, json.loads(json.dumps(value)))
    queue = restarted.get("car")
    queue.extra_attributes[FAMILY_MODE] = True
    assert blocked_item(restarted.mass, queue, queue.current_item)
    assert await family_candidates(restarted.mass, queue, [source, clean, other, track]) == [
        clean,
        other,
    ]
    await restarted.mark_explicit("car", queue.current_item.queue_item_id, False)
    assert explicit_status(restarted.mass, queue.current_item) == "unmarked"
    assert not blocked_item(restarted.mass, queue, item)
    assert restarted.mass.config.get(key) == {}


async def test_mark_skips_guarded_players_only_and_updates_indicators() -> None:
    """The same recording may be playing with and without Family Mode."""
    ctrl = _controller(_track("first"), _track("first"), _track("next"))
    car = ctrl.get("car")
    home = ctrl.get("home")
    home.current_index = 0
    home.current_item = build_queue_item("home", _track("first"), userid=None)
    ctrl._queue_data["home"].items = [home.current_item]
    home.state = car.state = PlaybackState.PLAYING
    car.repeat_mode = RepeatMode.ONE
    car.extra_attributes[FAMILY_MODE] = True
    ctrl.signal_update.side_effect = lambda key: ctrl._update_explicit_status(ctrl.get(key))
    await ctrl.mark_explicit("car", car.current_item.queue_item_id, True)
    ctrl._handle_stop.assert_awaited_once_with("car", keep_sleep_timer=True)
    ctrl._play_index.assert_awaited_once_with(
        "car", ctrl._queue_data["car"].items[2].queue_item_id, 0, False
    )
    assert (
        car.extra_attributes[CURRENT_EXPLICIT]
        == home.extra_attributes[CURRENT_EXPLICIT]
        == "manual"
    )
    await ctrl.mark_explicit("home", home.current_item.queue_item_id, False)
    assert (
        car.extra_attributes[CURRENT_EXPLICIT]
        == home.extra_attributes[CURRENT_EXPLICIT]
        == "unmarked"
    )
    assert car.next_item is car.current_item
    home.current_item = None
    ctrl._update_explicit_status(home)
    assert CURRENT_EXPLICIT not in home.extra_attributes


async def test_manual_mark_rejects_stale_or_unauthorised_actions() -> None:
    """An old button press never changes the new song or an inaccessible queue."""
    ctrl = _controller(_track("first"), _track("second"))
    queue = ctrl.get("car")
    with pytest.raises(InvalidDataError):
        await ctrl.mark_explicit("car", ctrl._queue_data["car"].items[1].queue_item_id, True)
    queue.active = False
    with pytest.raises(InvalidDataError):
        await ctrl.mark_explicit("car", queue.current_item.queue_item_id, True)
    queue.active = True
    ctrl._check_player_permission.side_effect = [None, PermissionError]
    with pytest.raises(PermissionError):
        await ctrl.mark_explicit("car", queue.current_item.queue_item_id, True)
    ctrl.mass.config.set.assert_not_called()


async def test_mark_retires_buffered_copy_on_another_guarded_player() -> None:
    """A cached next song must not play through a new mark on a different player."""
    ctrl = _controller(_track("current"), _track("missed"), _track("safe"))
    car = ctrl.get("car")
    car.extra_attributes[FAMILY_MODE] = True
    car.state = PlaybackState.PLAYING
    car.next_item = ctrl.get_next_item("car", 0)
    car.flow_mode = True
    car.index_in_buffer = 1
    ctrl._item_position = Mock(return_value=12)
    home = ctrl.get("home")
    home.current_item = build_queue_item("home", _track("missed"), userid=None)
    home.current_index = 0
    ctrl._queue_data["home"].items = [home.current_item]
    await ctrl.mark_explicit("home", home.current_item.queue_item_id, True)
    ctrl._play_index.assert_awaited_once_with("car", car.current_item.queue_item_id, 12, False)
    assert car.next_item is ctrl._queue_data["car"].items[2]
    await ctrl.mark_explicit("home", home.current_item.queue_item_id, False)
    assert car.next_item is ctrl._queue_data["car"].items[1]


@pytest.mark.parametrize("metadata", [{"explicit": True}, {"lyrics": "shit"}])
async def test_detected_explicit_is_read_only(metadata: dict[str, Any]) -> None:
    """A manual edit cannot clear evidence captured before metadata stripping."""
    ctrl = _controller(_track("first", **metadata))
    item = ctrl.get("car").current_item
    assert explicit_status(ctrl.mass, item) == "detected"
    with pytest.raises(InvalidDataError):
        await ctrl.mark_explicit("car", item.queue_item_id, False)
    ctrl.mass.config.set.assert_not_called()
