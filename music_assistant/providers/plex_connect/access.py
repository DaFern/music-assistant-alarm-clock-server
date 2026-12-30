"""Resolve a Companion request against the configured PMS and MA music sources."""

from __future__ import annotations

import asyncio
import json
import re
import secrets
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import unquote

from aiohttp import ClientSession, ClientTimeout, DummyCookieJar
from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException
from music_assistant_models.auth import Scope
from music_assistant_models.enums import ProviderType
from music_assistant_models.errors import InsufficientPermissions, MediaNotFoundError

from music_assistant.controllers.webserver.helpers.auth_middleware import (
    has_player_access,
    has_scope,
)
from music_assistant.helpers.provider_access import access_allows, music_sources_access
from music_assistant.helpers.throttle_retry import Throttler
from music_assistant.providers.plex.constants import CONF_PROFILE_ID
from music_assistant.providers.plex.helpers import LIBRARY_TYPE_MUSIC

from .parsing import plex_key_for_item
from .queue_client import PlayerQueueClient

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element

    from aiohttp import ClientResponse, web
    from music_assistant_models.auth import User
    from music_assistant_models.media_items import Track

    from music_assistant.providers.plex import PlexProvider

_IDENTITY_LIMIT = Throttler(10)
_MEDIA_LIMIT = Throttler(25)
# PMS defaults to API 0.0, which predates the download queue endpoints.
_QUEUE_HEADERS = {"Accept": "application/json", "X-Plex-Pms-Api-Version": "1.0.0"}
_MEDIA_KEY = re.compile(r"/(?:library/metadata|playlists)/[0-9]+")
_USER_TAGS = ("User", "user")
_USER_FIELDS = (("userID", "userUUID"), ("userId", "userUuid"))
_IDENTITY_FIELDS = (
    "id",
    "uuid",
    "userID",
    "userUUID",
    "userId",
    "userUuid",
    "accountID",
    "accountUUID",
    "accountId",
    "accountUuid",
)
_IDENTITY_TAGS = (*_USER_TAGS, "Account", "account", "Profile", "MyPlex")
_SHAPE_TAGS = ("MediaContainer", "Directory", *_IDENTITY_TAGS, *_IDENTITY_FIELDS)


async def wait_for_media_slot() -> None:
    """Throttle queue and metadata calls together across speakers."""
    await _MEDIA_LIMIT.acquire()


class PlaybackDenied(InsufficientPermissions):
    """The caller, server or requested library could not be verified."""


class IdentityUnavailable(PlaybackDenied):
    """This PMS cannot distinguish authenticated requests from local access."""


@dataclass(slots=True)
class IdentityCheck:
    """Temporary #5 diagnostics for one request; never collect field values."""

    credential_present: bool = False
    anonymous_status: int | None = None
    invalid_status: int | None = None
    caller_status: int | None = None
    xml_shape: str = "none"
    has_id: bool | None = None
    has_uuid: bool | None = None
    queue_probe: str = ""
    outcome: str = "unverified"


@dataclass(frozen=True, slots=True)
class AppliedTrack:
    """Provenance at verified enqueue, independent of MA's later metadata refreshes."""

    player_id: str
    instance: str
    section: int
    machine: str
    key: str
    owner: str | None


