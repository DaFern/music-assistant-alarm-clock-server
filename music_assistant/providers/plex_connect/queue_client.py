"""Per-player request identity for Plex queue operations."""

from __future__ import annotations

from typing import Any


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
