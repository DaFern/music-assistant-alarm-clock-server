"""Regression coverage for failed and concurrent MA-to-Plex queue synchronization."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import pytest
from music_assistant_models.enums import EventType
from music_assistant_models.event import MassEvent
from plexapi.exceptions import NotFound, Unauthorized
from plexapi.playqueue import PlayQueue

from music_assistant.providers.plex_connect import queue_sync
from music_assistant.providers.plex_connect.queue_commands import QueueCommandsMixin
from music_assistant.providers.plex_connect.queue_sync import QueueSyncMixin
from tests.common import set_music_source_access


def _track(key: str) -> Any:
    return SimpleNamespace(
        key=key, ratingKey=int(key.rsplit("/", 1)[1]), type="track", librarySectionID=1
    )


class _Handler(QueueSyncMixin, QueueCommandsMixin):
    """Queue handler without a running server or external services."""

    provider: Any
    plex_server: Any

    def __init__(self, player_id: str = "player1") -> None:
        self._ma_player_id = player_id
        self._updating_from_plex = False
        self._queue_sync_lock = asyncio.Lock()
        self._last_synced_ma_queue_length = 0
        self._last_synced_ma_queue_keys: list[str] = []
        self.play_queue_id: str | None = None
        self.play_queue_version = 0
        self.play_queue_item_ids: dict[int, int] = {}
        self.provider = Mock(instance_id="plex--source")
        set_music_source_access(self.provider.mass, {"plex--source": None})
        self.provider.mass.get_provider.return_value = self.provider
        self.provider._plex_library.key = 1
        self.provider.mass.player_queues.queue_data_or_none.side_effect = lambda _: SimpleNamespace(
            userid=None, items=self.provider.mass.player_queues.items.return_value
        )
        self.provider.mass.player_queues.items.return_value = [
            SimpleNamespace(media_item=key, queue_item_id=key, userid=None) for key in ["1", "2"]
        ]
        self.provider.mass.player_queues.get.return_value = SimpleNamespace(
            current_index=0, items=2
        )
        self.plex_server = Mock(fetchItem=_track)
        self.timeline_count = 0

    async def _broadcast_timeline(self) -> None:
        """Record a timeline broadcast without contacting controllers."""
        self.timeline_count += 1


def _queue(full: bool = True) -> Any:
    items = [_track(f"/library/metadata/{i}") for i in range(1, 3 if full else 2)]
    for i, item in enumerate(items):
        item.playQueueItemID = 100 + i
    return SimpleNamespace(
        playQueueID=77,
        playQueueVersion=3,
        playQueueTotalCount=2,
        playQueueSelectedItemID=100,
        playQueueSelectedItemOffset=0,
        playQueueSourceURI=None,
        items=items,
    )


def _previous_queue(handler: _Handler) -> None:
    """Seed old queue context without narrowing the state asserted after an async call."""
    handler.play_queue_id = "old"
    handler.play_queue_item_ids = {0: 900}


@pytest.fixture(autouse=True)
def _item_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        queue_sync,
        "plex_key_for_item",
        lambda key, _source: f"/library/metadata/{key}" if key else None,
    )


async def test_failed_expansion_is_not_committed_or_remembered() -> None:
    """A successful POST followed by a 404 cannot leave partial/stale queue context."""
    handler = _Handler()
    _previous_queue(handler)
    handler._remember_synced_queue("player1", ["old-key"])
    with (
        patch.object(PlayQueue, "create", return_value=_queue(full=False)),
        patch.object(PlayQueue, "get", side_effect=NotFound("missing queue")),
    ):
        await handler._sync_initial_queue_to_plex()
    assert handler.play_queue_id is None
    assert handler.play_queue_item_ids == {}
    assert handler._last_synced_ma_queue_keys == []
    assert handler._last_synced_ma_queue_length == -1


@pytest.mark.parametrize("change", ["version", "selection"])
async def test_expansion_cannot_bind_a_replaced_queue(change: str) -> None:
    """An expanded queue must still describe the original create response."""
    handler = _Handler()
    expanded = _queue()
    if change == "version":
        expanded.playQueueVersion += 1
    else:
        expanded.playQueueSelectedItemID = 101
        expanded.playQueueSelectedItemOffset = 1
    with (
        patch.object(PlayQueue, "create", return_value=_queue(full=False)),
        patch.object(PlayQueue, "get", return_value=expanded) as fetch,
    ):
        await handler._sync_initial_queue_to_plex()
    assert fetch.call_args.kwargs["own"] is False
    assert handler.play_queue_id is None
    assert handler.play_queue_item_ids == {}


async def test_same_keys_retry_on_next_queue_event_after_failure() -> None:
    """A failed startup sync must not suppress the same MA queue's next update event."""
    handler = _Handler()
    with (
        patch.object(PlayQueue, "create", return_value=_queue(full=False)) as create,
        patch.object(PlayQueue, "get", side_effect=[NotFound("missing queue"), _queue()]),
    ):
        await handler._sync_initial_queue_to_plex()
        await handler._handle_queue_items_updated(
            MassEvent(EventType.QUEUE_ITEMS_UPDATED, "player1")
        )
        assert create.call_count == 2
    assert handler._last_synced_ma_queue_keys == ["/library/metadata/1", "/library/metadata/2"]
    assert handler.play_queue_id == "77"
    assert handler.play_queue_item_ids == {0: 100, 1: 101}
    assert handler.timeline_count == 1