@dataclass(frozen=True, slots=True)
class PlaybackBinding:
    """One verified queue generation. Never retain a controller's credential."""

    userid: str | None
    sources: tuple[PlexProvider, ...]
    client: PlayerQueueClient
    identity: tuple[str, str] | None = None
    applied: dict[str, AppliedTrack] = field(default_factory=dict, compare=False, repr=False)

    def same_account(self, other: PlaybackBinding) -> bool:
        """Require the same MA listener, Plex profile and live source instances."""
        return (
            self.userid == other.userid
            and self.identity == other.identity
            and {id(p) for p in self.sources} == {id(p) for p in other.sources}
        )

    def key_for(self, media: Any) -> str | None:
        """Prefer the exact playing instance; never choose between different editions."""
        if not media:
            return None
        if media.provider in {source.instance_id for source in self.sources}:
            return plex_key_for_item(media, media.provider)
        keys = {
            key for source in self.sources if (key := plex_key_for_item(media, source.instance_id))
        }
        return keys.pop() if len(keys) == 1 else None

    def source_for(self, item: Any) -> PlexProvider:
        """Resolve an item returned by PMS, never a section supplied by the controller."""
        # Reading an absent attribute via PlexPartialObject can trigger blocking I/O.
        section = vars(item).get("librarySectionID")
        matches = [p for p in self.sources if section and p._plex_library.key == section]
        if len(matches) != 1:
            raise PlaybackDenied
        return matches[0]

    def validate_queue(self, playqueue: Any) -> None:
        """Reject a mixed queue with an inaccessible section before changing playback."""
        if not str(playqueue.playQueueID).isascii() or not str(playqueue.playQueueID).isdecimal():
            raise PlaybackDenied
        origin = playqueue.playQueueSourceURI or ""
        if origin.startswith(("server://", "provider://")) and not origin.startswith(
            f"server://{self.client.machineIdentifier}/com.plexapp.plugins.library/"
        ):
            raise PlaybackDenied
        selected = playqueue.playQueueSelectedItemID
        metadata_id = getattr(playqueue, "playQueueSelectedMetadataItemID", None)
        ids: set[int] = set()
        for item in playqueue.items:
            item_id = vars(item).get("playQueueItemID")
            if vars(item).get("type") != "track" or not item_id or item_id in ids:
                raise PlaybackDenied
            ids.add(item_id)
            validate_key(vars(item).get("key", ""), item)
            self.source_for(item)
            if item_id == selected and metadata_id is not None and item.ratingKey != metadata_id:
                raise PlaybackDenied
        # PMS omits the selection when the account cannot see it (PM-6295).
        # An absolute offset cannot prove the identity of the requested track.
        if selected not in ids:
            raise PlaybackDenied

    def check_applied(self, player_id: str, tracks: list[Any], start: int = 0) -> None:
        """Attach Plex IDs only to the exact tracks MA accepted in this order."""
        data = self.sources[0].mass.player_queues.queue_data_or_none(player_id)
        if not data or data.userid != self.userid or len(data.items) != start + len(tracks):
            raise PlaybackDenied
        applied: dict[str, AppliedTrack] = {}
        access = music_sources_access(self.sources[0].mass) if self.identity else {}
        for item, track in zip(data.items[start:], tracks, strict=True):
            if (
                item.userid != self.userid
                or plex_key_for_item(item.media_item, track.provider) != track.item_id
            ):
                raise PlaybackDenied
            if self.userid and self.identity:
                source = next((p for p in self.sources if p.instance_id == track.provider), None)
                if not source or source.instance_id not in access:
                    raise PlaybackDenied
                record = access[source.instance_id]
                applied[item.queue_item_id] = AppliedTrack(
                    player_id,
                    source.instance_id,
                    source._plex_library.key,
                    source._plex_server.machineIdentifier,
                    track.item_id,
                    record.owner if record else None,
                )
        self.applied.update(applied)

    async def track(self, item: Any) -> Track:
        """Keep the exact section and edition when resolving through MA's provider cache."""
        source = self.source_for(item)
        try:
            await _MEDIA_LIMIT.acquire()
            track = await source.get_track(item.key)
        except MediaNotFoundError as err:
            if err.translation_key == "media_not_available_for_user":
                raise PlaybackDenied from err
            raise
        if (
            track.item_id != item.key
            or track.provider != source.instance_id
            or not any(
                mapping.provider_instance == source.instance_id and mapping.item_id == item.key
                for mapping in track.provider_mappings
            )
        ):
            raise PlaybackDenied
        return track

    def reconcile_mirror(
        self, player_id: str, positions: list[int], tracks: list[Any], item_ids: dict[int, int]
    ) -> None:
        """Carry verified entries through shuffle and admit only MA's own Autoplay picks."""
        if not self.applied or not self.identity or not self.userid:
            return
        mass = self.sources[0].mass
        data = mass.player_queues.queue_data_or_none(player_id)
        if not data or data.userid != self.userid or len(data.items) != len(positions):
            return
        access = music_sources_access(mass)
        updated: dict[str, AppliedTrack] = {}
        for index, track in zip(positions, tracks, strict=True):
            item = data.items[index]
            source = self.source_for(track)
            if (
                item.queue_id != player_id
                or item.userid != self.userid
                or source.instance_id not in access
                or plex_key_for_item(item.media_item, source.instance_id) != track.key
            ):
                return
            record = access[source.instance_id]
            proof = AppliedTrack(
                player_id,
                source.instance_id,
                source._plex_library.key,
                source._plex_server.machineIdentifier,
                track.key,
                record.owner if record else None,
            )
            previous = self.applied.get(item.queue_item_id)
            if previous != proof and (previous is not None or not item.added_by_autoplay):
                return
            # A windowed response may omit the new tail even after expansion.
            # A successful metadata lookup alone does not prove queue membership.
            if previous is None and index not in item_ids:
                return
            updated[item.queue_item_id] = proof
        if len(updated) == len(data.items) and updated.keys() & self.applied.keys():
            self.applied.clear()
            self.applied.update(updated)

    async def fetch(self, key: str) -> Any:
        """Resolve a local metadata key on the verified account only."""
        validate_key(key)
        await _MEDIA_LIMIT.acquire()
        item = await asyncio.to_thread(self.client.fetchItem, key)
        validate_key(key, item)
        if vars(item).get("type") not in ("track", "album", "artist", "playlist"):
            raise PlaybackDenied
        if item.type != "playlist":
            self.source_for(item)
        return item

    async def check_access(self, player_id: str) -> User | None:
        """Recheck effective permissions after asynchronous work."""
        mass = self.sources[0].mass
        user = await playback_user(self.sources[0], self.userid, player_id)
        player = mass.players.get_player(player_id)
        if not player or mass.players.get_playback_owner(player) is not player:
            raise PlaybackDenied
        access = music_sources_access(mass)
        if self.identity:
            owner, sources = _account_sources(self.sources[0], self.identity)
            if owner != self.userid or {id(p) for p in sources} != {id(p) for p in self.sources}:
                raise PlaybackDenied
        for source in self.sources:
            if (
                mass.get_provider(source.instance_id) is not source
                or source.instance_id not in access
                or not access_allows(access[source.instance_id], user)
                or source._get_library_type() != LIBRARY_TYPE_MUSIC
            ):
                raise PlaybackDenied
        return user

    async def check_owner(self, player_id: str) -> User | None:
        """Do not edit or mirror another user's queue, even after a reconnect."""
        user = await self.check_access(player_id)
        mass = self.sources[0].mass
        data = mass.player_queues.queue_data_or_none(player_id)
        if (
            data is None
            or data.userid != self.userid
            or any(item.userid != self.userid for item in data.items)
        ):
            raise PlaybackDenied
        return user


