"""Test synced alarm commands with the native controller and an isolated player."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import MethodType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from music_assistant_models.enums import PlaybackState, PlayerType, RepeatMode
from music_assistant_models.errors import InvalidDataError, MediaNotFoundError
from music_assistant_models.media_items import ProviderMapping, Track

from music_assistant.constants import ATTR_ANNOUNCEMENT_IN_PROGRESS
from music_assistant.controllers.player_queues.controller import PlayerQueuesController
from music_assistant.helpers.one_shot_briefing import OneShotMixer

QUEUE = "Bedroom"
RUN = "ring"


@pytest.fixture
def alarm() -> Any:  # noqa: PLR0915
    """Bind real controller methods to one queue without a server or provider."""
    host = MagicMock()
    host.now = 0.0
    host.lock = asyncio.Lock()
    lock_owner = None

    @asynccontextmanager
    async def playback_lock(_queue_id: str) -> AsyncIterator[None]:
        nonlocal lock_owner
        if lock_owner is asyncio.current_task():
            yield
            return
        async with host.lock:
            lock_owner = asyncio.current_task()
            try:
                yield
            finally:
                lock_owner = None

    host.mixer = OneShotMixer(clock=lambda: host.now)
    prior = SimpleNamespace(queue_item_id="prior", uri="library://track/1")
    item = SimpleNamespace(queue_item_id="alarm", uri="library://track/42")
    host.queue = SimpleNamespace(
        state=PlaybackState.PLAYING,
        current_item=item,
        current_index=1,
        index_in_buffer=None,
        next_item=None,
        active=True,
        elapsed_time=0,
        elapsed_time_last_updated=1000.0,
        corrected_elapsed_time=0,
        repeat_mode=RepeatMode.OFF,
        autoplay_enabled=False,
        overlay_enabled=False,
        extra_attributes={},
    )
    host.data = SimpleNamespace(
        queue=host.queue,
        items=[prior, item],
        session_id="session",
        autoplay_override=False,
        play_action_refcount=0,
        own_play_action=False,
    )
    host.player = SimpleNamespace(
        offline_by_power_control=False,
        state=SimpleNamespace(
            available=True,
            type=PlayerType.PLAYER,
            active_source=QUEUE,
            active_group=None,
            synced_to=None,
            group_members=[],
            playback_state=PlaybackState.PLAYING,
            elapsed_time=0,
            elapsed_time_last_updated=1000.0,
            volume_level=30,
        ),
        extra_data={ATTR_ANNOUNCEMENT_IN_PROGRESS: True},
    )
    host.segment = {
        "run_id": RUN,
        "item_id": "alarm",
        "preserve_queue": True,
        "music_gain": 0.25,
        "volume_level": 30,
        "original_volume": 20,
        "queue_modes": {
            "repeat_mode": "all",
            "autoplay_override": None,
            "autoplay_enabled": True,
        },
        "resume_item_id": None,
        "resume_position": 0,
    }
    host.mixer.alarm_segments[(QUEUE, RUN)] = host.segment
    host.mixer.bind_owner(QUEUE, host.data.session_id, host.segment)
    host._queue_data = {QUEUE: host.data}
    host.mass.streams.audio.briefings = host.mixer
    host.mass.players.get_player.return_value = host.player
    host.mass.players.get_group_and_player_lock = playback_lock
    host.get.return_value = host.queue
    host._resolve_queue_id.side_effect = lambda queue_id: queue_id
    host.get_item.side_effect = lambda _queue, index: (
        host.data.items[index] if type(index) is int and 0 <= index < len(host.data.items) else None
    )

    async def play_index(
        _queue: str, item_id: str, seek: int, _fade: bool, *, briefing_owner: dict[str, Any]
    ) -> None:
        assert host.lock.locked()
        assert item_id == "alarm"
        assert seek == 0
        host.mixer.cancel_queue(QUEUE)
        host.data.session_id += "-recovered"
        host.mixer.bind_owner(QUEUE, host.data.session_id, briefing_owner)
        host.queue.elapsed_time = host.player.state.elapsed_time = 0
        host.queue.elapsed_time_last_updated += 1
        host.player.state.elapsed_time_last_updated += 1
        host.player.state.volume_level = briefing_owner["volume_level"]

    async def stop(_queue: str) -> None:
        host.data.session_id = None
        host.queue.state = host.player.state.playback_state = PlaybackState.IDLE

    async def pause(_queue: str) -> None:
        host.queue.state = host.player.state.playback_state = PlaybackState.PAUSED

    async def set_repeat(_queue: str, mode: RepeatMode) -> None:
        host.queue.repeat_mode = mode

    async def set_volume(_queue: str, level: int) -> None:
        host.player.state.volume_level = level

    def resolve_toggles(data: Any) -> None:
        data.queue.autoplay_enabled = (
            True if data.autoplay_override is None else data.autoplay_override
        )

    host._play_index = AsyncMock(side_effect=play_index)
    host._handle_stop = AsyncMock(side_effect=stop)
    host.mass.players._handle_cmd_pause = AsyncMock(side_effect=pause)
    host.mass.players.cmd_volume_set = AsyncMock(side_effect=set_volume)
    host.set_repeat = AsyncMock(side_effect=set_repeat)
    host._resolve_default_toggles.side_effect = resolve_toggles
    host.update_items.side_effect = lambda _queue, items: setattr(host.data, "items", items)
    for name in (
        "briefing_test_capabilities",
        "alarm_capabilities",
        "alarm_start",
        "_alarm_idle",
        "alarm_control",
        "alarm_volume",
        "_alarm_stalled",
        "_alarm_recover",
        "_alarm_release",
        "_valid_alarm_queue_modes",
        "_restore_alarm_queue_modes",
        "_capture_alarm_external_command",
        "_confirm_alarm_external_command",
        "stop",
        "pause",
    ):
        setattr(host, name, MethodType(getattr(PlayerQueuesController, name), host))
    return host


async def zero_reports(host: Any, seconds: int = 30) -> dict[str, Any]:
    """Advance fresh reported positions without sleeping or sending audio."""
    status = await host.alarm_control(QUEUE, RUN, "status")
    for _ in range(seconds // 2):
        host.now += 2
        host.queue.elapsed_time_last_updated += 2
        host.player.state.elapsed_time_last_updated += 2
        status = await host.alarm_control(QUEUE, RUN, "status")
    assert isinstance(status, dict)
    return status


async def test_alarm_start_preserves_queue_attribution(
    alarm: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Build a real alarm queue item without replacing the listener's existing queue."""
    monkeypatch.setattr(
        "music_assistant.controllers.player_queues.controller.get_tts_engines",
        AsyncMock(return_value=[]),
    )
    alarm.data.userid = "listener"
    previous = list(alarm.data.items)
    alarm.mass.music.get_item_by_uri = AsyncMock(
        return_value=Track(
            item_id="42",
            provider="library",
            name="Wake up",
            provider_mappings={
                ProviderMapping(item_id="42", provider_domain="plex", provider_instance="plex1")
            },
        )
    )
    alarm._play_index = AsyncMock()
    result = await alarm.alarm_start(QUEUE, "new-run", "library://track/42")
    assert result["status"] == "playing"
    assert alarm.data.items[:-1] == previous
    assert alarm.data.items[-1].userid == "listener"
    assert alarm._play_index.await_args.args[1] == alarm.data.items[-1].queue_item_id


