"""Family Mode across the queue lifecycle, with synthetic track metadata."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from music_assistant_models.enums import PlaybackState, RepeatMode
from music_assistant_models.errors import MediaNotFoundError, QueueEmpty
from music_assistant_models.media_items import Track
from music_assistant_models.player_queue import PlayerQueue

from music_assistant.controllers.player_queues.controller import PlayerQueuesController
from music_assistant.controllers.player_queues.helpers import build_queue_item
from music_assistant.controllers.player_queues.state import PlayerQueueData
from music_assistant.helpers.family_mode import FAMILY_MODE, blocked_item, family_mode_enabled


def _track(name: str, **metadata: Any) -> Track:
    track = Track(item_id=name, name=name, provider="library", provider_mappings=set())
    for key, value in metadata.items():
        setattr(track.metadata, key, value)
    return track


def _controller(*tracks: Track) -> Any:
    ctrl: Any = PlayerQueuesController.__new__(PlayerQueuesController)
    ctrl.logger = Mock()
    ctrl.mass = MagicMock()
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
    assert not blocked_item(data.queue, data.items[0])
    await ctrl.set_family_mode("car", True)
    restored = PlayerQueueData.from_cache(data.to_cache(), data.items_to_cache())
    assert family_mode_enabled(restored.queue)
    assert blocked_item(restored.queue, restored.items[0]) is expected
    assert not family_mode_enabled(ctrl.get("home"))
    ctrl._play_index.assert_not_awaited()
    ctrl._check_player_permission.assert_called_once_with("car")


async def test_repeated_listing_keeps_evidence_and_resumes_clean_flow() -> None:
    """A repeated track keeps its rating, and a buffered flow resumes at its position."""
    repeated = _track("same", explicit=True)
    ctrl = _controller(_track("current"), repeated, repeated, _track("next"))
    data = ctrl._queue_data["car"]
    data.queue.state = PlaybackState.PLAYING
    data.queue.flow_mode = True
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