def validate_key(key: str, item: Any = None) -> None:
    """Accept only canonical PMS metadata and playlist keys."""
    if not isinstance(key, str) or not _MEDIA_KEY.fullmatch(key):
        raise PlaybackDenied
    if item is not None and (
        vars(item).get("key") != key or str(vars(item).get("ratingKey")) != key.rsplit("/", 1)[1]
    ):
        raise PlaybackDenied


def local_key(uri: str, machine: str) -> str:
    """Extract a local media key from a Companion container or createPlayQueue URI."""
    key = uri.removeprefix(f"server://{machine}/com.plexapp.plugins.library")
    if key.startswith("library:///directory/"):
        key = "/" + unquote(key.removeprefix("library:///directory/")).lstrip("/")
    key = key.split("?", 1)[0].removesuffix("/children").removesuffix("/items")
    validate_key(key)
    return key


async def playback_user(provider: PlexProvider, userid: str | None, player_id: str) -> User | None:
    """Resolve an enabled MA user with queue control on this speaker."""
    if userid is None:
        return None
    mass = provider.mass
    user = await mass.webserver.auth.get_user(userid)
    if (
        not user
        or not user.enabled
        or user.user_id != userid
        or not has_scope(user, Scope.QUEUES_CONTROL)
        or not has_scope(user, Scope.PLAYERS_CONTROL)
        or not has_player_access(user, player_id, mass.players.get_player(player_id))
    ):
        raise PlaybackDenied
    return user


