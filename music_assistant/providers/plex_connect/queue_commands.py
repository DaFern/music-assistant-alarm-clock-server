"""
Play queue command handlers for Plex remote control.

Handles playMedia, createPlayQueue and refreshPlayQueue HTTP commands.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import TYPE_CHECKING, Any

from aiohttp import web
from music_assistant_models.enums import QueueOption
from plexapi.exceptions import NotFound

from music_assistant.controllers.webserver.helpers.auth_middleware import user_auth_context

from .access import PlaybackDenied, local_key, wait_for_media_slot
from .parsing import plex_item_fields
from .queue_client import WindowedPlayQueue

if TYPE_CHECKING:
    from plexapi.playqueue import PlayQueue

    from music_assistant.providers.plex import PlexProvider

    from .access import PlaybackBinding

LOGGER = logging.getLogger(__name__)

# Maximum number of tracks loaded from a Plex play queue into Music Assistant.
# Plex play queues can be very large (whole libraries); capping keeps queue loading
# and MA<->Plex sync responsive.
MAX_QUEUE_ITEMS = 100


class QueueCommandsMixin:
    """Mixin providing HTTP handlers for Plex play queue commands."""

    if TYPE_CHECKING:
        provider: PlexProvider
        _binding: PlaybackBinding | None
        _ma_player_id: str | None
        play_queue_id: str | None
        play_queue_version: int
        play_queue_item_ids: dict[int, int]

        @property
        def plex_server(self) -> Any:
            """Return this queue's Plex client."""
            ...

        async def _broadcast_timeline(self) -> None: ...

        async def _seek_to_offset_after_playback(self, player_id: str, offset: int) -> None: ...

        async def _load_remaining_queue_tracks(
            self,
            player_id: str,
            playqueue: PlayQueue,
            selected_offset: int,
            shuffle: bool,
            binding: PlaybackBinding,
            anchor: str,
        ) -> None: ...

        async def _replace_entire_queue(self, player_id: str, playqueue: PlayQueue) -> None: ...

        async def _replace_remaining_queue(
            self, player_id: str, playqueue: PlayQueue, current_index: int
        ) -> None: ...

        def _remember_synced_queue(
            self, player_id: str, keys: list[str] | None = None
        ) -> list[str]: ...

    async def handle_play_media(self, request: web.Request) -> web.Response:
        """Start the exact selection or the controller's play queue."""
        if not (key := request.query.get("key")):
            return web.Response(status=400, text="Missing required 'key' parameter")
        if not (player_id := self._ma_player_id) or not (binding := self._binding):
            raise PlaybackDenied
        container = request.query.get("containerKey", "")
        shuffle = request.query.get("shuffle") == "1"
        raw_offset = request.query.get("offset", "0")
        if not re.fullmatch("[0-9]{1,12}", raw_offset):
            return web.Response(status=400, text="Invalid offset")
        offset = int(raw_offset)
        machine = binding.client.machineIdentifier
        if binding.userid and not (
            request.query.get("machineIdentifier")
            or request.query.get("source")
            or key.startswith(f"server://{machine}/")
        ):
            raise PlaybackDenied
        key = local_key(key, machine)
        queue_match = re.fullmatch(r"/playQueues/([0-9]+)(?:\?.*)?", container)
        if queue_match:
            try:
                queue = await self._fetch_full_play_queue(
                    queue_match[1], claim=binding.identity is not None
                )
            except NotFound:
                queue = None
            if queue is not None:
                if str(queue.playQueueID) != queue_match[1] or (
                    not queue.items and queue.playQueueTotalCount != 0
                ):
                    raise PlaybackDenied
                if queue.items:
                    return await self._start_queue(queue, shuffle, offset, key)
            # Only a missing or empty Plex queue warrants a single-item fallback.
            # Never retry a denied selection or a failure after MA started playing.
            LOGGER.info("Plex queue unavailable; resolving the requested item")
        elif container:
            container_key = local_key(container, machine)
            if container_key != key:
                start = await binding.fetch(key)
                if start.type != "track":
                    raise PlaybackDenied
                return await self._create_queue(
                    await binding.fetch(container_key), shuffle, False, offset, start
                )

        item = await binding.fetch(key)
        if queue_match and item.type != "track":
            raise PlaybackDenied
        if item.type in ("playlist", "album", "artist"):
            return await self._create_queue(item, shuffle, False, offset)
        if item.type != "track":
            raise PlaybackDenied
        track = await binding.track(item)
        async with self.provider.mass.players.get_group_and_player_lock(player_id):
            with user_auth_context(await binding.check_access(player_id)):
                self.play_queue_id = None
                self.play_queue_item_ids = {}
                await self.provider.mass.player_queues.play_media(
                    queue_id=player_id, media=track, option=QueueOption.REPLACE, shuffle=shuffle
                )
                binding.check_applied(player_id, [track])
                self._remember_synced_queue(player_id)
                if offset > 0:
                    await self._seek_to_offset_after_playback(player_id, offset)
        return web.Response(status=200)

    async def handle_create_play_queue(self, request: web.Request) -> web.Response:
        """Create a queue under the verified Plex account."""
        if not (uri := request.query.get("uri")):
            return web.Response(status=400, text="Missing 'uri' parameter")
        if not (binding := self._binding):
            raise PlaybackDenied
        machine = binding.client.machineIdentifier
        if binding.userid and not (
            request.query.get("machineIdentifier")
            or request.query.get("source")
            or uri.startswith(f"server://{machine}/")
        ):
            raise PlaybackDenied
        raw_offset = request.query.get("offset", "0")
        if not re.fullmatch("[0-9]{1,12}", raw_offset):
            return web.Response(status=400, text="Invalid offset")
        item = await binding.fetch(local_key(uri, machine))
        start = None
        if key := request.query.get("key"):
            start_key = local_key(key, machine)
            start = item if start_key == item.key else await binding.fetch(start_key)
            if start.type != "track" or (item.type == "track" and item.key != start_key):
                raise PlaybackDenied
        return await self._create_queue(
            item,
            request.query.get("shuffle") == "1",
            request.query.get("continuous") == "1",
            int(raw_offset),
            start,
        )

    async def handle_refresh_play_queue(self, request: web.Request) -> web.Response:
        """Refresh the same owner's queue while preserving current playback."""
        queue_id = request.query.get("playQueueID", "")
        if not re.fullmatch("[0-9]+", queue_id):
            return web.Response(status=400, text="Invalid playQueueID")
        if self.play_queue_id != queue_id:
            return web.Response(status=409, text="Play queue changed")
        if not (player_id := self._ma_player_id) or not (binding := self._binding):
            raise PlaybackDenied
        playqueue = await self._fetch_full_play_queue(queue_id)
        if playqueue is None or not playqueue.items:
            return web.Response(status=404, text="Play queue not found")
        if str(playqueue.playQueueID) != queue_id or (
            playqueue.playQueueVersion and playqueue.playQueueVersion < self.play_queue_version
        ):
            raise PlaybackDenied
        binding.validate_queue(playqueue)
        await binding.check_owner(player_id)
        if not (ma_queue := self.provider.mass.player_queues.get(player_id)):
            return web.Response(status=404, text="MA queue not found")
        self.play_queue_version = playqueue.playQueueVersion or self.play_queue_version + 1
        if ma_queue.current_index is None:
            await self._replace_entire_queue(player_id, playqueue)
        else:
            await self._replace_remaining_queue(player_id, playqueue, ma_queue.current_index)
        self._mirror_shuffle(player_id, playqueue.playQueueShuffled)
        self._remember_synced_queue(player_id)
        return web.Response(status=200)

    async def _create_queue(
        self, item: Any, shuffle: bool, continuous: bool, offset: int, start: Any = None
    ) -> web.Response:
        """Expand containers on PMS so each track is checked against its own section."""
        await wait_for_media_slot()
        playqueue = await asyncio.to_thread(
            WindowedPlayQueue.create,
            self.plex_server,
            item,
            startItem=start,
            shuffle=int(shuffle),
            continuous=int(continuous),
        )
        if playqueue is None or not playqueue.items:
            return web.Response(status=404, text="Empty Plex queue")
        if playqueue.playQueueTotalCount and len(playqueue.items) < min(
            MAX_QUEUE_ITEMS, playqueue.playQueueTotalCount
        ):
            if not self._binding:
                raise PlaybackDenied
            self._binding.validate_queue(playqueue)
            created_id = str(playqueue.playQueueID)
            selected_id = playqueue.playQueueSelectedItemID
            version = playqueue.playQueueVersion
            playqueue = await self._fetch_full_play_queue(created_id)
            if playqueue is None or not playqueue.items:
                return web.Response(status=404, text="Empty Plex queue")
            if (
                str(playqueue.playQueueID) != created_id
                or playqueue.playQueueSelectedItemID != selected_id
                or playqueue.playQueueVersion != version
            ):
                raise PlaybackDenied
        self._cap_playqueue_items(playqueue, list(playqueue.items))
        requested = start.key if start is not None else item.key if item.type == "track" else None
        return await self._start_queue(playqueue, shuffle, offset, requested)

    async def _start_queue(
        self, playqueue: PlayQueue, shuffle: bool, offset: int, requested: str | None = None
    ) -> web.Response:
        """Play the selection immediately and append the verified window in Plex order."""
        if not (player_id := self._ma_player_id) or not (binding := self._binding):
            raise PlaybackDenied
        binding.validate_queue(playqueue)
        selected = self._selected_item_index(playqueue)
        item = playqueue.items[selected]
        if requested and item.key != requested:
            # Legacy clients can name the album or playlist rather than its selection.
            # Require that exact container as the origin, not just any playable track.
            origin = playqueue.playQueueSourceURI or ""
            if local_key(origin, binding.client.machineIdentifier) != requested or (
                await binding.fetch(requested)
            ).type not in ("album", "artist", "playlist"):
                raise PlaybackDenied
        track = await binding.track(item)
        _, item_id = plex_item_fields(item)
        self.play_queue_id = str(playqueue.playQueueID)
        self.play_queue_version = playqueue.playQueueVersion or 1
        self.play_queue_item_ids = {0: item_id} if item_id else {}

        # Even shuffled queues arrive in playback order. Re-expanding a playlist
        # through one source would assign every section to that source's account.
        queues = self.provider.mass.player_queues
        async with self.provider.mass.players.get_group_and_player_lock(player_id):
            with user_auth_context(await binding.check_access(player_id)):
                await queues.play_media(
                    queue_id=player_id, media=track, option=QueueOption.REPLACE, shuffle=False
                )
                binding.check_applied(player_id, [track])
                items = queues.items(player_id)
                if offset > 0:
                    await self._seek_to_offset_after_playback(player_id, offset)
        effective_shuffle = playqueue.playQueueShuffled or shuffle
        if items and len(playqueue.items) > 1:
            self.provider.mass.create_task(
                self._load_remaining_queue_tracks(
                    player_id,
                    playqueue,
                    selected,
                    effective_shuffle,
                    binding,
                    items[0].queue_item_id,
                )
            )
        else:
            self._mirror_shuffle(player_id, effective_shuffle)
            self._remember_synced_queue(player_id)
        return web.Response(status=200)

    def _mirror_shuffle(self, player_id: str, enabled: bool) -> None:
        """Display Plex's shuffle state without reshuffling its already ordered queue."""
        queues = self.provider.mass.player_queues
        if (queue := queues.get(player_id)) and queue.shuffle_enabled != enabled:
            queue.shuffle_enabled = enabled
            queue.smart_shuffle_active = queues.is_smart_shuffle_active(queue)
            queues.signal_update(player_id)

    async def _fetch_full_play_queue(
        self, queue_id: str, *, claim: bool = False
    ) -> PlayQueue | None:
        """
        Fetch a PlayQueue, paginating past the server's per-request window cap.

        The Plex server caps each response to ~200 items regardless of the requested
        window size. We use playQueueTotalCount to detect truncation and keep fetching
        forward pages until we hold :data:`MAX_QUEUE_ITEMS` items counting from the
        selected item, or the queue is exhausted.

        :param queue_id: The Plex PlayQueue ID to fetch.
        :param claim: Transfer control only for a verified account's initial handoff.
        :return: A PlayQueue whose items list contains the tracks (capped), or None.
        """
        page_size = 200
        plex_server = self.plex_server

        def fetch_initial() -> PlayQueue:
            return WindowedPlayQueue.get(
                plex_server, playQueueID=queue_id, own=claim, window=page_size
            )

        await wait_for_media_slot()
        playqueue = await asyncio.to_thread(fetch_initial)

        # Avoid truthiness checks on the PlayQueue object: plexapi's __len__ returns
        # playQueueTotalCount, which is None for track-radio (and other on-the-fly)
        # queues, so `not playqueue` would raise a TypeError.
        if playqueue is None or not playqueue.items:
            return playqueue

        all_items = list(playqueue.items)
        seen_ids = {vars(item).get("playQueueItemID") for item in all_items}
        if None in seen_ids or len(seen_ids) != len(all_items):
            raise PlaybackDenied

        # Anchor pagination and capping on the selected item rather than the queue head,
        # so a selection past MAX_QUEUE_ITEMS is never truncated away.
        anchor = self._selected_item_anchor(
            all_items, getattr(playqueue, "playQueueSelectedItemID", None)
        )

        # playQueueTotalCount is absent for track-radio queues; fall back to the
        # number of items we already have so pagination simply stops.
        total_count = playqueue.playQueueTotalCount or len(all_items)
        target_count = min(total_count, anchor + MAX_QUEUE_ITEMS)
        while len(all_items) < target_count:
            last_id = all_items[-1].playQueueItemID

            def fetch_next(_last_id: int = last_id) -> PlayQueue | None:
                # includeBefore=False — only items strictly after center are returned.
                try:
                    return WindowedPlayQueue.get(
                        plex_server,
                        playQueueID=queue_id,
                        own=False,
                        center=_last_id,
                        window=page_size,
                        includeBefore=False,
                    )
                except IndexError, TypeError:
                    # plexapi resolves selectedItem by indexing the returned window with
                    # the queue-absolute selected offset, which can fall outside a
                    # forward-only page; treat such a page as the end of pagination.
                    return None

            try:
                await wait_for_media_slot()
                next_page = await asyncio.to_thread(fetch_next)
            except NotFound:
                # The initial queue existed. Never reinterpret a lost continuation
                # as permission to start a different, standalone item.
                raise PlaybackDenied from None
            if next_page is None or not next_page.items:
                break
            if any(
                getattr(next_page, field, None) != getattr(playqueue, field, None)
                for field in ("playQueueID", "playQueueVersion")
            ):
                raise PlaybackDenied

            new_items = [
                i for i in next_page.items if vars(i).get("playQueueItemID") not in seen_ids
            ]
            if any(not vars(i).get("playQueueItemID") for i in new_items):
                raise PlaybackDenied
            if not new_items:
                break

            all_items.extend(new_items)
            seen_ids.update(i.playQueueItemID for i in new_items)

        self._cap_playqueue_items(playqueue, all_items)
        return playqueue

    @staticmethod
    def _selected_item_anchor(items: list[Any], selected_id: int | None) -> int:
        """Return the index of the item matching selected_id, or 0 if absent/not found."""
        if selected_id is not None:
            for index, item in enumerate(items):
                if getattr(item, "playQueueItemID", None) == selected_id:
                    return index
        return 0

    @staticmethod
    def _cap_to_selected_window(
        all_items: list[Any], anchor: int, selected_offset: int | None
    ) -> list[Any]:
        """Cap items to MAX_QUEUE_ITEMS, keeping the selected item and what follows."""
        tail = all_items[anchor : anchor + MAX_QUEUE_ITEMS]
        room = MAX_QUEUE_ITEMS - len(tail)
        # Only fill from the head when this window is known to start at the true queue
        # head (offset 0 == anchor); otherwise all_items[0] is just an earlier page item.
        if room > 0 and selected_offset is not None and selected_offset == anchor:
            head = all_items[: min(room, anchor)]
        else:
            head = []
        return head + tail

    def _cap_playqueue_items(self, playqueue: PlayQueue, all_items: list[Any]) -> None:
        """Cap items around the selected item and patch them onto the PlayQueue."""
        if len(all_items) > MAX_QUEUE_ITEMS:
            anchor = self._selected_item_anchor(
                all_items, getattr(playqueue, "playQueueSelectedItemID", None)
            )
            selected_offset = getattr(playqueue, "playQueueSelectedItemOffset", None)
            capped_items = self._cap_to_selected_window(all_items, anchor, selected_offset)
            LOGGER.info(
                "Capping Plex play queue from %d to %d items", len(all_items), len(capped_items)
            )
            all_items = capped_items

        # Patch the cached items property on the PlayQueue object.
        playqueue.__dict__["items"] = all_items

    def _selected_item_index(self, playqueue: PlayQueue) -> int:
        """Return the selected item's index within the fetched queue window."""
        selected_id = getattr(playqueue, "playQueueSelectedItemID", None)
        if selected_id is not None:
            for index, item in enumerate(playqueue.items):
                if getattr(item, "playQueueItemID", None) == selected_id:
                    return index
        selected_offset = getattr(playqueue, "playQueueSelectedItemOffset", 0) or 0
        return selected_offset if 0 <= selected_offset < len(playqueue.items) else 0
