"""Per-player request identity for Plex queue operations."""

from __future__ import annotations

from typing import Any

from plexapi.playqueue import PlayQueue


class WindowedPlayQueue(PlayQueue):  # type: ignore[misc]
    """Keep PlexAPI's selected item relative to the returned window."""

    def __getitem__(self, index: Any) -> Any:
        """Resolve the selection by ID when PlexAPI loads a partial response."""
        # PlexAPI constructs selectedItem by indexing a window with an absolute
        # offset. A continuation page may not even contain that selection.
        if "selectedItem" not in vars(self) and index == self.playQueueSelectedItemOffset:
            selected = self.playQueueSelectedItemID
            return next(
                (i for i in self.items if selected and vars(i).get("playQueueItemID") == selected),
                None,
            )
        return super().__getitem__(index)


class PlayerQueueClient:
    """Delegate to a Plex server without changing its shared headers or credentials."""

    def __init__(self, server: Any, headers: dict[str, str]) -> None:
        """Bind a player's request headers to an existing authenticated server."""
        self._server = server
        self._headers = dict(headers)

    def __getattr__(self, name: str) -> Any:
        """Expose the underlying plexapi server attributes."""
        return getattr(self._server, name)

    def query(self, key: str, **kwargs: Any) -> Any:
        """Send a request with this player's identity and the source's existing token."""
        headers = dict(kwargs.pop("headers", None) or {})
        headers.update(self._headers)
        return self._server.query(key, headers=headers, **kwargs)