@pytest.mark.parametrize("failure", [Unauthorized("denied"), NotFound("missing queue")])
async def test_failed_creation_does_not_advertise_previous_queue(failure: Exception) -> None:
    """Authorization and create failures stay unsynchronized without an owner fallback."""
    handler = _Handler()
    _previous_queue(handler)
    with patch.object(PlayQueue, "create", side_effect=failure) as create:
        await handler._sync_initial_queue_to_plex()
    create.assert_called_once()
    assert handler.play_queue_id is None
    assert handler.play_queue_item_ids == {}
    assert handler._last_synced_ma_queue_keys == []


async def test_unresolved_track_does_not_create_partial_mirror() -> None:
    """Losing one Plex item must not be recorded as a successful complete sync."""
    handler = _Handler()
    handler.plex_server.fetchItem = Mock(
        side_effect=[_track("/library/metadata/1"), NotFound("restricted")]
    )
    with patch.object(PlayQueue, "create") as create:
        await handler._sync_initial_queue_to_plex()
    create.assert_not_called()
    assert handler._last_synced_ma_queue_keys == []


@pytest.mark.parametrize("response", [None, SimpleNamespace(items=[])])
async def test_absent_or_empty_create_response_is_not_successful(response: Any) -> None:
    """An empty response must not be mistaken for a synchronized queue."""
    handler = _Handler()
    with patch.object(PlayQueue, "create", return_value=response):
        await handler._sync_initial_queue_to_plex()
    assert handler.play_queue_id is None
    assert handler._last_synced_ma_queue_length == -1


async def test_success_is_remembered_once_and_duplicate_events_do_not_recreate() -> None:
    """Serialized startup/event calls do not create competing queues for one player."""
    handler = _Handler()
    with patch.object(PlayQueue, "create", return_value=_queue()) as create:
        await asyncio.gather(
            handler._sync_initial_queue_to_plex(),
            handler._handle_queue_items_updated(
                MassEvent(EventType.QUEUE_ITEMS_UPDATED, "player1")
            ),
        )
        await handler._handle_queue_items_updated(
            MassEvent(EventType.QUEUE_ITEMS_UPDATED, "player1")
        )
        create.assert_called_once()
    assert handler._last_synced_ma_queue_keys == ["/library/metadata/1", "/library/metadata/2"]


async def test_queue_changed_during_sync_discards_stale_ids() -> None:
    """A replacement invalidates both the previous and in-flight mappings."""
    handler = _Handler()

    def create_queue(*_args: Any, **_kwargs: Any) -> Any:
        handler.provider.mass.player_queues.items.return_value = [
            SimpleNamespace(media_item="new-track", queue_item_id="new", userid=None)
        ]
        return _queue()

    with patch.object(PlayQueue, "create", side_effect=create_queue):
        await handler._sync_initial_queue_to_plex()
    assert handler._last_synced_ma_queue_keys == []
    assert handler.play_queue_id is None
    assert handler.play_queue_item_ids == {}
    assert handler._collect_synced_keys("player1") == ["/library/metadata/new-track"]


async def test_empty_or_unrelated_events_do_not_sync() -> None:
    """Only this player's nonempty Plex queue is eligible."""
    handler = _Handler()
    with patch.object(PlayQueue, "create") as create:
        await handler._handle_queue_items_updated(
            MassEvent(EventType.QUEUE_ITEMS_UPDATED, "another-player")
        )
        handler._updating_from_plex = True
        await handler._handle_queue_items_updated(
            MassEvent(EventType.QUEUE_ITEMS_UPDATED, "player1")
        )
        handler._updating_from_plex = False
        handler.provider.mass.player_queues.items.return_value = []
        await handler._sync_initial_queue_to_plex()
        create.assert_not_called()


async def test_mixed_sources_keep_ma_position_and_selected_plex_track() -> None:
    """A non-Plex item before the current track must not shift the Plex item mapping."""
    handler = _Handler()
    handler.provider.mass.player_queues.items.return_value.insert(
        0, SimpleNamespace(media_item=None, queue_item_id="other", userid=None)
    )
    handler.provider.mass.player_queues.get.return_value.current_index = 2
    with patch.object(PlayQueue, "create", return_value=_queue()) as create:
        await handler._sync_initial_queue_to_plex()
    assert create.call_args.kwargs["startItem"].key == "/library/metadata/2"
    assert handler.play_queue_item_ids == {1: 100, 2: 101}


async def test_failure_logs_do_not_include_server_exception_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Plex exception messages can contain credentials in request URLs; don't log them."""
    handler = _Handler()
    with patch.object(PlayQueue, "create", side_effect=NotFound("sensitive-test-value")):
        await handler._sync_initial_queue_to_plex()
    assert "sensitive-test-value" not in caplog.text
    assert "NotFound" in caplog.text
    assert "player1" in caplog.text
