"""
Queue synchronisation logic for Plex remote control.

Handles background queue loading, MA→Plex sync, and MA event handlers.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from music_assistant_models.enums import PlaybackState, QueueOption
from music_assistant_models.errors import InsufficientPermissions
from plexapi.exceptions import BadRequest

from music_assistant.controllers.webserver.helpers.auth_middleware import user_auth_context

from .access import PlaybackBinding, PlaybackDenied, public_source, wait_for_media_slot
from .parsing import PLEX_FETCH_ERRORS, plex_item_fields, plex_key_for_item
from .queue_client import WindowedPlayQueue

if TYPE_CHECKING:
    from music_assistant_models.event import MassEvent
    from music_assistant_models.media_items import ItemMapping, MediaItemType, Track
    from plexapi.playqueue import PlayQueue

    from music_assistant.providers.plex import PlexProvider

LOGGER = logging.getLogger(__name__)

# items fetched on each side of the selected track to map a newly created play queue
CREATED_QUEUE_WINDOW = 200


class QueueSyncMixin:
    """Mixin providing queue synchronisation between MA and Plex."""

    _binding: PlaybackBinding | None = None
    _bound_item_ids: tuple[str, ...] = ()

    if TYPE_CHECKING:
        provider: PlexProvider

        @property
        def plex_server(self) -> Any:
            """Return this queue's Plex client."""
            ...

        _ma_player_id: str | None
        _updating_from_plex: bool
        play_queue_id: str | None
        play_queue_version: int
        play_queue_item_ids: dict[int, int]
        _last_synced_ma_queue_length: int
        _last_synced_ma_queue_keys: list[str]
        _queue_sync_lock: asyncio.Lock

        async def _broadcast_timeline(self) -> None: ...

        def _mirror_shuffle(self, player_id: str, enabled: bool) -> None: ...

        def _set_reporters(self, sources: tuple[PlexProvider, ...]) -> None: ...

        def _selected_item_index(self, playqueue: PlayQueue) -> int: ...

    def _collect_synced_keys(self, player_id: str) -> list[str]:
        """
        Return Plex item_id keys for every track currently in the MA queue.

        :param player_id: The Music Assistant player ID.
        :return: Ordered list of Plex item IDs matching the current MA queue.
        """
        synced_keys = []
        for item in self.provider.mass.player_queues.items(player_id):
            if key := self._queue_key(item.media_item):
                synced_keys.append(key)
        return synced_keys

    def _queue_key(self, item: Any) -> str | None:
        """Mirror only mappings belonging to the active Plex account."""
        if self._binding:
            return self._binding.key_for(item)
        return plex_key_for_item(item, self.provider.instance_id)

    def _item_ids(self, player_id: str) -> tuple[str, ...]:
        """Identify the MA queue generation even if a replacement repeats the same tracks."""
        queues = self.provider.mass.player_queues
        queue = queues.get(player_id)
        if queue is None:
            return ()
        return tuple(item.queue_item_id for item in queues.items(player_id, limit=queue.items))

    def _check_snapshot(self, player_id: str) -> None:
        """Reject stale controls or a refresh prepared against a different MA queue."""
        if self._bound_item_ids and self._item_ids(player_id) != self._bound_item_ids:
            raise PlaybackDenied

    def _remember_synced_queue(self, player_id: str, keys: list[str] | None = None) -> list[str]:
        """
        Snapshot the current MA queue keys as the last state synced to Plex.

        :param player_id: The Music Assistant player ID.
        :param keys: Pre-collected keys to store (avoids recomputing); collected if None.
        :return: The stored Plex keys, so callers can reuse them.
        """
        synced_keys = self._collect_synced_keys(player_id) if keys is None else keys
        self._last_synced_ma_queue_length = len(synced_keys)
        self._last_synced_ma_queue_keys = synced_keys
        self._bound_item_ids = self._item_ids(player_id)
        return synced_keys

    async def _load_remaining_queue_tracks(
        self,
        player_id: str,
        playqueue: PlayQueue,
        selected_offset: int,
        shuffle: bool,
        binding: PlaybackBinding,
        anchor: str,
    ) -> None:
        """
        Load remaining tracks from play queue in the background.

        :param player_id: The Music Assistant player ID.
        :param playqueue: The Plex play queue.
        :param selected_offset: The offset of the track that's already playing.
        :param shuffle: Whether shuffle is enabled.
        :param binding: Account and sections that authorized the original selection.
        :param anchor: MA queue item id created by this play request.
        """
        try:
            remaining_items = []

            for i in range(selected_offset + 1, len(playqueue.items)):
                remaining_items.append((i, playqueue.items[i]))

            for i in range(selected_offset):
                remaining_items.append((i, playqueue.items[i]))

            if not remaining_items:
                LOGGER.debug("No remaining tracks to load")
                return

            async def fetch_track(plex_idx: int, item: Any) -> tuple[int, Track | None, int | None]:
                """Fetch a single track from Plex."""
                track_key, play_queue_item_id = plex_item_fields(item)
                if track_key:
                    try:
                        track = await binding.track(item)
                        return plex_idx, track, play_queue_item_id
                    except InsufficientPermissions, BadRequest:
                        raise
                    except PLEX_FETCH_ERRORS as e:
                        LOGGER.debug("Could not fetch track %s: %s", track_key, type(e).__name__)
                return plex_idx, None, None

            # Cancel outstanding work (including requests waiting on the throttler)
            # on an access refusal instead of leaving it running after the append ends.
            async with asyncio.TaskGroup() as group:
                fetch_tasks = [
                    group.create_task(fetch_track(idx, item)) for idx, item in remaining_items
                ]

            tracks_to_add: list[MediaItemType | ItemMapping | str] = []
            mappings = {}
            for task in fetch_tasks:
                _plex_idx, track, play_queue_item_id = task.result()
                if track:
                    ma_idx = len(tracks_to_add) + 1  # +1 because first track is already queued
                    tracks_to_add.append(track)
                    if play_queue_item_id:
                        mappings[ma_idx] = play_queue_item_id

            async with (
                self._queue_sync_lock,
                self.provider.mass.players.get_group_and_player_lock(player_id),
            ):
                if self._binding is not binding or self.play_queue_id != str(playqueue.playQueueID):
                    return
                user = await binding.check_owner(player_id)
                items = self.provider.mass.player_queues.items(player_id)
                if len(items) != 1 or items[0].queue_item_id != anchor:
                    return
                if not tracks_to_add:
                    LOGGER.warning("No valid remaining tracks found in play queue")
                    return
                LOGGER.info("Adding %s remaining tracks to queue", len(tracks_to_add))

                # Guard against the ADD firing QUEUE_ITEMS_UPDATED before we update
                # _last_synced_ma_queue_keys, which would trigger a spurious MA→Plex sync.
                self._updating_from_plex = True
                try:
                    with user_auth_context(user):
                        await self.provider.mass.player_queues.play_media(
                            queue_id=player_id,
                            media=tracks_to_add,
                            option=QueueOption.ADD,
                            shuffle=False,
                        )
                        binding.check_applied(player_id, tracks_to_add, 1)

                    self.play_queue_item_ids.update(mappings)
                    self._remember_synced_queue(player_id)
                    self._mirror_shuffle(player_id, shuffle)
                finally:
                    self._updating_from_plex = False

                LOGGER.info(
                    "Successfully loaded %s remaining tracks (total queue: %s tracks)",
                    len(tracks_to_add),
                    self._last_synced_ma_queue_length,
                )
        except Exception as err:  # noqa: BLE001 - isolate background failures without logging URLs
            LOGGER.warning("Could not append Plex queue (%s)", type(err).__name__)

    async def _replace_entire_queue(self, player_id: str, playqueue: PlayQueue) -> None:
        """
        Replace the entire MA queue from a Plex play queue.

        :param player_id: The Music Assistant player ID.
        :param playqueue: The Plex play queue to load.
        """
        if not (binding := self._binding):
            raise PlaybackDenied
        selected = self._selected_item_index(playqueue)
        items = playqueue.items[selected:] + playqueue.items[:selected]
        # Resolve the whole refresh before replacing anything. In particular a
        # missing selection must not start the track that happened to follow it.
        all_tracks: list[MediaItemType | ItemMapping | str] = [
            await binding.track(item) for item in items
        ]
        queues = self.provider.mass.player_queues
        async with self.provider.mass.players.get_group_and_player_lock(player_id):
            user = await binding.check_owner(player_id)
            self._check_snapshot(player_id)
            if (queue := queues.get(player_id)) is None or queue.current_index is not None:
                raise PlaybackDenied
            with user_auth_context(user):
                await queues.play_media(
                    queue_id=player_id, media=all_tracks, option=QueueOption.REPLACE, shuffle=False
                )
                binding.check_applied(player_id, all_tracks)
            self.play_queue_item_ids = {i: item.playQueueItemID for i, item in enumerate(items)}

    def _plex_index_of(self, playqueue: PlayQueue, ma_index: int) -> int | None:
        """
        Return where the MA queue item at ``ma_index`` sits in the fetched Plex queue.

        :param playqueue: The Plex play queue.
        :param ma_index: An index into the Music Assistant queue.
        :return: The index within ``playqueue.items``, or None if that item is absent.
        """
        item_id = self.play_queue_item_ids.get(ma_index)
        if item_id is None:
            return None
        for index, item in enumerate(playqueue.items):
            if plex_item_fields(item)[1] == item_id:
                return index
        return None

    def _wrap_boundary_index(self, playqueue: PlayQueue, base_index: int) -> int | None:
        """
        Return the Plex index at which the MA queue wraps back to its own start.

        :param playqueue: The Plex play queue.
        :param base_index: The last MA queue index that survives the replace.
        :return: The index within ``playqueue.items``, or None if it cannot be determined.
        """
        if (origin := self._plex_index_of(playqueue, 0)) is not None:
            return origin

        # A truncated response cannot tell a removed track from one that merely fell
        # outside it, so leave the boundary unknown. Otherwise the track playback began
        # on is gone from the queue and the boundary moves up to the earliest item MA
        # still holds that Plex does list.
        total = getattr(playqueue, "playQueueTotalCount", None)
        if total is not None and len(playqueue.items) < total:
            return None

        for ma_index in range(1, base_index + 1):
            if (index := self._plex_index_of(playqueue, ma_index)) is not None:
                return index
        return None

    def _replace_next_base_index(self, player_id: str, current_index: int) -> int:
        """
        Return the last MA queue index that a REPLACE_NEXT will keep.

        :param player_id: The Music Assistant player ID.
        :param current_index: The current track index in the MA queue.
        :return: The index of the last item that survives the replace.
        """
        # REPLACE_NEXT inserts after the track the player already holds rather than the playing
        # one, so a player handed its next track keeps one item more than current_index.
        queue = self.provider.mass.player_queues.get(player_id)
        if (
            queue is not None
            and queue.state in (PlaybackState.PLAYING, PlaybackState.PAUSED)
            and queue.index_in_buffer is not None
            and (boundary_index := self.provider.mass.player_queues.committed_index(player_id))
            is not None
        ):
            return boundary_index
        return current_index

    async def _replace_remaining_queue(
        self, player_id: str, playqueue: PlayQueue, current_index: int
    ) -> None:
        """
        Replace only items after the current track.

        :param player_id: The Music Assistant player ID.
        :param playqueue: The Plex play queue to load.
        :param current_index: The current track index in the MA queue.
        """
        if not (binding := self._binding):
            raise PlaybackDenied
        base_index = self._replace_next_base_index(player_id, current_index)

        # MA positions are not Plex positions: the MA queue is a rotation of the Plex one
        # and the server may return only a window of it. So walk forward from the item MA
        # keeps last, stopping where the queue wraps.
        anchor = self._plex_index_of(playqueue, base_index)
        if anchor is None:
            anchor = self._selected_item_index(playqueue)
        origin = self._wrap_boundary_index(playqueue, base_index)

        items = playqueue.items
        if origin is None:
            remaining_items = items[anchor + 1 :]
        else:
            count = (origin - anchor - 1) % len(items)
            remaining_items = [items[(anchor + 1 + i) % len(items)] for i in range(count)]

        remaining_tracks: list[MediaItemType | ItemMapping | str] = [
            await binding.track(item) for item in remaining_items
        ]
        queues = self.provider.mass.player_queues
        async with self.provider.mass.players.get_group_and_player_lock(player_id):
            user = await binding.check_owner(player_id)
            self._check_snapshot(player_id)
            if (
                (queue := queues.get(player_id)) is None
                or queue.current_index != current_index
                or self._replace_next_base_index(player_id, current_index) != base_index
            ):
                raise PlaybackDenied
            with user_auth_context(user):
                if remaining_tracks:
                    await queues.play_media(
                        queue_id=player_id,
                        media=remaining_tracks,
                        option=QueueOption.REPLACE_NEXT,
                        shuffle=False,
                    )
                else:
                    # play_media([]) is not a replacement. Delete the editable tail
                    # through MA so its buffer and permission checks still apply.
                    for index in range(queue.items - 1, base_index, -1):
                        queues.delete_item(player_id, index)
                binding.check_applied(player_id, remaining_tracks, base_index + 1)
            # REPLACE_NEXT drops every item after the buffered one, so their ids go with
            # them; rebuild the map so it stays keyed by MA index.
            self.play_queue_item_ids = {
                index: item_id
                for index, item_id in self.play_queue_item_ids.items()
                if index <= base_index
            }
            self.play_queue_item_ids.update(
                (index, item.playQueueItemID)
                for index, item in enumerate(remaining_items, base_index + 1)
            )
            LOGGER.info(
                "Replaced %s tracks after queue index %s", len(remaining_tracks), base_index
            )

    async def _resolve_plex_items(
        self, player_id: str, binding: PlaybackBinding
    ) -> tuple[list[int], list[Any]]:
        """Resolve the Plex portion of one queue without falling back to a different account."""
        queue_items = self.provider.mass.player_queues.items(player_id)

        async def fetch_plex_item(plex_key: str, media: Any) -> Any:
            """Fetch a single Plex item."""
            try:
                track = await binding.fetch(plex_key)
                source = binding.source_for(track)
                if (
                    track.type != "track"
                    or plex_key_for_item(media, source.instance_id) != plex_key
                ):
                    return None
                return track
            except PLEX_FETCH_ERRORS as err:
                LOGGER.warning(
                    "Could not resolve Plex queue item for player %s (%s)",
                    self._ma_player_id,
                    type(err).__name__,
                )
                return None

        fetch_tasks = []
        plex_positions = []
        for index, item in enumerate(queue_items):
            if plex_key := self._queue_key(item.media_item):
                fetch_tasks.append(fetch_plex_item(plex_key, item.media_item))
                plex_positions.append(index)

        fetched_items = await asyncio.gather(*fetch_tasks)
        if any(item is None for item in fetched_items):
            return [], []
        return plex_positions, list(fetched_items)

    async def _create_plex_playqueue_from_ma(self) -> bool:
        """Create a Plex PlayQueue and report whether its mappings were synchronized."""
        if not (player_id := self._ma_player_id):
            return False
        if not (ma_queue := self.provider.mass.player_queues.get(player_id)):
            return False
        binding = self._binding
        snapshot = self._item_ids(player_id)

        async def check_snapshot() -> None:
            """Do not post or install IDs for a different listener's queue."""
            if binding:
                await binding.check_owner(player_id)
            elif not self._public_queue(player_id):
                raise PlaybackDenied
            if self._binding is not binding or snapshot != self._item_ids(player_id):
                raise PlaybackDenied

        source_binding = binding or PlaybackBinding(None, (self.provider,), self.plex_server)
        plex_positions, plex_items = await self._resolve_plex_items(player_id, source_binding)

        if not plex_items:
            LOGGER.debug("No Plex tracks in MA queue, skipping PlayQueue creation")
            return False

        start_item = None
        if ma_queue.current_index in plex_positions:
            start_item = plex_items[plex_positions.index(ma_queue.current_index)]

        plex_server = self.plex_server

        def create_queue() -> PlayQueue:
            return WindowedPlayQueue.create(
                plex_server,
                items=plex_items,
                startItem=start_item,
                shuffle=0,
                continuous=1,
            )

        try:
            await wait_for_media_slot()
            await check_snapshot()
            playqueue = await asyncio.to_thread(create_queue)

            # `if playqueue:` would route through plexapi's __len__ (playQueueTotalCount),
            # which can be None for continuous/radio queues, so test identity instead.
            if playqueue is not None and playqueue.items:
                source_binding.validate_queue(playqueue)
                self._check_created_items(playqueue, plex_items)
                total_count = playqueue.playQueueTotalCount
                if total_count and len(playqueue.items) < total_count:
                    # the create response only holds a window of the queue
                    await wait_for_media_slot()
                    await check_snapshot()
                    playqueue = await self._expand_created_queue(playqueue)
                    source_binding.validate_queue(playqueue)
                    self._check_created_items(playqueue, plex_items)

                await check_snapshot()
                item_ids = self._play_queue_item_ids_by_position(playqueue)
                if binding:
                    binding.reconcile_mirror(player_id, plex_positions, plex_items, item_ids)
                self.play_queue_id = str(playqueue.playQueueID)
                self.play_queue_version = playqueue.playQueueVersion
                self.play_queue_item_ids = {
                    plex_positions[index]: item_id
                    for index, item_id in item_ids.items()
                    if index < len(plex_positions)
                }

                LOGGER.info(
                    "Created Plex PlayQueue %s for player %s with %s tracks",
                    self.play_queue_id,
                    self._ma_player_id,
                    len(plex_items),
                )
                return True
        except Exception as err:  # noqa: BLE001 - any uncertain POST invalidates the old IDs
            # A POST may already have replaced the previous queue before a follow-up
            # GET fails. Never advertise old or partially installed queue identifiers.
            LOGGER.warning(
                "Could not synchronize Plex queue for player %s (%s); "
                "leaving queue eligible for a later sync",
                self._ma_player_id,
                type(err).__name__,
            )
        self.play_queue_id = None
        self.play_queue_item_ids = {}
        return False

    def _check_created_items(self, queue: PlayQueue, requested: list[Any]) -> None:
        """Reject a PMS window that would report another edition at an MA index."""
        start = (queue.playQueueSelectedItemOffset or 0) - self._selected_item_index(queue)
        for index, item in enumerate(queue.items, start):
            if (
                index < 0
                or index >= len(requested)
                or item.key != requested[index].key
                or item.librarySectionID != requested[index].librarySectionID
            ):
                raise PlaybackDenied

    async def _expand_created_queue(self, created: PlayQueue) -> PlayQueue:
        """Read back only the queue just created for this player."""
        queue = await asyncio.to_thread(
            WindowedPlayQueue.get,
            self.plex_server,
            playQueueID=created.playQueueID,
            own=False,
            window=CREATED_QUEUE_WINDOW,
        )
        if (
            queue.playQueueID != created.playQueueID
            or queue.playQueueVersion != created.playQueueVersion
            or queue.playQueueSelectedItemID != created.playQueueSelectedItemID
            or not queue.items
        ):
            raise PlaybackDenied
        return queue

    def _play_queue_item_ids_by_position(self, playqueue: PlayQueue) -> dict[int, int]:
        """Map each queue position in a (windowed) play queue to its playQueueItemID."""
        selected_offset = getattr(playqueue, "playQueueSelectedItemOffset", 0) or 0
        window_start = selected_offset - self._selected_item_index(playqueue)
        item_ids: dict[int, int] = {}
        for i, item in enumerate(playqueue.items):
            _, play_queue_item_id = plex_item_fields(item)
            if play_queue_item_id is not None and window_start + i >= 0:
                item_ids[window_start + i] = play_queue_item_id
        return item_ids

    async def _sync_initial_queue_to_plex(self) -> None:
        """
        Mirror an already-loaded MA queue to a Plex PlayQueue on startup.

        When the plugin starts the MA player may already have an active queue. Creating
        the matching Plex PlayQueue immediately makes that queue visible and controllable
        from Plex apps without waiting for the next queue change. No-op if the queue is
        empty.
        """
        await self._sync_ma_queue_to_plex()

    async def _check_mirror_owner(self, binding: PlaybackBinding, player_id: str) -> None:
        """End the old Plex session on MA replacement, even for the same MA user."""
        await binding.check_owner(player_id)
        if not set(self._bound_item_ids).intersection(self._item_ids(player_id)):
            raise PlaybackDenied

    def _public_queue(self, player_id: str) -> bool:
        """Require a whole-home source and anonymous playback for unbound mirroring."""
        queues = self.provider.mass.player_queues
        data = queues.queue_data_or_none(player_id)
        return bool(
            data
            and data.userid is None
            and public_source(self.provider)
            and not any(item.userid for item in data.items)
        )

    async def _sync_ma_queue_to_plex(self) -> None:
        """Serialize this player's synchronization and remember only successful snapshots."""
        async with self._queue_sync_lock:
            if not self._ma_player_id or self._updating_from_plex:
                return
            if self._binding:
                try:
                    await self._check_mirror_owner(self._binding, self._ma_player_id)
                except PlaybackDenied:
                    self._binding = None
                    self._bound_item_ids = ()
                    self._set_reporters((self.provider,))
                    self.play_queue_id = None
                    self.play_queue_item_ids = {}
                    self._last_synced_ma_queue_keys = []
                    self._last_synced_ma_queue_length = 0
                    return
            elif not self._public_queue(self._ma_player_id):
                # Startup and reconnect carry no proof that the speaker's linked
                # provider is the listener. Wait for an authenticated selection.
                self.play_queue_id = None
                self.play_queue_item_ids = {}
                self._bound_item_ids = ()
                self._last_synced_ma_queue_length = 0
                self._last_synced_ma_queue_keys = []
                return
            if not self.provider.mass.player_queues.items(self._ma_player_id):
                return
            current_keys = self._collect_synced_keys(self._ma_player_id)
            if (
                len(current_keys) == self._last_synced_ma_queue_length
                and current_keys == self._last_synced_ma_queue_keys
                and self._bound_item_ids == self._item_ids(self._ma_player_id)
            ):
                return
            if await self._create_plex_playqueue_from_ma():
                self._remember_synced_queue(self._ma_player_id, current_keys)
            else:
                self.play_queue_id = None
                self.play_queue_item_ids = {}
                self._last_synced_ma_queue_length = -1
                self._last_synced_ma_queue_keys = []

    async def _handle_state_event(self, event: MassEvent) -> None:
        """Forward an MA player/queue state change to the subscribed Plex controllers."""
        if not self._ma_player_id or event.object_id != self._ma_player_id:
            return

        if self._updating_from_plex:
            return

        try:
            await self._broadcast_timeline()
        except Exception as e:  # noqa: BLE001 - isolate event bus from failed broadcasts
            LOGGER.debug("Error handling state event: %s", type(e).__name__)

    async def _handle_queue_items_updated(self, event: MassEvent) -> None:
        """Handle queue items being added/removed/reordered."""
        if not self._ma_player_id or event.object_id != self._ma_player_id:
            return

        if self._updating_from_plex:
            return

        await self._sync_ma_queue_to_plex()

        try:
            await self._broadcast_timeline()
        except Exception as e:  # noqa: BLE001 - isolate event bus from failed broadcasts
            LOGGER.debug("Error broadcasting timeline: %s", type(e).__name__)
