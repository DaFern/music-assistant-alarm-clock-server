"""Exact-item control must not change the playing queue during preparation."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from music_assistant_models.enums import ContentType, PlaybackState
from music_assistant_models.errors import (
    InsufficientPermissions,
    MediaNotFoundError,
    PlayerCommandFailed,
)
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.queue_item import QueueItem
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.controllers.streams.audio import StreamsAudio
from music_assistant.controllers.streams.constants import CONF_BUFFER_SIZE_DEFAULT
from music_assistant.controllers.streams.item_claims import ItemClaims
from tests.controllers.player_queues.test_play_media_access import _controller, _track

SOURCE = ("plex--one", "previous")


@pytest.fixture
def playing() -> Any:
    """Make the previous track a library match with two competing source mappings."""
    ctrl = _controller()
    mass = ctrl.mass
    mass.player_queues = ctrl
    data = ctrl._queue_data["q1"]
    queue = data.queue
    data.session_id = "original"
    data.items = [
        QueueItem.from_media_item("q1", _track(key, "plex--one", "plex--one"))
        for key in ("previous", "current", "next")
    ]
    queue.current_item = data.items[1]
    queue.current_index = 1
    queue.items = 3
    queue.state = PlaybackState.PLAYING
    queue.elapsed_time = 62
    library = _track("previous", "library", "plex--one", "plex--other")
    mass.music.get_library_item_by_prov_id = AsyncMock(return_value=library)
    mass.players.play_media = AsyncMock()
    ctrl.player_media_from_queue_item = AsyncMock()
    ctrl._load_start_item = AsyncMock(side_effect=AssertionError("unexpected fallback"))
    audio = mass.streams.audio
    claims = ItemClaims(mass)
    audio.claim_item = claims.claim_item
    details = StreamDetails(
        provider="plex--one",
        item_id="previous",
        audio_format=AudioFormat(content_type=ContentType.FLAC),
        allow_seek=True,
        seek_position=12,
        duration=180,
    )
    audio.get_stream_details = AsyncMock(return_value=details)
    return ctrl, claims, details


def _probe(playing: Any, outcome: str) -> Mock:
    """Observe the live queue at the point a source would open."""
    ctrl, claims, details = playing
    mass = ctrl.mass
    audio = mass.streams.audio
    data = ctrl._queue_data["q1"]
    queue = data.queue
    previous, current, _ = data.items
    buffer = Mock(has_error=False, clear=AsyncMock())
    buffer.is_valid.return_value = True

    async def prepare(item: QueueItem, **kwargs: Any) -> Any:
        assert audio.get_stream_details.await_args.kwargs["exact_source"] == SOURCE
        assert claims.item_claimed(item)
        assert item is not previous
        assert item.streamdetails is not None
        assert item.streamdetails is details
        assert item.media_item
        assert {m.provider_instance for m in item.media_item.provider_mappings} == {"plex--one"}
        assert previous.streamdetails is None
        assert queue.current_item is current
        assert data.session_id == "original"
        assert kwargs["seek_position_ms"] == 12000
        assert kwargs["capacity_wait_timeout"] == 0
        assert not kwargs["allow_provider_match"]
        assert not kwargs["take_over_slots"]
        assert kwargs["consumer_connected"]()
        details.buffer = buffer
        match outcome:
            case "missing":
                raise MediaNotFoundError("no audio")
            case "error":
                buffer.has_error = True
            case "cancelled":
                raise asyncio.CancelledError
            case "invalid":
                buffer.is_valid.return_value = False
            case "substitute":
                details.provider = "plex--other"
                assert not kwargs["consumer_connected"]()
            case "replaced":
                data.items[0] = data.items[2]
            case "short":
                details.duration = 10
            case "unseekable":
                details.allow_seek = False
        return buffer

    audio.get_audio_buffer = AsyncMock(side_effect=prepare)
    return buffer


@pytest.mark.parametrize(
    "outcome",
    [
        "success",
        "missing",
        "error",
        "invalid",
        "cancelled",
        "revoke",
        "replaced",
        "short",
        "unseekable",
        "substitute",
    ],
)
async def test_exact_start_probes_audio_before_switching(playing: Any, outcome: str) -> None:
    """Exercise the real loader, session transition and temporary claim with synthetic audio."""
    ctrl, claims, details = playing
    mass = ctrl.mass
    data = ctrl._queue_data["q1"]
    queue = data.queue
    previous, current, _ = data.items
    buffer = _probe(playing, outcome)
    recheck = AsyncMock(
        side_effect=[None, InsufficientPermissions()] if outcome == "revoke" else None
    )
    if outcome == "success":
        await ctrl.play_exact_item(
            "q1", previous, 12, recheck, source=SOURCE, eligible=lambda: True
        )
        assert queue.current_item is previous
        assert queue.elapsed_time == 12
        assert data.session_id != "original"
        assert details.queue_session_id == data.session_id
        assert previous.streamdetails is details
        assert len(previous.media_item.provider_mappings) == 2
        assert recheck.await_count == 2
        buffer.clear.assert_not_awaited()
        mass.players.play_media.assert_awaited_once()
    else:
        errors = {"missing": MediaNotFoundError, "cancelled": asyncio.CancelledError}
        with pytest.raises(errors.get(outcome, InsufficientPermissions)):
            await ctrl.play_exact_item(
                "q1", previous, 12, recheck, source=SOURCE, eligible=lambda: True
            )
        assert queue.current_item is current
        assert queue.elapsed_time == 62
        assert previous.streamdetails is None
        assert data.session_id == "original"
        buffer.clear.assert_awaited_once()
        mass.players.play_media.assert_not_awaited()
        mass.streams.audio.briefings.cancel_queue.assert_not_called()
    assert not claims.holding_claims()
    buffer.release_if_unneeded.assert_called_once()
    ctrl._load_start_item.assert_not_awaited()


async def test_exact_start_withdrawn_during_provider_check(
    playing: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A temporary claim cannot keep the source wanted after access is withdrawn."""
    ctrl, _, details = playing
    mass = ctrl.mass
    mass.streams.audio = audio = StreamsAudio(mass)
    open_stream = Mock(side_effect=AssertionError("unexpected source open"))
    monkeypatch.setattr(audio, "get_stream_details", AsyncMock(return_value=details))
    monkeypatch.setattr(audio, "get_media_stream", open_stream)
    mass.get_provider.return_value = None
    eligible = True

    async def withdraw(*_args: Any, **_kwargs: Any) -> None:
        nonlocal eligible
        eligible = False

    check_provider = AsyncMock(side_effect=withdraw)
    monkeypatch.setattr(audio, "_refuse_source_playing_elsewhere", check_provider)
    data = ctrl._queue_data["q1"]
    with pytest.raises(InsufficientPermissions):
        await ctrl.play_exact_item(
            "q1", data.items[0], 12, AsyncMock(), source=SOURCE, eligible=lambda: eligible
        )
    check_provider.assert_awaited_once()
    open_stream.assert_not_called()
    assert not audio.claimed_items("q1")
    assert data.session_id == "original"
    assert details.buffer is None


