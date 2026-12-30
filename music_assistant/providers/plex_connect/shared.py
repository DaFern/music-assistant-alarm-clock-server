"""Speaker-local operations on a verified, already active Plex queue."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING
from urllib.parse import urlparse
from xml.etree.ElementTree import Element, SubElement, tostring

from aiohttp import web
from music_assistant_models.enums import PlaybackState, RepeatMode
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import Track

from music_assistant.constants import ATTR_ANNOUNCEMENT_IN_PROGRESS
from music_assistant.helpers.family_mode import blocked_item
from music_assistant.helpers.provider_access import source_owner

from .access import PlaybackDenied, credential_present

if TYPE_CHECKING:
    from music_assistant_models.auth import User
    from music_assistant_models.queue_item import QueueItem

    from .access import AppliedTrack, PlaybackBinding
    from .server import PlexRemoteControlServer


# Never evict a used command and allow it to be replayed against a replacement.
# This is a duplicate filter, not controller authentication.
_COMMAND_LIMIT = 65_536


class SharedRequest:
    """Pin the intended generation and current item before waiting for any lock."""

    def __init__(
        self,
        server: PlexRemoteControlServer,
        binding: PlaybackBinding,
        player_id: str,
        command: str,
        request: web.Request,
    ) -> None:
        """Snapshot the receiver before a competing command can replace its queue."""
        self.server = server
        self.binding = binding
        self.player_id = player_id
        self.command = command
        self.mass = server.provider.mass
        self.bound_ids = server._bound_item_ids
        self.ids = tuple(binding.applied)
        self.revision = (server.play_queue_id, server.play_queue_version)
        self.command_id = request.query.get("commandID", "0")
        self.offset = request.query.get("offset", "")
        self.key = request.query.get("key", "")
        self.parameters = {
            k: request.query[k] for k in ("volume", "repeat", "shuffle") if k in request.query
        }
        self._validate_request(request)
        data = self.mass.player_queues.queue_data_or_none(player_id)
        if not data or data.queue.current_index is None or not data.queue.current_item:
            raise PlaybackDenied
        self.data = data
        self.queue = data.queue
        self.index = data.queue.current_index
        self.item = data.queue.current_item
        self.session = data.session_id
        self.state = self.queue.state
        self._check_player()
        if command != "poll":
            # Reserve before waiting: even a command overtaken by a handoff must
            # not be accepted if it is retransmitted against the new generation.
            replay_key = (command, int(self.command_id))
            if (
                replay_key in server.shared_commands
                or len(server.shared_commands) >= _COMMAND_LIMIT
            ):
                raise PlaybackDenied
            server.shared_commands.add(replay_key)

    async def execute(self) -> web.Response:
        """Run under the receiver, mirror and player locks without assuming an identity."""
        user = await self._check_owner()
        proof = self._check_track(self.item, user)
        if self.command == "poll":
            return self._timeline(proof, user)
        await self._control(user)
        return web.Response(status=200)

    def _validate_request(self, request: web.Request) -> None:
        allowed = {"commandID", "type"}
        if self.command == "poll":
            allowed.update(("includeMetadata", "wait"))
        elif self.command == "seekTo":
            allowed.add("offset")
        elif self.command == "skipTo":
            allowed.add("key")
            if not re.fullmatch(r"(?:/library/metadata/)?[0-9]{1,20}", self.key):
                raise PlaybackDenied
        elif self.command == "setParameters":
            limits = {"volume": 100, "repeat": 2, "shuffle": 1}
            if not self.parameters or any(
                not re.fullmatch(r"[0-9]{1,3}", v) or int(v) > limits[k]
                for k, v in self.parameters.items()
            ):
                raise PlaybackDenied
            allowed.update(limits)
        elif self.command not in {
            "pause",
            "play",
            "stop",
            "skipPrevious",
            "skipNext",
            "stepBack",
            "stepForward",
        }:
            raise PlaybackDenied
        target = "X-Plex-Target-Client-Identifier"
        if (
            request.method != "GET"
            or request.content_length not in (None, 0)
            or "Transfer-Encoding" in request.headers
            or credential_present(request)
            or request.headers.getall(target, [self.server.client_id]) != [self.server.client_id]
            or request.query.get("type", "music") != "music"
            or any(k not in allowed or len(request.query.getall(k)) != 1 for k in request.query)
            or not re.fullmatch(r"[0-9]{1,20}", self.command_id)
            or (self.command != "poll" and "commandID" not in request.query)
        ):
            raise PlaybackDenied

    def _check_player(self) -> None:
        server = self.server
        player = server.player
        if (
            not server.can_share_player(self.player_id)
            or server._binding is not self.binding
            or server.shared_binding is not self.binding
            or server.shared_queue is not self.queue
            or not self.session
            or server.shared_session != self.session
            or server._updating_from_plex
            or not self.binding.identity
            or not self.binding.userid
            or not player
            or player.active_source != self.player_id
            or player.extra_data.get(ATTR_ANNOUNCEMENT_IN_PROGRESS)
            or self.mass.players.get_active_queue(player) is not self.queue
        ):
            raise PlaybackDenied

    async def _check_owner(self) -> User:
        user = await self.binding.check_owner(self.player_id)
        self._check_player()
        data = self.mass.player_queues.queue_data_or_none(self.player_id)
        queue = self.queue
        if (
            not user
            or data is not self.data
            or not data.playback_profile_known
            or data.session_id != self.session
            or data.transitioning
            or data.queue is not queue
            or queue.queue_id != self.player_id
            or not queue.active
            or not queue.available
            or queue.ended
            or queue.is_dynamic
            or queue.extra_attributes.get(ATTR_ANNOUNCEMENT_IN_PROGRESS)
            or queue.state not in (PlaybackState.PLAYING, PlaybackState.PAUSED)
            or queue.state != self.state
            or queue.current_index != self.index
            or queue.current_item is not self.item
            or not self.item.streamdetails
            or not 0 <= self.index < len(self.ids) <= len(self.bound_ids) <= len(data.items)
            or data.items[self.index] is not self.item
            or self.bound_ids is not self.server._bound_item_ids
            or self.revision != (self.server.play_queue_id, self.server.play_queue_version)
            or queue.items != len(data.items)
            or len({item.queue_item_id for item in data.items}) != len(data.items)
            or tuple(self.binding.applied) != self.ids
            or self.bound_ids[: len(self.ids)] != self.ids
            or any(data.items[i].queue_item_id != key for i, key in enumerate(self.bound_ids))
            # Between an Autoplay append and its mirror, keep the previous Plex
            # window usable. Never expose or select the pending tail.
            or any(not item.added_by_autoplay for item in data.items[len(self.ids) :])
        ):
            raise PlaybackDenied
        return user

    def _check_track(self, item: QueueItem, user: User) -> AppliedTrack:
        proof = self.binding.applied.get(item.queue_item_id)
        track = item.media_item
        if (
            not proof
            or proof.player_id != self.player_id
            or item.queue_id != self.player_id
            or item.userid != user.user_id
            or not isinstance(track, Track)
            or not item.available
            or blocked_item(self.mass, self.queue, item)
            or (user.provider_filter and proof.instance not in user.provider_filter)
            or not re.fullmatch(r"/library/metadata/[0-9]+", proof.key)
        ):
            raise PlaybackDenied
        sources = [p for p in self.binding.sources if p._plex_library.key == proof.section]
        if (
            len(sources) != 1
            or sources[0].instance_id != proof.instance
            or sources[0] is not self.mass.get_provider(proof.instance)
            or sources[0]._plex_server.machineIdentifier != proof.machine
            or source_owner(self.mass, proof.instance) != proof.owner
            or self.server.provider._plex_server.machineIdentifier != proof.machine
            or self.mass.get_provider(self.server.provider.instance_id) is not self.server.provider
            or track.provider not in ("library", proof.instance)
            or (track.provider != "library" and track.item_id != proof.key)
            or (item.origin and item.origin.provider_instance not in (None, proof.instance))
            or (item.origin and item.origin.item_id not in (None, proof.key))
            or not any(
                m.available and m.provider_instance == proof.instance and m.item_id == proof.key
                for m in track.provider_mappings
            )
            or (
                item.streamdetails
                and (item.streamdetails.provider, item.streamdetails.item_id)
                != (proof.instance, proof.key)
            )
        ):
            raise PlaybackDenied
        if details := item.streamdetails:
            # The Plex provider keeps the PMS track on the stream. Inspect only
            # already-loaded fields: PlexPartialObject may do I/O on attribute access.
            fields = getattr(details.data, "__dict__", {})
            if fields.get("librarySectionID") != proof.section or fields.get("key") != proof.key:
                raise PlaybackDenied
        self.mass.music.check_item_playable_for_user(track, user)
        return proof

    def _timeline(self, proof: AppliedTrack, user: User) -> web.Response:
        """Supply Companion's active queue references for Plexamp's own PMS lookup."""
        track = self.item.media_item
        player = self.server.player
        if not isinstance(track, Track) or not player:
            raise PlaybackDenied
        duration = round((self.item.duration or 0) * 1000)
        controls = ["volume", "repeat", "shuffle", "playPause", "stop"]
        if (
            duration
            and self.state == PlaybackState.PLAYING
            and self.item.streamdetails
            and self.item.streamdetails.allow_seek
        ):
            controls.extend(("seekTo", "stepBack", "stepForward"))
        for step, command in ((-1, "skipPrevious"), (1, "skipNext")):
            if 0 <= (index := self.index + step) < len(self.ids):
                try:
                    self._check_track(self.data.items[index], user)
                except PlaybackDenied, MediaNotFoundError:
                    continue
                controls.append(command)
        endpoint = urlparse(self.server.provider._baseurl)
        root = Element("MediaContainer", commandID=self.command_id)
        timeline = SubElement(
            root,
            "Timeline",
            type="music",
            state=self.state.value,
            title=track.name,
            machineIdentifier=proof.machine,
            ratingKey=proof.key.rsplit("/", 1)[1],
            key=proof.key,
            address=endpoint.hostname or "",
            port=str(endpoint.port or (443 if endpoint.scheme == "https" else 32400)),
            protocol=endpoint.scheme,
            volume=str(int(player.group_volume or 0)),
            shuffle=str(int(self.queue.shuffle_enabled)),
            repeat=str({RepeatMode.ONE: 1, RepeatMode.ALL: 2}.get(self.queue.repeat_mode, 0)),
            duration=str(duration),
            time=str(max(0, round(self.queue.corrected_elapsed_time * 1000))),
            controllable=",".join(controls),
        )
        if queue_id := self.server.play_queue_id:
            timeline.set("playQueueID", queue_id)
            timeline.set("playQueueVersion", str(self.server.play_queue_version))
            timeline.set("containerKey", f"/playQueues/{queue_id}")
            if item_id := self.server.play_queue_item_ids.get(self.index):
                timeline.set("playQueueItemID", str(item_id))
        for kind in ("video", "photo"):
            SubElement(root, "Timeline", type=kind, state="stopped")
        return web.Response(
            text=tostring(root, encoding="unicode"),
            content_type="text/xml",
            headers={
                "X-Plex-Client-Identifier": self.server.client_id,
                "Access-Control-Expose-Headers": "X-Plex-Client-Identifier",
                "Access-Control-Allow-Origin": "*",
                "Cache-Control": "no-store",
            },
        )

    async def _control(self, user: User) -> None:
        queues = self.mass.player_queues
        if self.command == "pause" and self.state == PlaybackState.PLAYING:
            await queues.pause(self.player_id)
        elif self.command == "play" and self.state == PlaybackState.PAUSED:
            if queues.has_lost_paused_stream(self.player_id):
                raise PlaybackDenied
            await queues.unpause_current(self.player_id)
        elif self.command == "stop":
            await queues.stop(self.player_id)
            self.server.withdraw_sharing()
        elif self.command == "setParameters":
            for key, value in self.parameters.items():
                self._check_track(self.item, await self._check_owner())
                if key == "volume":
                    await self.mass.players.cmd_volume_set(self.player_id, int(value))
                elif key == "repeat":
                    mode = (RepeatMode.OFF, RepeatMode.ONE, RepeatMode.ALL)[int(value)]
                    await queues.set_repeat(self.player_id, mode)
                else:
                    await queues.set_shuffle(self.player_id, bool(int(value)))
        else:
            await self._move(user)

    async def _move(self, user: User) -> None:
        position = 0
        index = self.index
        if self.command in ("seekTo", "stepBack", "stepForward"):
            if (
                self.state != PlaybackState.PLAYING
                or not self.item.streamdetails
                or not self.item.streamdetails.allow_seek
                or not self.item.duration
            ):
                raise PlaybackDenied
            if self.command == "seekTo":
                if (
                    not re.fullmatch(r"[0-9]{1,12}", self.offset)
                    or int(self.offset) >= self.item.duration * 1000
                ):
                    raise PlaybackDenied
                position = int(self.offset) // 1000
            else:
                delta = -10 if self.command == "stepBack" else 30
                position = max(0, int(self.queue.corrected_elapsed_time) + delta)
                position = min(position, max(0, int(self.item.duration) - 1))
        elif self.command == "skipTo":
            # Resolve only an existing, unambiguous entry. Never fetch a supplied key.
            matches = [
                i
                for i, item_id in self.server.play_queue_item_ids.items()
                if 0 <= i < len(self.ids)
                and (str(item_id) == self.key or self.binding.applied[self.ids[i]].key == self.key)
            ]
            if not self.server.play_queue_id or len(matches) != 1:
                raise PlaybackDenied
            index = matches[0]
        elif self.command in ("skipNext", "skipPrevious"):
            index += 1 if self.command == "skipNext" else -1
        else:
            raise PlaybackDenied
        if not 0 <= index < len(self.ids):
            raise PlaybackDenied
        target = self.data.items[index]
        proof = self._check_track(target, user)

        def eligible() -> bool:
            return (
                self.server.shared_binding is self.binding
                and self.server.can_share_player(self.player_id)
                and self.server._bound_item_ids is self.bound_ids
                and self.queue.current_item is self.item
                and self.queue.state == self.state
                and not blocked_item(self.mass, self.queue, target)
            )

        async def recheck(prepared: QueueItem) -> None:
            owner = await self._check_owner()
            self._check_track(self.item, owner)
            self._check_track(target, owner)
            if (
                prepared.queue_item_id != target.queue_item_id
                or self.data.items[index] is not target
                or not prepared.streamdetails
            ):
                raise PlaybackDenied
            self._check_track(prepared, owner)

        await self.mass.player_queues.play_exact_item(
            self.player_id,
            target,
            position,
            recheck,
            source=(proof.instance, proof.key),
            eligible=eligible,
        )
        if self.server.shared_binding is self.binding and self.queue.current_item is target:
            self.server.shared_session = self.data.session_id
