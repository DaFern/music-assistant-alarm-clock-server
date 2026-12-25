"""Per-player identity checks using plexapi's real PlayQueue request/response path."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock
from urllib.parse import urlsplit
from xml.etree.ElementTree import Element, SubElement

import plexapi.audio  # noqa: F401  # register Track parsing as a real PlexServer connection does
from plexapi.exceptions import NotFound
from plexapi.playqueue import PlayQueue

from music_assistant.providers.plex_connect import queue_sync
from music_assistant.providers.plex_connect.queue_client import PlayerQueueClient
from music_assistant.providers.plex_connect.server import PlexRemoteControlServer
from tests.common import set_music_source_access


def test_identity_is_request_local_and_keeps_source_credentials() -> None:
    """Adding player headers cannot mutate the source or a caller's header dictionary."""
    base = Mock()
    base.query.return_value = "response"
    identity = {"X-Plex-Client-Identifier": "player1"}
    client = PlayerQueueClient(base, identity)
    identity["X-Plex-Client-Identifier"] = "changed-after-binding"
    headers = {"Accept": "application/xml"}
    assert client.query("/playQueues", headers=headers, params={"own": 1}) == "response"
    assert headers == {"Accept": "application/xml"}
    base.query.assert_called_once_with(
        "/playQueues",
        headers={"Accept": "application/xml", "X-Plex-Client-Identifier": "player1"},
        params={"own": 1},
    )
    assert client._session is base._session
    assert client._token is base._token


class _PlexServer:
    """Model one audio queue per client; no live Plex connection or credentials."""

    def __init__(self) -> None:
        self._session = SimpleNamespace(post=object(), get=object())
        self.queues: dict[str, int] = {}
        self.requests: list[tuple[str, str]] = []
        self.barrier = threading.Barrier(2)
        self.lock = threading.Lock()
        self.next_id = 1

    def fetchItem(self, key: str) -> Any:  # noqa: N802
        """Supply the minimum media item metadata used by PlayQueue.create."""
        rating = int(key.rsplit("/", 1)[-1])
        return SimpleNamespace(
            ratingKey=rating,
            key=f"/library/metadata/{rating}",
            listType="audio",
            librarySectionID=1,
            type="track",
        )

    def query(self, key: str, **kwargs: Any) -> Element:
        """Create or read XML queues, allowing concurrent creates to overlap."""
        client_id = kwargs.get("headers", {}).get("X-Plex-Client-Identifier", "shared")
        is_create = kwargs.get("method") is self._session.post
        with self.lock:
            if is_create:
                queue_id = self.next_id
                self.next_id += 1
                self.queues[client_id] = queue_id
            else:
                queue_id = int(urlsplit(key).path.rsplit("/", 1)[-1])
                if self.queues.get(client_id) != queue_id:
                    raise NotFound("queue replaced for this client")
            self.requests.append((client_id, key))
        if is_create:
            self.barrier.wait(timeout=5)
        root = Element(
            "MediaContainer",
            playQueueID=str(queue_id),
            playQueueVersion="1",
            playQueueTotalCount="2",
            playQueueSelectedItemID="100",
            playQueueSelectedItemOffset="0",
            size="1" if is_create else "2",
        )
        for index in range(1 if is_create else 2):
            SubElement(
                root,
                "Track",
                type="track",
                librarySectionID="1",
                title=f"Track {index + 1}",
                ratingKey=str(index + 1),
                key=f"/library/metadata/{index + 1}",
                playQueueItemID=str(100 + index),
            )
        return root


async def test_shared_identity_reproduces_replaced_queue_404() -> None:
    """The fake PMS fault model reproduces a create/read race under one identity."""
    base = _PlexServer()
    items = [base.fetchItem("1"), base.fetchItem("2")]
    queues = await asyncio.gather(
        asyncio.to_thread(PlayQueue.create, base, items),
        asyncio.to_thread(PlayQueue.create, base, items),
    )
    results = await asyncio.gather(
        *(asyncio.to_thread(PlayQueue.get, base, queue.playQueueID) for queue in queues),
        return_exceptions=True,
    )
    assert sum(isinstance(result, NotFound) for result in results) == 1


async def test_two_real_player_servers_keep_independent_queues(monkeypatch: Any) -> None:
    """Both players can create/read startup queues through the actual plexapi code."""
    base = _PlexServer()
    provider = Mock(instance_id="plex--source")
    set_music_source_access(provider.mass, {"plex--source": None})
    provider.mass.get_provider.return_value = provider
    provider._plex_server = base
    provider.mass.players.get_player.return_value = SimpleNamespace(name="Speaker")
    provider._plex_library.key = 1
    provider.mass.player_queues.items.return_value = [
        SimpleNamespace(media_item=key, queue_item_id=key, userid=None) for key in ["1", "2"]
    ]
    provider.mass.player_queues.queue_data_or_none.return_value = SimpleNamespace(
        userid=None, items=provider.mass.player_queues.items.return_value
    )
    provider.mass.player_queues.get.return_value = SimpleNamespace(current_index=0, items=2)
    monkeypatch.setattr(
        queue_sync, "plex_key_for_item", lambda key, _source: f"/library/metadata/{key}"
    )
    players = [
        PlexRemoteControlServer(provider, client_id=player, ma_player_id=player)
        for player in ["bedroom", "office"]
    ]
    await asyncio.gather(*(player._sync_initial_queue_to_plex() for player in players))
    assert {player.play_queue_id for player in players} == {"1", "2"}
    for player in players:
        assert player.play_queue_item_ids == {0: 100, 1: 101}
        assert player._last_synced_ma_queue_keys == ["/library/metadata/1", "/library/metadata/2"]
        queue_id = player.play_queue_id
        assert queue_id is not None
        fetched = await player._fetch_full_play_queue(queue_id)
        assert fetched is not None
        assert fetched.playQueueID == int(queue_id)
    assert {identity for identity, _key in base.requests} == {"bedroom", "office"}
    assert all("own=0" in key for _identity, key in base.requests[-2:])
