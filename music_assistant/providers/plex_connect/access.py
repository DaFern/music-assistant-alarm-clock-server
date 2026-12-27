"""Resolve a Companion request against the configured PMS and MA music sources."""

from __future__ import annotations

import asyncio
import re
import secrets
from dataclasses import dataclass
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

    from aiohttp import web
    from music_assistant_models.auth import User
    from music_assistant_models.media_items import Track

    from music_assistant.providers.plex import PlexProvider

_IDENTITY_LIMIT = Throttler(10)
_MEDIA_LIMIT = Throttler(25)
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
    outcome: str = "unverified"


@dataclass(frozen=True, slots=True)
class PlaybackBinding:
    """One verified queue generation. Never retain a controller's credential."""

    userid: str | None
    sources: tuple[PlexProvider, ...]
    client: PlayerQueueClient
    identity: tuple[str, str] | None = None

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
        for item, track in zip(data.items[start:], tracks, strict=True):
            if (
                item.userid != self.userid
                or plex_key_for_item(item.media_item, track.provider) != track.item_id
            ):
                raise PlaybackDenied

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


async def authorize(
    provider: PlexProvider,
    player_id: str,
    headers: dict[str, str],
    request: web.Request,
    check: IdentityCheck,
) -> tuple[PlaybackBinding, User | None]:
    """Bind a verified Plex account to exactly one MA owner on this server."""
    check.credential_present = (
        "token" in request.query
        or "X-Plex-Token" in request.headers
        or "X-Plex-Token" in request.query
    )
    machine = provider._plex_server.machineIdentifier
    if (
        not machine
        or request.query.getall("providerIdentifier", ["com.plexapp.plugins.library"])
        != ["com.plexapp.plugins.library"]
        or any(
            request.query.getall(field, [machine]) != [machine]
            for field in ("machineIdentifier", "source")
        )
    ):
        raise PlaybackDenied
    credentials = request.query.getall("token", [])
    if not credentials:
        credentials = request.headers.getall("X-Plex-Token", []) + request.query.getall(
            "X-Plex-Token", []
        )
    if len(credentials) > 1 or (credentials and not re.fullmatch(r"[!-~]{1,2048}", credentials[0])):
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
            provider._baseurl, headers["X-Plex-Client-Identifier"], credentials[0], check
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


def _account_sources(
    provider: PlexProvider, identity: tuple[str, str]
) -> tuple[str | None, tuple[PlexProvider, ...]]:
    """Resolve a verified account again whenever its ownership may have changed."""
    mass = provider.mass
    access = music_sources_access(mass)
    machine = provider._plex_server.machineIdentifier
    sources = tuple(
        source
        for candidate in mass.get_provider_instances("plex", provider_type=ProviderType.MUSIC)
        if (source := cast("PlexProvider", candidate))._plex_server.machineIdentifier == machine
        and source._baseurl.rstrip("/") == provider._baseurl.rstrip("/")
        and source._get_library_type() == LIBRARY_TYPE_MUSIC
        and source.instance_id in access
        and _matches(source, identity)
    )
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
    base_url: str, client_id: str, credential: str, check: IdentityCheck
) -> tuple[str, str]:
    """Ask only the configured PMS for the current user, isolated from provider credentials."""
    url = f"{base_url.rstrip('/')}/user"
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
    return _parse_identity(root, check)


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
