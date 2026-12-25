"""Standard Family Mode for Music Assistant track queues."""

from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING

from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import Track

if TYPE_CHECKING:
    from music_assistant_models.player_queue import PlayerQueue
    from music_assistant_models.queue_item import QueueItem

FAMILY_MODE = "family_mode"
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


def blocked_item(queue: PlayerQueue, item: QueueItem) -> bool:
    """Check both listing evidence and the actual track selected for playback."""
    return (
        family_mode_enabled(queue)
        and isinstance(item.media_item, Track)
        and (item.extra_attributes.get(_FLAGGED) is True or flagged_track(item.media_item))
    )


async def family_candidates(queue: PlayerQueue, tracks: list[Track]) -> list[Track]:
    """Screen normal and seasonal pools before selection, off the playback loop."""
    if not tracks or not family_mode_enabled(queue):
        return tracks
    return await asyncio.to_thread(lambda: [track for track in tracks if not flagged_track(track)])
