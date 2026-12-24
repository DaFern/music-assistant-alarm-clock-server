"""Source-aware sampling for the built-in, whole-library Infinite Mix playlists."""

from __future__ import annotations

from typing import TYPE_CHECKING

from music_assistant_models.enums import SortField
from music_assistant_models.media_items import Playlist, Track

from music_assistant.controllers.music.favorites import without_disliked_tracks
from music_assistant.controllers.player_queues.constants import MANAGED_POOL_TARGET
from music_assistant.controllers.player_queues.playback_profile import require_catalogue_access
from music_assistant.providers.builtin.constants import (
    DYNAMIC_BUILTIN_PLAYLISTS,
    INFINITE_MIX_FAVORITES,
)

if TYPE_CHECKING:
    from music_assistant_models.auth import User
    from music_assistant_models.media_items import MediaItemType
    from music_assistant_models.queue_item import QueueItem

    from music_assistant import MusicAssistant
    from music_assistant.controllers.player_queues.autoplay_filters import SourceFilters


def infinite_mix_id(item: MediaItemType) -> str | None:
    """Recognize a built-in mix directly or through its library mapping."""
    if not isinstance(item, Playlist) or not item.is_dynamic:
        return None
    if item.provider == "builtin" and item.item_id in DYNAMIC_BUILTIN_PLAYLISTS:
        return item.item_id
    for mapping in item.provider_mappings:
        if mapping.provider_domain == "builtin" and mapping.item_id in DYNAMIC_BUILTIN_PLAYLISTS:
            return mapping.item_id
    return None


def mix_kind(track: Track, policy: SourceFilters) -> str:
    """Classify all copies before narrowing a library item to the shared catalogue."""
    return policy.kind([track.provider, *(m.provider_instance for m in track.provider_mappings)])


async def sample_mix(
    mass: MusicAssistant,
    owner: User,
    mix_id: str,
    policy: SourceFilters,
    allowed: set[str] | None,
) -> tuple[list[Track], list[Track]]:
    """Sample bounded, separate pools so sparse results never relax source or favorites rules."""
    active = set(mass.music.get_active_provider_instances())
    if owner.provider_filter:
        active.intersection_update(owner.provider_filter)
    if allowed is not None:
        active.intersection_update(allowed)
    normal: list[Track] = []
    seasonal: list[Track] = []
    for kind, pool in (("normal", normal), ("seasonal", seasonal)):
        instances = sorted(instance for instance in active if policy.kind([instance]) == kind)
        if not instances:
            continue
        # Like the built-in generator, over-sample under the playback user's library
        # context. The managed pool gates recency *after* the non-negotiable filters.
        tracks = await mass.music.tracks.library_items(
            favorite=True if mix_id == INFINITE_MIX_FAVORITES else None,
            provider=instances,
            limit=MANAGED_POOL_TARGET * 3,
            sort_field=SortField.RANDOM,
            summary=False,
        )
        for track in await without_disliked_tracks(mass, owner.user_id, tracks):
            if mix_kind(track, policy) != kind or not any(
                m.available and m.provider_instance in instances for m in track.provider_mappings
            ):
                continue
            candidate = require_catalogue_access(track, active)
            if (
                isinstance(candidate, Track)
                and candidate.available
                and mass.music.is_item_playable_for_user(candidate, owner)
            ):
                pool.append(candidate)
    return normal, seasonal


def regular_run(
    items: list[QueueItem], mix_uris: set[str], policy: SourceFilters, userid: str | None
) -> int:
    """Count preceding generated regular picks, including those restored from cache."""
    count = 0
    for item in reversed(items):
        origin = item.origin.container if item.origin else None
        if not origin or item.userid != userid or not isinstance(item.media_item, Track):
            continue
        if origin.uri not in mix_uris and not (
            origin.provider == "builtin" and origin.item_id in DYNAMIC_BUILTIN_PLAYLISTS
        ):
            continue
        if mix_kind(item.media_item, policy) != "normal":
            break
        count += 1
        if count >= policy.interval - 1:
            break
    return count