def public_source(provider: PlexProvider) -> bool:
    """Check whether the configured source is still available to the whole home."""
    access = music_sources_access(provider.mass)
    return (
        provider.instance_id in access
        and access_allows(access[provider.instance_id], None)
        and provider.mass.get_provider(provider.instance_id) is provider
    )


def credential_present_outside_plex_fields(request: web.Request) -> bool:
    """Reject ambiguous credentials rather than picking one or falling back to sharing."""
    return any(
        "token" in key.lower() or key.lower() in {"authorization", "proxy-authorization"}
        for key in (
            *(k for k in request.headers if k.lower() != "x-plex-token"),
            *(k for k in request.query if k not in ("token", "X-Plex-Token")),
            *request.cookies,
        )
    )


def credential_present(request: web.Request) -> bool:
    """Never reinterpret an attempted authentication as a shared operation."""
    return (
        "token" in request.query
        or "X-Plex-Token" in request.headers
        or "X-Plex-Token" in request.query
        or credential_present_outside_plex_fields(request)
    )


async def authorize(
    provider: PlexProvider,
    player_id: str,
    headers: dict[str, str],
    request: web.Request,
    check: IdentityCheck,
) -> tuple[PlaybackBinding, User | None]:
    """Bind a verified Plex account to exactly one MA owner on this server."""
    check.credential_present = credential_present(request)
    machine = provider._plex_server.machineIdentifier
    if (
        not machine
        or request.headers.getall(
            "X-Plex-Target-Client-Identifier", [headers["X-Plex-Client-Identifier"]]
        )
        != [headers["X-Plex-Client-Identifier"]]
        or request.query.getall("providerIdentifier", ["com.plexapp.plugins.library"])
        != ["com.plexapp.plugins.library"]
        or any(
            request.query.getall(field, [machine]) != [machine]
            for field in ("machineIdentifier", "source")
        )
    ):
        raise PlaybackDenied
    credentials = (
        request.query.getall("token", [])
        + request.headers.getall("X-Plex-Token", [])
        + request.query.getall("X-Plex-Token", [])
    )
    if (
        len(credentials) > 1
        or (credentials and not re.fullmatch(r"[!-~]{1,2048}", credentials[0]))
        or credential_present_outside_plex_fields(request)
    ):
        raise PlaybackDenied

    mass = provider.mass
    access = music_sources_access(mass)
    if (
        provider.instance_id not in access
        or mass.get_provider(provider.instance_id) is not provider
        or provider._get_library_type() != LIBRARY_TYPE_MUSIC
    ):
        raise PlaybackDenied
    # An open speaker can still play its configured whole-home section, including on
    # local-only servers. Never widen that scope based on a device link or LAN identity.
    if access_allows(access[provider.instance_id], None) and (
        not credentials or not provider._myplex_account
    ):
        check.outcome = "public-only"
        return PlaybackBinding(
            None, (provider,), PlayerQueueClient(provider._plex_server, headers)
        ), None
    if not credentials:
        raise PlaybackDenied

    try:
        identity = await _verify_identity(
            provider, headers["X-Plex-Client-Identifier"], credentials[0], check
        )
    except IdentityUnavailable:
        # A legacy PMS without /user can still serve its explicitly public
        # section. No MA identity, private source or existing private queue.
        if not public_source(provider):
            raise
        check.outcome = "public-only"
        return PlaybackBinding(
            None, (provider,), PlayerQueueClient(provider._plex_server, headers)
        ), None
    access = music_sources_access(mass)
    if (
        provider.instance_id not in access
        or mass.get_provider(provider.instance_id) is not provider
    ):
        raise PlaybackDenied
    check.outcome = "no-unique-owner"
    userid, sources = _account_sources(provider, identity)
    if userid is None:
        if not access_allows(access[provider.instance_id], None):
            raise PlaybackDenied
        return PlaybackBinding(
            None, (provider,), PlayerQueueClient(provider._plex_server, headers)
        ), None
    client = PlayerQueueClient(sources[0]._plex_server, headers)
    binding = PlaybackBinding(userid, sources, client, identity)
    check.outcome = "owner-found"
    user = await binding.check_access(player_id)
    check.outcome = "matched"
    return binding, user


