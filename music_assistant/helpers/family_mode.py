"""Standard Family Mode for Music Assistant track queues."""

from __future__ import annotations

import asyncio
import hashlib
import re
from typing import TYPE_CHECKING

from music_assistant_models.errors import InvalidDataError, MediaNotFoundError
from music_assistant_models.media_items import Track

if TYPE_CHECKING:
    from music_assistant_models.player_queue import PlayerQueue
    from music_assistant_models.queue_item import QueueItem

    from music_assistant import MusicAssistant

FAMILY_MODE = "family_mode"
CURRENT_EXPLICIT = "current_explicit"
_MARKS = "family_explicit_marks"
_FLAGGED = "family_mode_flagged"
_PROFANITY = re.compile(
    r"(?<![^\W_])(?:"
    r"(?:mother|mutha)?fuck(?:s|ed|ers?|ing?|ery|heads?|wits?)?|"
    r"(?:bull|horse|dog|dip|bat|chicken)?shit(?:s|ty|ting|ted|heads?|e)?|"
    r"ass(?:es|holes?)?|arse(?:s|holes?)?|bitch(?:es|y|ing?)?|bastards?|"
    r"bollocks|bugger(?:s|ed|ing)?|cunts?|"  # codespell:ignore cunts
    r"cock(?:s|suckers?)?|dick(?:s|heads?)?|"
    r"pricks?|twats?|wank(?:s|ers?|ed|ing)?|piss(?:ed|es|ing)?|"
    r"sluts?|whores?|puss(?:y|ies)|crap(?:py)?|(?:god)?damn(?:ed|it)?|"
    r"nigg(?:a|er)s?|faggots?"
    r")(?![^\W_])",
    re.IGNORECASE,
)


class FamilyModeBlocked(MediaNotFoundError):
    """A track that stays playable when Family Mode is switched off."""


def family_mode_enabled(queue: PlayerQueue) -> bool:
    """Treat queues created before the toggle existed as unrestricted."""
    return getattr(queue, "extra_attributes", {}).get(FAMILY_MODE) is True


def flagged_track(track: Track) -> bool:
    """Check track-specific evidence; missing ratings and lyrics are allowed."""
    return (
        track.metadata.explicit is True
        or "explicit" in track.name.casefold()
        or "explicit" in (track.version or "").casefold()
        or any(
            text and _PROFANITY.search(text)
            for text in (track.metadata.lyrics, track.metadata.lrc_lyrics)
        )
    )


def remember_track_flags(item: QueueItem) -> bool:
    """Return whether new evidence must be persisted with the slim queue item."""
    if (
        not item.extra_attributes.get(_FLAGGED)
        and isinstance(item.media_item, Track)
        and flagged_track(item.media_item)
    ):
        item.extra_attributes[_FLAGGED] = True
        return True
    return False


def _track_keys(track: Track, *, include_legacy: bool = False) -> set[str]:
    """Match a library recording and its exact source copies, never a title or artist."""
    identities = {(track.provider, track.item_id)}
    if track.provider == "library" and track.provider_mappings:
        # Library row numbers can be reused after a rescan. Keep stable source IDs instead.
        identities = {(m.provider_instance, m.item_id) for m in track.provider_mappings}
    elif track.provider != "library":
        # Streaming listings may name the service rather than the source. Use
        # the same unambiguous mapping as the list editor for new marks, but
        # keep recognising and undoing existing domain-based player marks.
        sources = {
            (m.provider_instance, m.item_id)
            for m in track.provider_mappings
            if m.provider_domain == track.provider and m.item_id == track.item_id
        }
        if len(sources) == 1:
            identities = identities | sources if include_legacy else sources
    return {
        hashlib.sha256(f"{len(provider)}:{provider}{item_id}".encode()).hexdigest()
        for provider, item_id in identities
    }


def _marks(mass: MusicAssistant) -> dict[str, list[str]]:
    """Read the local household marks, independent of metadata and queue caches."""
    marks = mass.config.get(_MARKS)
    return marks if isinstance(marks, dict) else {}


def _marked(track: Track, marks: dict[str, list[str]]) -> bool:
    return bool(marks) and any(key in marks for key in _track_keys(track, include_legacy=True))


def explicit_status(mass: MusicAssistant, item: QueueItem | None) -> str | None:
    """Only a manual mark is reversible; detection always takes precedence."""
    if item is None or not isinstance(item.media_item, Track):
        return None
    if item.extra_attributes.get(_FLAGGED) is True:
        return "detected"
    return track_status(mass, item.media_item)


def track_status(mass: MusicAssistant, track: Track) -> str:
    """Rate a full recording without enqueuing it or dropping its lyrics."""
    if flagged_track(track):
        return "detected"
    return "manual" if _marked(track, _marks(mass)) else "unmarked"


def recording_revision(track: Track) -> str:
    """Bind a list action to the source identities seen before a possible rescan."""
    return hashlib.sha256("".join(sorted(_track_keys(track))).encode()).hexdigest()


def matches_mark(item: QueueItem | None, changed: set[str]) -> bool:
    """Check whether an item belongs to a changed recording."""
    return bool(
        item
        and isinstance(item.media_item, Track)
        and not _track_keys(item.media_item, include_legacy=True).isdisjoint(changed)
    )


def set_manual_mark(mass: MusicAssistant, item: QueueItem | Track, enabled: bool) -> set[str]:
    """Change a recording's local mark and return the affected source keys."""
    track = item if isinstance(item, Track) else item.media_item
    status = track_status(mass, item) if isinstance(item, Track) else explicit_status(mass, item)
    if not isinstance(track, Track) or status == "detected":
        raise InvalidDataError("Only manual explicit marks can be edited")
    if (status == "manual") == enabled:
        return set()
    # Publish a new snapshot in one event-loop turn. A pool worker can still be
    # screening against the previous one, and playback checks the latest again.
    marks = _marks(mass).copy()
    keys = _track_keys(track, include_legacy=not enabled)
    if enabled:
        marks.update(dict.fromkeys(keys, sorted(keys)))
    else:
        keys = {alias for key in keys for alias in marks.get(key, ())}
        for alias in keys:
            marks.pop(alias, None)
    mass.config.set(_MARKS, marks, immediate=True)
    return keys


def blocked_item(mass: MusicAssistant, queue: PlayerQueue, item: QueueItem) -> bool:
    """Check both listing evidence and the actual track selected for playback."""
    return family_mode_enabled(queue) and explicit_status(mass, item) in ("manual", "detected")


async def family_candidates(
    mass: MusicAssistant, queue: PlayerQueue, tracks: list[Track]
) -> list[Track]:
    """Screen normal and seasonal pools before selection, off the playback loop."""
    if not tracks or not family_mode_enabled(queue):
        return tracks
    marks = _marks(mass)
    return await asyncio.to_thread(
        lambda: [
            track for track in tracks if not flagged_track(track) and not _marked(track, marks)
        ]
    )
