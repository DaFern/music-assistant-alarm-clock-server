"""Per-player Plex remote control instances."""

from __future__ import annotations

import asyncio
import logging
import platform
import re
import secrets
import time
import weakref
from collections.abc import Awaitable, Callable
from contextlib import suppress
from functools import partial
from typing import TYPE_CHECKING, Any

import requests
from aiohttp import ClientError, web
from music_assistant_models.enums import EventType, PlayerType
from music_assistant_models.errors import (
    InsufficientPermissions,
    MediaNotFoundError,
    MusicAssistantError,
)
from plexapi.exceptions import BadRequest, NotFound

from music_assistant.controllers.webserver.helpers.auth_middleware import user_auth_context
from music_assistant.providers.plex.helpers import compute_client_id

from .access import IdentityCheck, PlaybackBinding, PlaybackDenied, authorize, credential_present
from .gdm import PlexGDMAdvertiser
from .playback import PlaybackMixin
from .plextv import build_version
from .queue_client import PlayerQueueClient
from .queue_commands import QueueCommandsMixin
from .queue_sync import QueueSyncMixin
from .shared import SharedRequest
from .timeline import TimelineMixin

if TYPE_CHECKING:
    from music_assistant_models.auth import User
    from music_assistant_models.player_queue import PlayerQueue

    from music_assistant.providers.plex import PlexProvider

LOGGER = logging.getLogger(__name__)
_PROBE_SECONDS = 120
type Handler = Callable[[web.Request], Awaitable[web.Response]]


class PlayerRemoteInstance:
    """Single remote control instance for one MA player."""

    def __init__(
        self,
        plex_provider: PlexProvider,
        ma_player_id: str,
        player_name: str,
        port: int,
        device_class: str = "speaker",
        remote_control: bool = False,
        sharing_enabled: Callable[[str], bool] | None = None,
    ) -> None:
        """
        Initialize player remote instance.

        :param plex_provider: Plex provider instance.
        :param ma_player_id: Music Assistant player ID.
        :param player_name: Display name for the player.
        :param port: Port for the remote control server.
        :param device_class: Device class (speaker, phone, tablet, stb, tv, pc, cloud).
        :param remote_control: Whether to enable remote control.
        """
        self.plex_provider = plex_provider
        self.plex_server = plex_provider._plex_server
        self.ma_player_id = ma_player_id
        self.player_name = player_name
        self.port = port
        self.device_class = device_class
        self.remote_control = remote_control
        self.sharing_enabled = sharing_enabled
        self._lifecycle_lock = asyncio.Lock()

        self.client_id = compute_client_id(plex_provider.instance_id, ma_player_id)

        self.server: PlexRemoteControlServer | None = None
        self.gdm: PlexGDMAdvertiser | None = None

    async def start(self) -> None:
        """Start this player's remote control."""
        async with self._lifecycle_lock:
            if self.server is not None:
                return
            try:
                await self._start_remote_control()
            except BaseException:
                await self._stop_remote_control()
                raise

    async def stop(self) -> None:
        """Stop this player's remote control."""
        async with self._lifecycle_lock:
            await self._stop_remote_control()

    async def _start_remote_control(self) -> None:
        """Start the listener and advertiser under the lifecycle lock."""
        if self.remote_control:
            LOGGER.info(
                "Created PlexServer for '%s' with client ID: %s", self.player_name, self.client_id
            )

            self.server = PlexRemoteControlServer(
                plex_provider=self.plex_provider,
                port=self.port,
                client_id=self.client_id,
                ma_player_id=self.ma_player_id,
                device_class=self.device_class,
                sharing_enabled=self.sharing_enabled,
            )
            LOGGER.info(
                "Remote control server for '%s' bound to MA player: %s",
                self.player_name,
                self.ma_player_id,
            )

            await self.server.start()

            self.gdm = PlexGDMAdvertiser(
                instance_id=self.client_id,
                port=self.port,
                publish_ip=str(self.plex_provider.mass.streams.publish_ip),
                name=self.player_name,
                product="Music Assistant",
                version=build_version(self.plex_provider.mass.version),
                device_class=self.device_class,
            )
            self.gdm.start()

            LOGGER.info("Player '%s' is now discoverable on port %s", self.player_name, self.port)

    async def _stop_remote_control(self) -> None:
        """Release the advertiser and listener under the lifecycle lock."""
        if self.remote_control:
            gdm, self.gdm = self.gdm, None
            server, self.server = self.server, None
            try:
                if gdm:
                    await gdm.stop()
            finally:
                if server:
                    await server.stop()

            LOGGER.info("Stopped remote control for player '%s'", self.player_name)