def _server_sources(provider: PlexProvider) -> tuple[PlexProvider, ...]:
    """Limit account comparisons to live music sources on this exact PMS."""
    mass = provider.mass
    access = music_sources_access(mass)
    machine = provider._plex_server.machineIdentifier
    return tuple(
        source
        for candidate in mass.get_provider_instances("plex", provider_type=ProviderType.MUSIC)
        if (source := cast("PlexProvider", candidate))._plex_server.machineIdentifier == machine
        and source._baseurl.rstrip("/") == provider._baseurl.rstrip("/")
        and source._get_library_type() == LIBRARY_TYPE_MUSIC
        and source.instance_id in access
        and mass.get_provider(source.instance_id) is source
    )


def _account_sources(
    provider: PlexProvider, identity: tuple[str, str]
) -> tuple[str | None, tuple[PlexProvider, ...]]:
    """Resolve a verified account again whenever its ownership may have changed."""
    access = music_sources_access(provider.mass)
    sources = tuple(source for source in _server_sources(provider) if _matches(source, identity))
    owners = {
        record.owner
        for source in sources
        if (record := access[source.instance_id]) and record.owner
    }
    if len(owners) > 1:
        raise PlaybackDenied
    # Queue IDs are account/server scoped. The section for each track is resolved
    # separately, including playlists spanning multiple libraries.
    return next(iter(owners), None), sources


def _matches(source: PlexProvider, identity: tuple[str, str]) -> bool:
    account = source._myplex_account
    profile = source.get_setup_value(CONF_PROFILE_ID)
    return bool(
        account
        and account.id
        and account.uuid
        and (str(account.id), account.uuid) == identity
        and (not profile or str(profile) == identity[0])
    )


async def _verify_identity(
    provider: PlexProvider, client_id: str, credential: str, check: IdentityCheck
) -> tuple[str, str]:
    """Authenticate the caller independently against the configured PMS."""
    base_url = provider._baseurl.rstrip("/")
    machine = provider._plex_server.machineIdentifier
    url = f"{base_url}/user"
    async with ClientSession(
        cookie_jar=DummyCookieJar(),
        timeout=ClientTimeout(total=4),
        headers={
            "Accept": "application/xml",
            "X-Plex-Product": "Music Assistant",
            "X-Plex-Client-Identifier": client_id,
        },
    ) as session:
        # A PMS allowing unauthenticated LAN access may silently return its administrator
        # for an invalid credential. Require a negative control for this exact endpoint.
        for control in (None, {"X-Plex-Token": secrets.token_urlsafe(32)}):
            await _IDENTITY_LIMIT.acquire()
            async with session.get(url, headers=control, allow_redirects=False) as response:
                if control is None:
                    check.anonymous_status = response.status
                else:
                    check.invalid_status = response.status
                if response.status >= 500 or response.status == 429:
                    raise ConnectionError
                if response.status in (200, 404):
                    raise IdentityUnavailable
                if response.status not in (401, 403):
                    raise PlaybackDenied
        await _IDENTITY_LIMIT.acquire()
        async with session.get(
            url, headers={"X-Plex-Token": credential}, allow_redirects=False
        ) as response:
            check.caller_status = response.status
            if response.status >= 500 or response.status == 429:
                raise ConnectionError
            if response.status != 200:
                raise PlaybackDenied
            try:
                root = ElementTree.fromstring(await response.read())
            except ElementTree.ParseError, DefusedXmlException, LookupError, ValueError:
                check.xml_shape = "invalid"
                raise PlaybackDenied from None
        check.xml_shape = _identity_shape(root)
        # Container counts, text and other metadata neither prove nor rule out an
        # account. Only use the independent proof when there is no identity to parse.
        if (
            root.tag == "MediaContainer"
            and not len(root)
            and root.attrib.keys().isdisjoint(_IDENTITY_FIELDS)
        ):
            check.has_id = check.has_uuid = False
            return await _match_queue_account(
                session, provider, base_url, machine, client_id, credential, check
            )
        return _parse_identity(root, check)


