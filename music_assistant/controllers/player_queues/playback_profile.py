"""Private playback attribution and the intersection of two catalogue permissions."""

from __future__ import annotations

from contextlib import contextmanager
from copy import copy
from dataclasses import fields, replace
from typing import TYPE_CHECKING, overload
from urllib.parse import unquote

from music_assistant_models.enums import MediaType
from music_assistant_models.errors import InsufficientPermissions
from music_assistant_models.media_items import BrowseFolder

from music_assistant.constants import CONF_PLAYER_QUEUES
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_impersonated_user,
    set_impersonated_user,
)
from music_assistant.helpers.uri import create_uri, parse_uri

if TYPE_CHECKING:
    from collections.abc import Iterator

    from music_assistant_models.auth import User
    from music_assistant_models.media_items import MediaItemType

    from music_assistant import MusicAssistant
    from music_assistant.controllers.player_queues.state import PlayerQueueData


CONF_LIBRARY_GUARD = "library_guard"


def library_guard_enabled(mass: MusicAssistant) -> bool:
    """Read the global opt-in, including changes made while a speaker is playing."""
    return mass.config.get_raw_core_config_value(CONF_PLAYER_QUEUES, CONF_LIBRARY_GUARD) is True


async def catalogue_uri(
    mass: MusicAssistant, uri: str, allowed: set[str] | None, _depth: int = 0
) -> str:
    """Bind a domain URI to an eligible concrete instance before contacting a provider."""
    if allowed is None:
        return uri
    media_type, provider, item_id = await parse_uri(uri)
    if provider == "radio_playlist" and media_type == MediaType.PLAYLIST:
        # This built-in plugin is a virtual container, not a provider account. Its seed
        # and generated leaves still have to satisfy the same catalogue intersection.
        if _depth >= 4:
            raise InsufficientPermissions("Nested playback mixes cannot be resolved safely.")
        seed_uri = await catalogue_uri(mass, unquote(item_id), allowed, _depth + 1)
        return create_uri(media_type, provider, seed_uri)
    if provider in ("library", "builtin") or provider in allowed:
        return uri
    candidates = [
        candidate
        for candidate in mass.providers
        if candidate.domain == provider and candidate.instance_id in allowed and candidate.available
    ]
    if not candidates:
        raise InsufficientPermissions(
            "This provider is not available to both you and the playback library."
        )
    return create_uri(media_type, candidates[0].instance_id, item_id)


def common_providers(requester: User | None, owner: User | None) -> set[str] | None:
    """Return the allowed intersection; None is unrestricted, an empty set denies all."""
    filters = [
        set(user.provider_filter) for user in (requester, owner) if user and user.provider_filter
    ]
    return set.intersection(*filters) if filters else None


@overload
def require_catalogue_access(item: MediaItemType, allowed: set[str] | None) -> MediaItemType: ...


@overload
def require_catalogue_access(item: BrowseFolder, allowed: set[str] | None) -> BrowseFolder: ...


def require_catalogue_access(
    item: MediaItemType | BrowseFolder, allowed: set[str] | None
) -> MediaItemType | BrowseFolder:
    """Check an item and constrain its playback mappings without mutating cached metadata."""
    if allowed is None:
        return item
    if item.provider == "radio_playlist" and item.media_type == MediaType.PLAYLIST:
        return item
    if isinstance(item, BrowseFolder):
        if item.provider not in allowed:
            raise InsufficientPermissions(
                "This folder is not available to both you and the playback library."
            )
        return item
    mappings = item.provider_mappings
    if item.provider == "library":
        eligible = {mapping for mapping in mappings or () if mapping.provider_instance in allowed}
        if not eligible:
            raise InsufficientPermissions(
                "This item is not available to both you and the playback library."
            )
        result = copy(item)
        result.provider_mappings = eligible
        return result
    # Direct provider items must not be made eligible merely by a different library mapping.
    if item.provider not in allowed and item.provider != "builtin":
        raise InsufficientPermissions(
            "This provider is not available to both you and the playback library."
        )
    if mappings:
        result = copy(item)
        result.provider_mappings = {
            mapping
            for mapping in mappings
            if mapping.provider_instance in allowed or mapping.provider_instance == "builtin"
        }
        return result
    return item


@contextmanager
def catalogue_context(requester: User | None, owner: User | None) -> Iterator[None]:
    """Narrow catalogue resolution without granting impersonation or another user's role."""
    allowed = common_providers(requester, owner)
    previous = get_impersonated_user()
    if requester is not None:
        # Keep the caller's identity, role and player permissions. Only catalogue access is
        # narrowed; selection preferences follow the playback profile. An empty provider_filter
        # means unrestricted in MA, so a deny-all intersection needs a non-existent instance.
        effective = replace(
            requester,
            provider_filter=(sorted(allowed) if allowed else ["__no_shared_catalogue__"])
            if allowed is not None
            else [],
            preferences=owner.preferences if owner else requester.preferences,
        )
    elif owner is not None:
        effective = owner
    else:
        effective = None
    set_impersonated_user(effective)
    try:
        yield
    finally:
        set_impersonated_user(previous)


@contextmanager
def queue_transaction(data: PlayerQueueData) -> Iterator[None]:
    """Restore in-memory queue metadata if committing a validated request fails."""
    queue = data.queue
    queue_before = {
        field.name: copy(value) if isinstance(value, (list, dict, set)) else value
        for field in fields(queue)
        for value in [getattr(queue, field.name)]
    }
    data_before = {
        field.name: copy(value) if isinstance(value, (list, dict, set)) else value
        for field in fields(data)
        if field.name != "queue"
        for value in [getattr(data, field.name)]
    }
    try:
        yield
    except BaseException:
        for name, value in queue_before.items():
            setattr(queue, name, value)
        for name, value in data_before.items():
            setattr(data, name, value)
        raise