async def test_alarm_load_failure_releases_only_failed_item(
    alarm: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed stream lookup is recoverable before any speaker dispatch."""
    monkeypatch.setattr(
        "music_assistant.controllers.player_queues.controller.get_tts_engines",
        AsyncMock(return_value=[]),
    )
    alarm.queue.state = alarm.player.state.playback_state = PlaybackState.IDLE
    alarm.queue.ended = False
    alarm.data.userid = "listener"
    previous = list(alarm.data.items)
    alarm.mass.music.get_item_by_uri = AsyncMock(
        return_value=Track(
            item_id="42",
            provider="library",
            name="Wake up",
            provider_mappings={
                ProviderMapping(item_id="42", provider_domain="plex", provider_instance="plex1")
            },
        )
    )
    alarm._play_index = MethodType(PlayerQueuesController._play_index, alarm)
    alarm.index_by_id.return_value = len(previous)
    alarm._open_session.return_value = alarm.data.session_id
    alarm._load_item = AsyncMock(side_effect=MediaNotFoundError("private details"))
    result = await alarm.alarm_start(QUEUE, "failed-run", "library://track/42")
    assert result == {
        "protocol": 2,
        "status": "not_started",
        "reason": "stream_unavailable",
        "run_id": "failed-run",
        "released": True,
        "idle": True,
    }
    assert alarm.data.items == previous
    alarm._end_session.assert_called_once_with(alarm.data, "session")
    alarm._bind_briefing.assert_not_called()
    alarm.mass.players.play_media.assert_not_called()
    alarm._handle_stop.assert_not_awaited()
    assert alarm.mixer.has_run(QUEUE, "failed-run")


async def test_capabilities_advertise_deployed_contract_without_playback(
    alarm: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scheduled alarms lease enabled modes while the older test stays guarded."""
    monkeypatch.setattr(
        "music_assistant.controllers.player_queues.controller.get_tts_engines",
        AsyncMock(return_value=[]),
    )
    alarm.queue.repeat_mode = RepeatMode.ALL
    alarm.queue.autoplay_enabled = True
    alarm.data.autoplay_override = None
    ready = await alarm.alarm_capabilities(QUEUE)
    assert ready["ready"]
    assert {
        "stalled_playback_recovery",
        "queue_mode_lease",
        "external_command_dismissal",
    } <= set(ready["features"])
    assert ready["queue_modes"] == {
        "repeat_mode": "all",
        "autoplay_override": None,
        "autoplay_enabled": True,
    }
    assert not (await alarm.briefing_test_capabilities(QUEUE))["ready"]
    assert alarm.queue.repeat_mode == RepeatMode.ALL
    assert alarm.queue.autoplay_enabled
    alarm._play_index.assert_not_awaited()
    alarm._handle_stop.assert_not_awaited()


async def test_fresh_zero_waits_30_seconds_and_status_never_dispatches(alarm: Any) -> None:
    """Only continuous fresh zero reports authorize the recovery action."""
    assert "stalled" not in await zero_reports(alarm, 28)
    assert (await zero_reports(alarm, 2))["stalled"]
    alarm._play_index.assert_not_awaited()
    alarm._handle_stop.assert_not_awaited()


async def test_one_music_only_recovery_retains_queue_and_restoration(alarm: Any) -> None:
    """Recover the same item once, without speech or a new queue snapshot."""
    original = list(alarm.data.items)
    await zero_reports(alarm)
    assert (await alarm.alarm_control(QUEUE, RUN, "recover"))["recovered"]
    alarm._play_index.assert_awaited_once()
    assert set(alarm._play_index.call_args.kwargs) == {"briefing_owner"}
    assert alarm.data.items == original
    assert alarm.segment["resume_position"] == 0
    assert (await zero_reports(alarm))["recovery_attempted"]
    assert not (await alarm.alarm_control(QUEUE, RUN, "recover"))["recovered"]
    alarm._play_index.assert_awaited_once()


@pytest.mark.parametrize(
    ("target", "field", "value"),
    [
        ("queue", "elapsed_time", 1),
        ("queue", "elapsed_time", None),
        ("queue", "elapsed_time", True),
        ("queue", "elapsed_time", float("nan")),
        ("player", "elapsed_time_last_updated", float("inf")),
        ("player", "elapsed_time_last_updated", None),
        ("player", "elapsed_time_last_updated", False),
        ("player", "elapsed_time_last_updated", 0),
        ("player", "elapsed_time_last_updated", float("nan")),
        ("player", "elapsed_time", 1),
        ("player", "elapsed_time", None),
        ("player", "available", False),
        ("player", "playback_state", PlaybackState.PAUSED),
    ],
)
async def test_progress_or_unknown_reports_reset_observation(
    alarm: Any, target: str, field: str, value: Any
) -> None:
    """Missing telemetry, progress and deliberate pause cannot trigger replay."""
    await zero_reports(alarm, 28)
    obj = alarm.queue if target == "queue" else alarm.player.state
    previous = getattr(obj, field)
    setattr(obj, field, value)
    assert not (await alarm.alarm_control(QUEUE, RUN, "recover"))["recovered"]
    setattr(obj, field, previous)
    assert "stalled" not in await zero_reports(alarm, 2)
    alarm._play_index.assert_not_awaited()


async def test_stale_zero_is_not_a_stall_and_provider_jitter_is_tolerated(alarm: Any) -> None:
    """A sparse old zero differs from repeated ten-second provider reports."""
    status = await zero_reports(alarm, 0)
    alarm.now = 60
    assert not (await alarm.alarm_control(QUEUE, RUN, "recover"))["recovered"]
    for _ in range(4):
        alarm.now += 10.2
        alarm.queue.elapsed_time_last_updated += 10.2
        alarm.player.state.elapsed_time_last_updated += 10.2
        status = await alarm.alarm_control(QUEUE, RUN, "status")
    assert status["stalled"]
    alarm._play_index.assert_not_awaited()


@pytest.mark.parametrize("state", [PlaybackState.PLAYING, PlaybackState.IDLE])
async def test_queue_refresh_without_player_report_never_authorizes_recovery(
    alarm: Any, state: PlaybackState
) -> None:
    """Local queue timestamps are not fresh playback reports from the player."""
    alarm.player.state.playback_state = state
    anchor = alarm.player.state.elapsed_time_last_updated
    await zero_reports(alarm, 0)
    for _ in range(45):
        alarm.now += 2
        alarm.queue.elapsed_time_last_updated += 2
        assert "stalled" not in await alarm.alarm_control(QUEUE, RUN, "status")
    result = await alarm.alarm_control(QUEUE, RUN, "recover")
    assert not result["recovered"]
    assert not result["recovery_attempted"]
    assert alarm.player.state.elapsed_time_last_updated == anchor
    alarm._play_index.assert_not_awaited()


async def test_fresh_player_reports_without_queue_refresh_are_observed(alarm: Any) -> None:
    """Advancing player anchors, not derived queue anchors, authorize recovery."""
    anchor = alarm.queue.elapsed_time_last_updated
    await zero_reports(alarm, 0)
    for index in range(15):
        alarm.now += 2
        alarm.player.state.elapsed_time_last_updated += 2
        status = await alarm.alarm_control(QUEUE, RUN, "status")
        assert status.get("stalled", False) == (index == 14)
    assert alarm.queue.elapsed_time_last_updated == anchor
    assert (await alarm.alarm_control(QUEUE, RUN, "recover"))["recovered"]


@pytest.mark.parametrize(
    ("target", "field", "value"),
    [
        ("data", "session_id", "user-session"),
        ("player", "active_source", "other"),
        ("player", "active_group", "group"),
        ("player", "synced_to", "group"),
        ("player", "group_members", ["one", "two"]),
        ("player", "type", PlayerType.GROUP),
    ],
)
async def test_recovery_rechecks_ownership_under_native_lock(
    alarm: Any, target: str, field: str, value: Any
) -> None:
    """A status read cannot authorize recovery after playback ownership changes."""
    await zero_reports(alarm)
    obj = alarm.data if target == "data" else alarm.player.state
    setattr(obj, field, value)
    assert not (await alarm.alarm_control(QUEUE, RUN, "recover"))["owned"]
    alarm._play_index.assert_not_awaited()


async def test_same_song_copy_and_wrong_run_are_not_recovered(alarm: Any) -> None:
    """Queue-item identity, not the song URI, authorizes recovery."""
    await zero_reports(alarm)
    copy = SimpleNamespace(queue_item_id="user-copy", uri="library://track/42")
    alarm.data.items.append(copy)
    alarm.queue.current_item = copy
    assert not (await alarm.alarm_control(QUEUE, RUN, "recover"))["owned"]
    assert not (await alarm.alarm_control(QUEUE, "other-run", "recover"))["owned"]
    alarm._play_index.assert_not_awaited()


@pytest.mark.parametrize("action", ["stop", "pause"])
async def test_external_command_keeps_dismiss_intent_after_owner_release(
    alarm: Any, action: str
) -> None:
    """Explicit Stop/Pause must not be revived by a delayed recovery request."""
    await zero_reports(alarm)
    await getattr(alarm, action)(QUEUE)
    assert (await alarm.alarm_control(QUEUE, RUN, "recover"))["dismiss_requested"]
    alarm._play_index.assert_not_awaited()


async def test_pending_external_command_blocks_recovery(alarm: Any) -> None:
    """An in-flight explicit command is not a request for automatic replay."""
    await zero_reports(alarm)
    alarm.segment["command_pending"] = True
    assert (await alarm.alarm_control(QUEUE, RUN, "recover"))["command_pending"]
    alarm._play_index.assert_not_awaited()


async def test_uncertain_recovery_consumes_allowance_before_dispatch(alarm: Any) -> None:
    """A timeout cannot authorize a second dispatch for the same ring."""
    await zero_reports(alarm)
    alarm._play_index.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        await alarm.alarm_control(QUEUE, RUN, "recover")
    assert alarm.segment["recovery_attempted"]
    assert not (await alarm.alarm_control(QUEUE, RUN, "recover"))["recovered"]
    alarm._play_index.assert_awaited_once()


async def test_manual_volume_survives_recovery_without_ramp(alarm: Any) -> None:
    """A recovery keeps the reported manual level and relinquishes old restoration."""
    await zero_reports(alarm)
    alarm.player.state.volume_level = 11
    assert (await alarm.alarm_control(QUEUE, RUN, "recover"))["recovered"]
    owner = alarm.mixer.owner(QUEUE, RUN, alarm.data.session_id)
    assert owner["volume_level"] == 11
    assert owner["original_volume"] is None
    assert owner["ramp_suspended"]


async def test_unknown_volume_consumes_allowance_without_dispatch(alarm: Any) -> None:
    """An unknown level fails closed without replaying music."""
    await zero_reports(alarm)
    alarm.player.state.volume_level = None
    with pytest.raises(InvalidDataError):
        await alarm.alarm_control(QUEUE, RUN, "recover")
    assert alarm.segment["recovery_attempted"]
    alarm._play_index.assert_not_awaited()


async def test_stop_restores_modes_and_duplicate_stop_is_idempotent(alarm: Any) -> None:
    """The source sync retains the deployed queue-mode lease and release tombstone."""
    first = await alarm.alarm_control(QUEUE, RUN, "stop")
    assert first["owned"]
    assert alarm.queue.repeat_mode == RepeatMode.ALL
    assert alarm.queue.autoplay_enabled
    assert alarm.data.autoplay_override is None
    assert [item.queue_item_id for item in alarm.data.items] == ["prior"]
    assert await alarm.alarm_control(QUEUE, RUN, "stop") == first
    alarm._handle_stop.assert_awaited_once()