class PlexRemoteControlServer(QueueCommandsMixin, PlaybackMixin, QueueSyncMixin, TimelineMixin):
    """HTTP server implementing the Plex remote control protocol for one MA player."""

    def __init__(
        self,
        plex_provider: PlexProvider,
        port: int = 32500,
        client_id: str | None = None,
        ma_player_id: str | None = None,
        device_class: str = "speaker",
        sharing_enabled: Callable[[str], bool] | None = None,
    ) -> None:
        """
        Initialize remote control server.

        :param plex_provider: Plex provider instance.
        :param port: Port for the HTTP server.
        :param client_id: Unique client identifier.
        :param ma_player_id: Music Assistant player ID.
        :param device_class: Device class (speaker, phone, tablet, stb, tv, pc, cloud).
        """
        self.provider = plex_provider
        self.port = port
        self.client_id = client_id or plex_provider.instance_id
        self.device_class = device_class
        self.app = web.Application()
        self.subscriptions: dict[str, dict[str, object]] = {}
        self.runner: web.AppRunner | None = None
        self.http_site: web.TCPSite | None = None
        self._lifecycle_lock = asyncio.Lock()

        # Play queue tracking (Plex-specific state that doesn't exist in MA)
        self.play_queue_id: str | None = None
        self.play_queue_version: int = 1
        self.play_queue_item_ids: dict[int, int] = {}

        # Track MA queue state to detect when we need to sync to Plex
        self._last_synced_ma_queue_length: int = 0
        self._last_synced_ma_queue_keys: list[str] = []
        self._queue_sync_lock = asyncio.Lock()

        self._ma_player_id = ma_player_id

        self._unsub_callbacks: list[Callable[..., None]] = []
        self._reporter_callbacks: list[Callable[[], None]] = []

        # Flag to prevent circular updates when we modify the queue ourselves
        self._updating_from_plex = False

        self.player = self.provider.mass.players.get_player(self._ma_player_id)  # type: ignore[arg-type]

        self.device_name = self.player.name if self.player else "Music Assistant"

        self.headers = {
            "X-Plex-Device-Name": self.device_name,
            "X-Plex-Session-Identifier": self.client_id,
            "X-Plex-Client-Identifier": self.client_id,
            "X-Plex-Product": "Music Assistant",
            "X-Plex-Platform": "Music Assistant",
            "X-Plex-Platform-Version": platform.release(),
        }
        # Multiple players share the provider's authenticated PlexServer. Queue requests
        # must use the advertised player identity without mutating that shared object.
        self._default_client = PlayerQueueClient(plex_provider._plex_server, self.headers)
        self._binding: PlaybackBinding | None = None
        self.sharing_enabled = sharing_enabled
        self.shared_binding: PlaybackBinding | None = None
        self.shared_queue: PlayerQueue | None = None
        self.shared_session: str | None = None
        self.shared_commands: set[tuple[str, int]] = set()
        self._revocation_epoch = 0
        self._command_lock = asyncio.Lock()
        self._identity_log_times: dict[tuple[str, bool, str], float] = {}
        self._identity_logs_left = 32
        self._probe_name = f"ma_plex_probe_{port}"
        self._probe_value: str | None = None
        self._probe_transport: weakref.ReferenceType[asyncio.Transport] | None = None
        self._probe_expiry = 0.0
        self._probe_seen: set[tuple[str, bool, bool | None, bool]] = set()
        self._probe_logs_left = 24

        self._setup_routes()

    @property
    def plex_server(self) -> Any:
        """Return the account-specific player client for this queue."""
        return self._binding.client if self._binding else self._default_client

    async def start(self) -> None:
        """Start HTTP server and subscribe to MA events."""
        async with self._lifecycle_lock:
            if self.runner is not None:
                return
            try:
                await self._start_http_server()
            except BaseException:
                await self._cleanup_http_server()
                raise

    async def stop(self) -> None:
        """Stop the HTTP server and unsubscribe from events."""
        async with self._lifecycle_lock:
            await self._cleanup_http_server()

    def withdraw_sharing(self) -> None:
        """Forget shared eligibility and cancel any pending grant."""
        self._revocation_epoch += 1
        self.shared_binding = None
        self.shared_queue = None
        self.shared_session = None

    def can_share_player(self, player_id: str) -> bool:
        """Require the configured physical player itself, never its group or replacement."""
        players = self.provider.mass.players
        player = self.player
        return bool(
            self.sharing_enabled
            and self.sharing_enabled(player_id)
            and self._ma_player_id == player_id
            and player
            and players.get_player(player_id) is player
            and player.player_id == player_id
            and player.type == PlayerType.PLAYER
            and player.enabled
            and player.available
            and not player.offline_by_power_control
            and not player.hide_in_ui
            and not player.private
            and not player.session_only
            and not player.synced_to
            and not player.active_group
            and not player.static_group_members
            and not any(member != player_id for member in player.group_members)
            and players.get_playback_owner(player) is player
        )

    async def handle_root(self, request: web.Request) -> web.Response:
        """Handle root endpoint - return basic player info."""
        player_name = "Music Assistant"
        if self._ma_player_id:
            player = self.provider.mass.players.get_player(self._ma_player_id)
            if player:
                player_name = player.name

        xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<MediaContainer machineIdentifier="{self.client_id}" version="1.0">
    <Player title="{player_name}" machineIdentifier="{self.client_id}"/>