def _profile_snapshot(provider: PlexProvider) -> dict[int, tuple[tuple[str, str], str]]:
    """Snapshot each source's authenticated profile and PMS-specific credential for this call."""
    profiles = {}
    for source in _server_sources(provider):
        if not (account := source._myplex_account):
            continue
        identity = (str(account.id), account.uuid)
        token = source._plex_server._token
        if (
            not identity[0].isascii()
            or not identity[0].isdecimal()
            or not _matches(source, identity)
            or not isinstance(token, str)
            or not token
        ):
            raise PlaybackDenied
        profiles[id(source)] = (identity, token)
    return profiles


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject duplicate JSON keys instead of silently choosing the last identity."""
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise PlaybackDenied
    return obj


async def _probe_container(response: ClientResponse) -> dict[str, Any]:
    """Read one small, unambiguous PMS metadata response."""
    if response.status >= 500 or response.status == 429:
        raise ConnectionError
    if response.status != 200 or response.content_type != "application/json":
        raise PlaybackDenied
    body = bytearray()
    async for chunk in response.content.iter_chunked(8192):
        body.extend(chunk)
        if len(body) > 8192:
            raise PlaybackDenied
    try:
        data = json.loads(body, object_pairs_hook=_unique_fields)
    except ValueError, RecursionError:
        raise PlaybackDenied from None
    if not isinstance(data, dict) or not isinstance(data.get("MediaContainer"), dict):
        raise PlaybackDenied
    return cast("dict[str, Any]", data["MediaContainer"])


async def _match_queue_account(
    session: ClientSession,
    provider: PlexProvider,
    base_url: str,
    machine: str,
    client_id: str,
    credential: str,
    check: IdentityCheck,
) -> tuple[str, str]:
    """Compare PMS's per-user, per-client queue for a caller and configured profiles."""
    check.outcome = "queue-unverified"
    profiles = _profile_snapshot(provider)
    if (
        not profiles
        or not client_id
        or provider._baseurl.rstrip("/") != base_url
        or provider._plex_server.machineIdentifier != machine
        or provider.mass.get_provider(provider.instance_id) is not provider
    ):
        raise PlaybackDenied
    await _IDENTITY_LIMIT.acquire()
    async with session.get(
        f"{base_url}/identity", headers={"Accept": "application/json"}, allow_redirects=False
    ) as response:
        check.queue_probe = f"server:{response.status}"
        if (await _probe_container(response)).get("machineIdentifier") != machine:
            raise PlaybackDenied

    # POST returns the existing record or creates an empty one. Never add items,
    # request files, or use a caller-supplied queue ID, client ID or PMS address.
    url = f"{base_url}/downloadQueue"

    async def control_status(headers: dict[str, str]) -> int:
        await _IDENTITY_LIMIT.acquire()
        async with session.post(url, headers=headers, allow_redirects=False) as response:
            check.queue_probe = f"control:{response.status}"
            if response.status >= 500 or response.status == 429:
                raise ConnectionError
            # /user already authenticated this credential and rejected both controls.
            # Some PMS versions hide this route (404) from unauthenticated clients.
            # These probes can veto an unsafe route, never establish an identity.
            if response.status not in (401, 403, 404):
                raise PlaybackDenied
            return response.status

    async with asyncio.timeout(4):
        anonymous = await control_status(_QUEUE_HEADERS)
        invalid = await control_status(
            {**_QUEUE_HEADERS, "X-Plex-Token": secrets.token_urlsafe(32)}
        )
        try:
            return await _compare_queue_accounts(
                session, provider, base_url, machine, client_id, credential, profiles, check
            )
        finally:
            if 404 in (anonymous, invalid):
                check.queue_probe += f" queue_anonymous={anonymous} queue_invalid={invalid}"