@pytest.mark.parametrize("outcome", ["success", "revoked", "refused", "cancelled"])
async def test_exact_start_buffer_lifetime(
    playing: Any, outcome: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep real buffered silence across the session change, then release it on replacement."""
    ctrl, _, details = playing
    data = ctrl._queue_data["q1"]
    previous, current, _ = data.items
    mass = ctrl.mass
    mass.streams.audio = audio = StreamsAudio(mass)
    mass.config.get_raw_core_config_value.return_value = CONF_BUFFER_SIZE_DEFAULT
    mass.get_provider.return_value = None
    mass.create_task.side_effect = asyncio.create_task
    details.queue_id = "q1"
    monkeypatch.setattr(audio, "get_stream_details", AsyncMock(return_value=details))
    opened = []

    async def silence(_details: Any, pcm: AudioFormat, **_kwargs: Any) -> AsyncIterator[bytes]:
        opened.append(details.buffer)
        for _ in range(15):
            yield bytes(pcm.pcm_sample_size)

    monkeypatch.setattr(audio, "get_media_stream", silence)
    recheck = AsyncMock(
        side_effect=[None, InsufficientPermissions()] if outcome == "revoked" else None
    )
    if outcome == "refused":
        mass.players.play_media.side_effect = PlayerCommandFailed("refused")
    if outcome == "cancelled":
        mass.players.play_media.side_effect = asyncio.CancelledError
    try:
        start = ctrl.play_exact_item(
            "q1", previous, 12, recheck, source=SOURCE, eligible=lambda: True
        )
        if outcome == "success":
            await start
            assert opened == [previous.streamdetails.buffer]
            assert opened[0].is_valid(12000)
            assert previous.streamdetails.queue_session_id == data.session_id
            previous.streamdetails = None
            ctrl.release_unneeded_audio("q1")
        else:
            errors = {
                "revoked": InsufficientPermissions,
                "refused": PlayerCommandFailed,
                "cancelled": asyncio.CancelledError,
            }
            with pytest.raises(errors[outcome]):
                await start
            assert data.queue.current_item is current
            assert data.queue.current_index == 1
            assert data.queue.elapsed_time == 62
            assert previous.streamdetails is None
            assert data.session_id == ("original" if outcome == "revoked" else None)
        assert len(opened) == 1
        assert opened[0].cancelled
        assert not audio.claimed_items("q1")
    finally:
        for buffer in opened:
            await buffer.clear()