</MediaContainer>"""
        return web.Response(
            text=xml, content_type="text/xml", headers={"Access-Control-Allow-Origin": "*"}
        )

    async def handle_subscribe(self, request: web.Request) -> web.Response:
        """Handle timeline subscription from controller."""
        client_id = request.headers.get("X-Plex-Client-Identifier")
        protocol = request.query.get("protocol", "http")
        port = request.query.get("port")
        command_id = int(request.query.get("commandID", 0))

        if not client_id or not port:
            return web.Response(status=400)

        self.subscriptions[client_id] = {
            "url": f"{protocol}://{request.remote}:{port}",
            "command_id": command_id,
            "last_update": time.time(),
        }

        LOGGER.info("Controller subscribed for timeline updates")
        await self._send_timeline(client_id)
        return web.Response(status=200)

    async def handle_unsubscribe(self, request: web.Request) -> web.Response:
        """Handle unsubscribe request."""
        client_id = request.headers.get("X-Plex-Client-Identifier")
        if client_id in self.subscriptions:
            del self.subscriptions[client_id]
            LOGGER.info("Controller unsubscribed")
        return web.Response(status=200)

    async def handle_poll(self, request: web.Request) -> web.Response:
        """Handle timeline poll request."""
        include_metadata = request.query.get("includeMetadata", "0") == "1"
        command_id = request.query.get("commandID", "0")

        client_id = request.headers.get("X-Plex-Client-Identifier")
        if client_id and client_id in self.subscriptions:
            self.subscriptions[client_id]["last_update"] = time.time()

        if not command_id.isascii() or not command_id.isdecimal():
            return web.Response(status=400)
        viewer = None
        if self._binding and self._binding.userid and self._ma_player_id:
            self._log_followup(request, "poll")
            try:
                with user_auth_context(None):
                    if self.sharing_enabled and not credential_present(request):
                        return await self._shared_request(request, "poll", self._ma_player_id)
                    candidate, _ = await self._authorize(self._ma_player_id, request, "poll")
                    await candidate.check_owner(self._ma_player_id)
                    self._check_snapshot(self._ma_player_id)
                    viewer = candidate
                    LOGGER.debug("Plex poll: authenticated")
            except MusicAssistantError, ClientError, OSError:
                LOGGER.debug("Plex poll: denied")
            except Exception as err:  # noqa: BLE001 - upstream errors may contain private data
                LOGGER.warning("Plex poll: denied (%s)", type(err).__name__)
        timeline_xml = await self._build_timeline_xml(
            include_metadata=include_metadata, command_id=command_id, viewer=viewer
        )
        return web.Response(
            text=timeline_xml,
            content_type="text/xml",
            headers={
                "X-Plex-Client-Identifier": self.client_id,
                "Access-Control-Expose-Headers": "X-Plex-Client-Identifier",
                "Access-Control-Allow-Origin": "*",
            },
        )

    async def handle_options(self, request: web.Request) -> web.Response:
        """Handle OPTIONS requests for CORS."""
        return web.Response(
            status=200,
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                "Access-Control-Allow-Headers": "*",
            },
        )

    async def handle_resources(self, request: web.Request) -> web.Response:
        """Return player capabilities and connection information."""
        player_name = "Music Assistant"
        state = "stopped"
        player = (
            self.provider.mass.players.get_player(self._ma_player_id)
            if self._ma_player_id
            else None
        )
        if player:
            player_name = player.name
            queue = self.provider.mass.players.get_active_queue(player)
            state = self._resolve_plex_state(player, queue)

        local_ip = self.provider.mass.streams.publish_ip
        version = build_version(self.provider.mass.version)

        xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<MediaContainer>
    <Player title="{player_name}"
            protocol="plex"
            protocolVersion="1"
            protocolCapabilities="timeline,playback,navigation,playqueues"
            machineIdentifier="{self.client_id}"
            product="Music Assistant"
            platform="{platform.system()}"
            platformVersion="{platform.release()}"
            deviceClass="{self.device_class}"
            state="{state}"
            address="{local_ip}"
            port="{self.port}"
            version="{version}"
            provides="client,player,pubsub-player">
        <Connection protocol="http" address="{local_ip}" port="{self.port}"
                    uri="http://{local_ip}:{self.port}" local="1"/>
    </Player>
</MediaContainer>"""
        return web.Response(
            text=xml, content_type="text/xml", headers={"Access-Control-Allow-Origin": "*"}
        )

    def _clear_probe(self) -> None:
        """Forget the temporary Companion diagnostic for the last handoff."""
        self._probe_value = None
        self._probe_transport = None
        self._probe_seen.clear()

    def _start_probe(self, request: web.Request, response: web.Response) -> None:
        """Test cookie round trips without storing a request or granting access."""
        self._clear_probe()
        if not (
            self._binding
            and self._binding.userid
            and self._probe_logs_left
            and LOGGER.isEnabledFor(logging.INFO)
        ):
            return
        self._probe_value = secrets.token_hex(16)
        self._probe_expiry = time.monotonic() + _PROBE_SECONDS
        if (transport := request.transport) is not None:
            with suppress(TypeError):  # Some transports do not support weak references.
                self._probe_transport = weakref.ref(transport)
        response.set_cookie(
            self._probe_name,
            self._probe_value,
            path="/player/",
            max_age=_PROBE_SECONDS,
            httponly=True,
            samesite="Strict",
        )

    def _log_followup(self, request: web.Request, command: str) -> None:
        """Sample only route constants and presence flags, never controller data."""
        if self._probe_value is None:
            return
        if time.monotonic() >= self._probe_expiry:
            self._clear_probe()
            return
        returned = request.cookies.get(self._probe_name) == self._probe_value
        same_connection = (
            request.transport is not None and self._probe_transport() is request.transport
            if self._probe_transport is not None
            else None
        )
        flags = (command, returned, same_connection, "Authorization" in request.headers)
        if flags in self._probe_seen:
            return
        self._probe_seen.add(flags)
        LOGGER.info(
            "Plex follow-up: command=%s cookie_returned=%s same_connection=%s "
            "authorization_header=%s",
            *flags,
        )
        self._probe_logs_left -= 1
        if not self._probe_logs_left:
            self._clear_probe()

    async def _authorize(
        self, player_id: str, request: web.Request, command: str
    ) -> tuple[PlaybackBinding, User | None]:
        """Sample identity checks using only route constants and redacted results."""
        sample = self._identity_logs_left > 0 and LOGGER.isEnabledFor(logging.INFO)
        check = IdentityCheck()
        try:
            return await authorize(self.provider, player_id, self.headers, request, check)
        finally:
            key = (command, check.credential_present, check.outcome)
            now = time.monotonic()
            if sample and self._identity_logs_left and now >= self._identity_log_times.get(key, 0):
                self._identity_log_times[key] = now + 30
                self._identity_logs_left -= 1
                LOGGER.info(
                    "Plex identity check: command=%s credential_present=%s anonymous=%s "
                    "invalid=%s caller=%s xml=%s%s has_id=%s has_uuid=%s owner_match=%s",
                    command,
                    check.credential_present,
                    check.anonymous_status,
                    check.invalid_status,
                    check.caller_status,
                    check.xml_shape,
                    f" queue_probe={check.queue_probe}" if check.queue_probe else "",
                    check.has_id,
                    check.has_uuid,
                    check.outcome,
                )

    async def _shared_request(
        self, request: web.Request, command: str, player_id: str
    ) -> web.Response:
        """Capture the generation before waiting behind a concurrent handoff."""
        binding = self._binding
        if not binding:
            raise PlaybackDenied
        # A poll reads the latest snapshot, including an album load or mirror
        # already in progress. Mutations must pin their target before waiting.
        operation = (
            None if command == "poll" else SharedRequest(self, binding, player_id, command, request)
        )
        async with (
            self._command_lock,
            self._queue_sync_lock,
            self.provider.mass.players.get_group_and_player_lock(player_id),
        ):
            if operation is None:
                operation = SharedRequest(self, binding, player_id, command, request)
            response = await operation.execute()
        LOGGER.debug("Plex %s: shared control", command)
        return response

    def _revoke_shared_access(self, user: User) -> None:
        """Invalidate the grant even if a disabled account is later re-enabled."""
        if self.shared_binding and self.shared_binding.userid == user.user_id:
            self.withdraw_sharing()
        else:
            self._revocation_epoch += 1

    def _grant_sharing(
        self, binding: PlaybackBinding, player_id: str, epoch: int, starts: bool
    ) -> None:
        """Only an authenticated handoff can open a grant. A refresh may retain its prefix."""
        previous, queue, session = self.shared_binding, self.shared_queue, self.shared_session
        self.shared_binding = None
        self.shared_queue = None
        self.shared_session = None
        if (
            not binding.userid
            or not binding.identity
            or epoch != self._revocation_epoch
            or not self.can_share_player(player_id)
            or not self._bound_item_ids
            or not (data := self.provider.mass.player_queues.queue_data_or_none(player_id))
            or not data.session_id
        ):
            return
        if not starts:
            if (
                not previous
                or queue is not data.queue
                or session != data.session_id
                or not previous.same_account(binding)
            ):
                return
            retained = {
                key: previous.applied[key]
                for key in self._bound_item_ids
                if key in previous.applied
            }
            refreshed = {**retained, **binding.applied}
            if tuple(refreshed) != self._bound_item_ids:
                return
            binding.applied.clear()
            binding.applied.update(refreshed)
        if tuple(binding.applied) == self._bound_item_ids:
            self.shared_binding = binding
            self.shared_queue = data.queue
            self.shared_session = data.session_id

    def _guarded(self, handler: Handler, command: str = "playback") -> Handler:
        """Serialize commands per speaker and authenticate every private queue operation."""
        starts = handler in (self.handle_play_media, self.handle_create_play_queue)
        edits = starts or handler == self.handle_refresh_play_queue

        async def dispatch(request: web.Request) -> web.Response:
            if not (player_id := self._ma_player_id):
                return web.Response(status=500, text="No player assigned")
            if (
                request.headers.get("X-Plex-Target-Client-Identifier", self.client_id)
                != self.client_id
            ):
                return web.Response(status=404)
            if (
                not edits
                and self.sharing_enabled
                and self._binding
                and self._binding.userid
                and not credential_present(request)
            ):
                self._log_followup(request, command)
                try:
                    with user_auth_context(None):
                        return await self._shared_request(request, command, player_id)
                except MusicAssistantError, ClientError, OSError:
                    LOGGER.debug("Plex %s: denied", command)
                    return web.Response(status=403, text="Playback denied")
                except Exception as err:  # noqa: BLE001 - do not log private stream errors
                    LOGGER.error("Plex shared control failed (%s)", type(err).__name__)
                    return web.Response(status=500, text="Internal error")
            epoch = self._revocation_epoch
            async with self._command_lock:
                if not starts:
                    self._log_followup(request, command)
                try:
                    with user_auth_context(None):
                        binding, user = await self._authorize(player_id, request, command)
                        if not edits:
                            response = await self._apply_control(
                                handler, request, binding, player_id
                            )
                            LOGGER.debug(
                                "Plex %s: %s", command, "authenticated" if user else "public"
                            )
                            return response
                        with user_auth_context(user):
                            async with self._queue_sync_lock:
                                if not starts:
                                    self._require_account(binding)
                                    await binding.check_owner(player_id)
                                    self._check_snapshot(player_id)
                                response = await self._apply_command(handler, request, binding)
                                if response.status == 200:
                                    LOGGER.debug(
                                        "Plex %s: %s",
                                        command,
                                        "authenticated" if user else "public",
                                    )
                                    self._grant_sharing(binding, player_id, epoch, starts)
                                if starts and response.status == 200:
                                    self._start_probe(request, response)
                                return response
                except (InsufficientPermissions, BadRequest) as err:
                    # PlexAPI folds 429 and even upstream 5xx responses into BadRequest.
                    # Only inspect the status prefix: the rest can contain credentials.
                    if isinstance(err, BadRequest) and re.match(r"^\((429|5\d\d)\)", str(err)):
                        LOGGER.warning("Plex server unavailable during playback")
                        return web.Response(status=502, text="Plex server unavailable")
                    LOGGER.warning("Plex playback denied: caller or source not authorized")
                    return web.Response(status=403, text="Playback denied")
                except MediaNotFoundError as err:
                    if err.translation_key == "media_not_available_for_user":
                        LOGGER.warning("Plex playback denied by music source policy")
                        return web.Response(status=403, text="Playback denied")
                    return web.Response(status=404, text="Media not found")
                except NotFound:
                    return web.Response(status=404, text="Media not found")
                except ClientError, OSError, requests.RequestException:
                    LOGGER.warning("Plex server unavailable during playback")
                    return web.Response(status=502, text="Plex server unavailable")
                except Exception as err:  # noqa: BLE001 - exceptions may include a credential
                    LOGGER.error("Plex playback failed (%s)", type(err).__name__)
                    return web.Response(status=500, text="Internal error")

        return dispatch

    async def _apply_control(
        self, handler: Handler, request: web.Request, binding: PlaybackBinding, player_id: str
    ) -> web.Response:
        """Recheck under the playback lock so queued controls cannot cross owners."""
        async with (
            self._queue_sync_lock,
            self.provider.mass.players.get_group_and_player_lock(player_id),
        ):
            self._require_account(binding)
            user = await binding.check_owner(player_id)
            self._check_snapshot(player_id)
            data = self.provider.mass.player_queues.queue_data_or_none(player_id)
            session = data.session_id if data else None
            with user_auth_context(user):
                response = await handler(request)
            # Authenticated transport can open a new MA stream session. Follow
            # that change only from an existing grant on this exact queue.
            if (
                response.status == 200
                and session
                and session == self.shared_session
                and data
                and data.session_id != session
                and self.shared_binding is self._binding
                and self.shared_binding
                and self.shared_queue is data.queue
                and data is self.provider.mass.player_queues.queue_data_or_none(player_id)
                and self._bound_item_ids == self._item_ids(player_id)
                and data.queue.current_item
                and data.queue.current_item.queue_item_id in self.shared_binding.applied
                and self.can_share_player(player_id)
            ):
                self.shared_session = data.session_id
        if handler == self.handle_set_parameters and "shuffle" in request.query:
            # MA applies shuffle asynchronously. Release the locks before reverse sync.
            await asyncio.sleep(0.2)
            await self._sync_ma_queue_to_plex()
        return response

    def _require_account(self, binding: PlaybackBinding) -> None:
        """Reject commands that would borrow another profile's queue."""
        if self._binding and not self._binding.same_account(binding):
            raise PlaybackDenied
        if not self._binding and binding.userid:
            raise PlaybackDenied

    def _set_reporters(self, sources: tuple[PlexProvider, ...]) -> None:
        """Send queue IDs only to the account and section doing the streaming."""
        for remove in self._reporter_callbacks:
            remove()
        self._reporter_callbacks.clear()
        if not (player_id := self._ma_player_id):
            return
        for source in sources:
            self._reporter_callbacks.append(
                source.playback_reporter.add_play_queue(
                    player_id, partial(self._reporter_params, source)
                )
            )

    def _reporter_params(
        self, source: PlexProvider, reported_key: str
    ) -> tuple[str, dict[str, str]] | None:
        """Do not attach stale queue identifiers to a different stream."""
        if not self._ma_player_id or self._updating_from_plex:
            return None
        data = self.provider.mass.player_queues.queue_data_or_none(self._ma_player_id)
        if (
            not data
            or not data.queue.current_item
            or data.queue.current_item.userid != data.userid
            or self._item_ids(self._ma_player_id) != self._bound_item_ids
            or (not self._binding and not self._public_queue(self._ma_player_id))
        ):
            return None
        media = data.queue.current_item.media_item
        if self._binding and (
            data.userid != self._binding.userid
            or not any(p is source for p in self._binding.sources)
        ):
            return None
        if (
            not media
            or not (key := self._queue_key(media))
            or key != reported_key
            or not any(
                m.provider_instance == source.instance_id and m.item_id == key
                for m in media.provider_mappings
            )
        ):
            return None
        return self.client_id, self._play_queue_params()

    async def _apply_command(
        self, handler: Handler, request: web.Request, binding: PlaybackBinding
    ) -> web.Response:
        """Publish new queue identifiers and their account together, only on success."""
        previous = (
            self._binding,
            self.play_queue_id,
            self.play_queue_version,
            self.play_queue_item_ids,
            self._bound_item_ids,
        )
        player_id = self._ma_player_id
        if not player_id:
            raise PlaybackDenied
        if (
            handler == self.handle_refresh_play_queue
            and not self._binding
            and not (
                binding.userid is None and self._public_queue(player_id) and self._bound_item_ids
            )
        ):
            raise PlaybackDenied
        previous_ids = self._item_ids(player_id)
        self._binding = binding
        self._updating_from_plex = True
        committed = False
        try:
            response = await handler(request)
            if response.status == 200:
                # During an announcement MA can ignore playback without raising, even
                # if the requested track happens to match the previous selection.
                current_ids = self._item_ids(player_id)
                if handler != self.handle_refresh_play_queue and current_ids == previous_ids:
                    raise PlaybackDenied
                self._bound_item_ids = current_ids
                committed = True
                self._set_reporters(binding.sources)
                self._updating_from_plex = False
                await self._broadcast_timeline()
            return response
        finally:
            if not committed:
                (
                    self._binding,
                    self.play_queue_id,
                    self.play_queue_version,
                    self.play_queue_item_ids,
                    self._bound_item_ids,
                ) = previous
            self._updating_from_plex = False

    def _setup_routes(self) -> None:
        """Set up all HTTP endpoints."""
        self.app.router.add_get("/", self.handle_root)

        self.app.router.add_get("/player/timeline/subscribe", self.handle_subscribe)
        self.app.router.add_get("/player/timeline/unsubscribe", self.handle_unsubscribe)
        self.app.router.add_get("/player/timeline/poll", self.handle_poll)

        commands: dict[str, Handler] = {
            "playMedia": self.handle_play_media,
            "refreshPlayQueue": self.handle_refresh_play_queue,
            "createPlayQueue": self.handle_create_play_queue,
            "pause": self.handle_pause,
            "play": self.handle_play,
            "stop": self.handle_stop,
            "skipNext": self.handle_skip_next,
            "skipPrevious": self.handle_skip_previous,
            "stepForward": self.handle_step_forward,
            "stepBack": self.handle_step_back,
            "seekTo": self.handle_seek_to,
            "setParameters": self.handle_set_parameters,
            "skipTo": self.handle_skip_to,
        }
        for name, handler in commands.items():
            self.app.router.add_get(f"/player/playback/{name}", self._guarded(handler, name))

        self.app.router.add_get("/resources", self.handle_resources)

        self.app.router.add_route("OPTIONS", "/{tail:.*}", self.handle_options)

    async def _start_http_server(self) -> None:
        """Start the HTTP listener under the lifecycle lock."""
        # Companion sends transient credentials in the request URL.
        self.runner = web.AppRunner(self.app, access_log=None)
        await self.runner.setup()

        self.http_site = web.TCPSite(self.runner, "0.0.0.0", self.port)  # noqa: S104 - LAN listener
        await self.http_site.start()
        LOGGER.info("Plex remote control server started on HTTP port %s", self.port)

        if self._ma_player_id:
            self._unsub_callbacks.append(
                self.provider.mass.webserver.auth.subscribe_user_access_revoked(
                    self._revoke_shared_access
                )
            )
            self._set_reporters((self.provider,))
            self._unsub_callbacks.append(
                self.provider.mass.subscribe(
                    self._handle_state_event,
                    (
                        EventType.PLAYER_UPDATED,
                        EventType.QUEUE_UPDATED,
                        EventType.QUEUE_TIME_UPDATED,
                    ),
                    id_filter=self._ma_player_id,
                )
            )
            self._unsub_callbacks.append(
                self.provider.mass.subscribe(
                    self._handle_queue_items_updated,
                    EventType.QUEUE_ITEMS_UPDATED,
                    id_filter=self._ma_player_id,
                )
            )

            # Mirror an already-active MA queue to Plex (runs in the background so it
            # never blocks startup on Plex network calls).
            self.provider.mass.create_task(self._sync_initial_queue_to_plex())

    async def _cleanup_http_server(self) -> None:
        """Release registered sites once, including partially initialized listeners."""
        self.withdraw_sharing()
        callbacks, self._unsub_callbacks = self._unsub_callbacks, []
        runner, self.runner = self.runner, None
        self.http_site = None
        try:
            for unsub in callbacks:
                unsub()
        finally:
            if runner:
                await runner.cleanup()
            async with self._queue_sync_lock:
                self.withdraw_sharing()
                self._binding = None
                self._clear_probe()
                self._bound_item_ids = ()
                self._set_reporters(())
                self.play_queue_id = None
                self.play_queue_item_ids = {}
                self._last_synced_ma_queue_keys = []
                self._last_synced_ma_queue_length = 0
                self.subscriptions.clear()
        LOGGER.info("Plex remote control server stopped")