async def _compare_queue_accounts(
    session: ClientSession,
    provider: PlexProvider,
    base_url: str,
    machine: str,
    client_id: str,
    credential: str,
    profiles: dict[int, tuple[tuple[str, str], str]],
    check: IdentityCheck,
) -> tuple[str, str]:
    """Require one consistent account across all distinct configured credentials."""
    url = f"{base_url}/downloadQueue"

    async def account_queue(token: str, stage: str) -> tuple[int, int]:
        await _IDENTITY_LIMIT.acquire()
        if (
            provider._baseurl.rstrip("/") != base_url
            or provider._plex_server.machineIdentifier != machine
            or provider.mass.get_provider(provider.instance_id) is not provider
            or _profile_snapshot(provider) != profiles
        ):
            raise PlaybackDenied
        async with session.post(
            url, headers={**_QUEUE_HEADERS, "X-Plex-Token": token}, allow_redirects=False
        ) as response:
            check.queue_probe = f"{stage}:{response.status}"
            container = await _probe_container(response)
        queues = container.get("DownloadQueue")
        if (
            type(container.get("size")) is not int
            or container["size"] != 1
            or not isinstance(queues, list)
            or len(queues) != 1
            or not isinstance(queue := queues[0], dict)
            or queue.get("clientIdentifier") != client_id
            or type(queue_id := queue.get("id")) is not int
            or queue_id <= 0
            or type(owner := queue.get("owner")) is not int
            or owner <= 0
        ):
            raise PlaybackDenied
        return queue_id, owner

    caller = await account_queue(credential, "caller")
    # The local PMS owner number is not a plex.tv account ID. Establish the
    # association independently for every distinct configured server credential.
    accounts: dict[tuple[str, str], tuple[int, int]] = {}
    for identity, token in dict.fromkeys(profiles.values()):
        record = await account_queue(token, "profile")
        if accounts.setdefault(identity, record) != record:
            raise PlaybackDenied
    check.outcome = "queue-ambiguous"
    if (
        len({userid for userid, _ in accounts}) != len(accounts)
        or len({uuid for _, uuid in accounts}) != len(accounts)
        or len({key for key, _ in accounts.values()}) != len(accounts)
        or len({owner for _, owner in accounts.values()}) != len(accounts)
        or provider._baseurl.rstrip("/") != base_url
        or provider._plex_server.machineIdentifier != machine
        or _profile_snapshot(provider) != profiles
    ):
        raise PlaybackDenied
    check.outcome = "queue-unmatched"
    for identity, record in accounts.items():
        if record == caller:
            check.queue_probe = "matched"
            return identity
    raise PlaybackDenied


def _identity_shape(node: Element, depth: int = 0) -> str:
    """Describe a bounded XML outline using only known schema names, never arbitrary XML."""
    tag = node.tag if node.tag in _SHAPE_TAGS else "other"
    fields = [name for name in _IDENTITY_FIELDS if name in node.attrib]
    if fields:
        tag += f"[{','.join(fields)}]"
    if not len(node):
        return tag
    if depth == 2:
        return tag + "(...)"
    children = [_identity_shape(child, depth + 1) for child in node[:3]]
    if len(node) > 3:
        children.append("...")
    return f"{tag}({','.join(children)})"


def _parse_identity(root: Element, check: IdentityCheck) -> tuple[str, str]:
    """Require one coherent caller identity from the authenticated PMS /user response."""
    node = root
    if root.tag == "MediaContainer" and len(root) == 1 and root[0].tag in _USER_TAGS:
        if any(field in root.attrib for field in _IDENTITY_FIELDS):
            raise PlaybackDenied
        node = root[0]

    # Generic IDs only identify a user on a User record. Never search arbitrary
    # descendants, use an account/owner ID, or join fields across records.
    pairs: tuple[tuple[str, str], ...]
    if node.tag in _USER_TAGS:
        pairs = (("id", "uuid"), *_USER_FIELDS)
    elif node.tag == "MediaContainer" and not len(node):
        pairs = _USER_FIELDS
    else:
        raise PlaybackDenied
    if any(
        child.tag in (*_IDENTITY_TAGS, *_IDENTITY_FIELDS)
        for child in node.iter()
        if child is not node
    ):
        raise PlaybackDenied
    fields = {name for name in _IDENTITY_FIELDS if name in node.attrib}
    check.has_id = any(node.get(key) for key, _ in pairs)
    check.has_uuid = any(node.get(key) for _, key in pairs)
    for id_key, uuid_key in pairs:
        if fields == {id_key, uuid_key}:
            userid, uuid = node.attrib[id_key], node.attrib[uuid_key]
            if userid.isdecimal() and uuid:
                return userid, uuid
    raise PlaybackDenied
