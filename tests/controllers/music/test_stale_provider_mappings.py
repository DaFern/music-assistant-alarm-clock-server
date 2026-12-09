"""Tests that a library sync drops mappings to items the provider no longer has."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

from music_assistant_models.enums import MediaType, ProviderType
from music_assistant_models.errors import InvalidDataError

from music_assistant.constants import CONF_ENTRY_LIBRARY_SYNC_DELETIONS, CONF_LOG_LEVEL
from music_assistant.models.music_provider import MusicProvider

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    import pytest

INSTANCE_ID = "test--1"
# provider album id -> library db id the sync hands out for it
LISTED_ALBUMS = {"album_1": 1, "album_2": 2}
# the provider's mappings in the library: album 1 still carries the id of the file it replaced
MAPPING_ROWS = [
    {"item_id": 1, "provider_item_id": "album_1"},
    {"item_id": 1, "provider_item_id": "replaced_1"},
    {"item_id": 2, "provider_item_id": "album_2"},
]


class LocalLibraryProvider(MusicProvider):
    """Provider whose catalog is its library, like a media server or local files."""

    #: provider album id -> library db id, for each album the provider lists
    listed_albums: dict[Any, int] = LISTED_ALBUMS
    #: provider album id to drop while listing the library, reported as skipped
    skip_item_id: str | None = None
    #: report the skipped album without an id, which makes the run incomplete
    skip_unidentified: bool = False

    @property
    def is_streaming_provider(self) -> bool:
        """Return whether the catalog is larger than the library."""
        return False

    async def get_library_albums(self) -> AsyncGenerator[Any]:
        """Yield the listed albums, dropping the one to skip."""
        if self.skip_unidentified:
            self.report_skipped_sync_item(MediaType.ALBUM, None, InvalidDataError("no id"))
        for item_id in (*self.listed_albums, self.skip_item_id):
            if item_id is None:
                continue
            if item_id == self.skip_item_id:
                self.report_skipped_sync_item(
                    MediaType.ALBUM, item_id, InvalidDataError("no artist")
                )
                continue
            album = MagicMock()
            album.item_id = item_id
            album.name = f"Album {item_id}"
            album.favorite = False
            album.metadata.genres = None
            album.provider_mappings = [MagicMock()]
            yield album


class StreamingProvider(LocalLibraryProvider):
    """Provider whose catalog is larger than the library it syncs."""

    @property
    def is_streaming_provider(self) -> bool:
        """Return whether the catalog is larger than the library."""
        return True


def _build_mass(
    listed_albums: dict[Any, int] = LISTED_ALBUMS,
    mapping_rows: list[dict[str, Any]] = MAPPING_ROWS,
) -> MagicMock:
    """
    Return a mocked mass holding the given mappings and listed albums in its library.

    :param listed_albums: Provider album id -> library db id of each listed album.
    :param mapping_rows: The provider's mapping rows in the library.
    """
    mass = MagicMock()
    mass.cache.get = AsyncMock(return_value=list(listed_albums.values()))
    mass.cache.set = AsyncMock()
    mass.music.library_supported = MagicMock(return_value=True)
    mass.music.genres.sync_media_item_genres = AsyncMock()

    albums = mass.music.albums
    albums.get_library_item_sync_details = AsyncMock(return_value=None)

    async def add_item_to_library(prov_item: Any) -> Any:
        return MagicMock(item_id=listed_albums[prov_item.item_id], favorite=False)

    albums.add_item_to_library = AsyncMock(side_effect=add_item_to_library)

    async def iter_items(_table: str, match: dict[str, Any]) -> AsyncGenerator[dict[str, Any]]:
        assert match == {"media_type": "album", "provider_instance": INSTANCE_ID}
        for row in mapping_rows:
            yield row

    mass.music.database.iter_items = iter_items
    mass.music.get_controller = MagicMock(return_value=AsyncMock())
    return mass


def _build_provider(
    mass: MagicMock,
    cls: type[LocalLibraryProvider] = LocalLibraryProvider,
    sync_deletions: bool = True,
) -> LocalLibraryProvider:
    """Return a provider instance wired to the given (mocked) mass."""
    manifest = MagicMock()
    manifest.type = ProviderType.MUSIC
    manifest.domain = "test"
    config = MagicMock()
    config.instance_id = INSTANCE_ID
    config.domain = "test"
    values = {CONF_LOG_LEVEL: "GLOBAL", CONF_ENTRY_LIBRARY_SYNC_DELETIONS.key: sync_deletions}
    config.get_value.side_effect = lambda key, default=None: values.get(key, default)
    return cls(mass, manifest, config)


def _removed_mappings(mass: MagicMock) -> list[tuple[Any, ...]]:
    """Return the (db id, provider instance, provider item id) of each removed mapping."""
    controller = mass.music.get_controller.return_value
    return [call.args for call in controller.remove_provider_mapping.await_args_list]


async def test_mapping_to_an_item_the_provider_no_longer_lists_is_removed() -> None:
    """
    A replaced file leaves the library item with a mapping to the deleted provider item.

    That mapping still looks playable, so playback fails whenever it is the one picked.
    """
    mass = _build_mass()

    await _build_provider(mass).sync_library(MediaType.ALBUM)

    assert _removed_mappings(mass) == [(1, INSTANCE_ID, "replaced_1")]


async def test_streaming_provider_keeps_mappings_it_did_not_list() -> None:
    """An item that is not in a streaming library may still be in its catalog."""
    mass = _build_mass()

    await _build_provider(mass, cls=StreamingProvider).sync_library(MediaType.ALBUM)

    assert _removed_mappings(mass) == []


async def test_mappings_are_kept_when_sync_deletions_are_disabled() -> None:
    """Removing a mapping is a deletion, so it follows the library sync deletions option."""
    mass = _build_mass()

    await _build_provider(mass, sync_deletions=False).sync_library(MediaType.ALBUM)

    assert _removed_mappings(mass) == []


async def test_mappings_are_kept_when_the_run_is_incomplete() -> None:
    """A run that could not say what it dropped is no basis for removing anything."""
    mass = _build_mass()
    provider = _build_provider(mass)
    provider.skip_unidentified = True

    await provider.sync_library(MediaType.ALBUM)

    assert _removed_mappings(mass) == []


async def test_skipped_item_keeps_its_mapping() -> None:
    """An item the provider could not read is still on the provider."""
    mass = _build_mass()
    provider = _build_provider(mass)
    provider.skip_item_id = "replaced_1"

    await provider.sync_library(MediaType.ALBUM)

    assert _removed_mappings(mass) == []


async def test_numeric_item_ids_match_the_mappings_stored_as_text() -> None:
    """A provider that lists its id's as numbers only loses the mapping it no longer has."""
    # the library stores the id's as text
    listed_albums = {101: 1, 102: 2}
    mapping_rows = [
        {"item_id": 1, "provider_item_id": "101"},
        {"item_id": 1, "provider_item_id": "99"},
        {"item_id": 2, "provider_item_id": "102"},
    ]
    mass = _build_mass(listed_albums, mapping_rows)
    provider = _build_provider(mass)
    provider.listed_albums = listed_albums

    await provider.sync_library(MediaType.ALBUM)

    assert _removed_mappings(mass) == [(1, INSTANCE_ID, "99")]


async def test_nothing_is_removed_when_the_listed_ids_do_not_match_the_library(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    Every synced item keeps a mapping to an item the provider listed.

    When the pass would take all of them from an item, the id's do not compare, and going
    ahead would empty the library.
    """
    listed_albums = {"other_1": 1, "other_2": 2}
    mass = _build_mass(listed_albums, MAPPING_ROWS)
    provider = _build_provider(mass)
    provider.listed_albums = listed_albums

    with caplog.at_level(logging.WARNING):
        await provider.sync_library(MediaType.ALBUM)

    assert _removed_mappings(mass) == []
    assert "Not removing stale album mappings" in caplog.text


class AuthoritativeLibraryProvider(LocalLibraryProvider):
    """Source with a full listing scoped to its connected account."""

    def has_authoritative_library_snapshot(self, media_type: MediaType) -> bool:
        """Reconcile only the media types covered by the listing."""
        return media_type == MediaType.ALBUM


async def test_authoritative_sync_prunes_revoked_mapping_without_previous_cache() -> None:
    """A shared catalogue item loses only the revoked account's mapping."""
    mappings = [*MAPPING_ROWS, {"item_id": 3, "provider_item_id": "revoked"}]
    mass = _build_mass(mapping_rows=mappings)
    mass.cache.get.return_value = None
    await _build_provider(mass, cls=AuthoritativeLibraryProvider).sync_library(MediaType.ALBUM)

    controller = mass.music.get_controller.return_value
    assert set(_removed_mappings(mass)) == {
        (1, INSTANCE_ID, "replaced_1"),
        (3, INSTANCE_ID, "revoked"),
    }
    controller.remove_item_from_library.assert_not_awaited()
    controller.set_provider_mappings.assert_not_awaited()


async def test_authoritative_sync_preserves_known_skipped_out_of_snapshot() -> None:
    """A known item which could not be parsed is not a confirmed revocation."""
    mappings = [*MAPPING_ROWS, {"item_id": 3, "provider_item_id": "skipped"}]
    mass = _build_mass(mapping_rows=mappings)
    provider = _build_provider(mass, cls=AuthoritativeLibraryProvider)
    provider.skip_item_id = "skipped"
    await provider.sync_library(MediaType.ALBUM)

    assert _removed_mappings(mass) == [(1, INSTANCE_ID, "replaced_1")]


async def test_authoritative_sync_does_not_prune_after_incomplete_run() -> None:
    """An incomplete listing is not evidence that access was removed."""
    mappings = [*MAPPING_ROWS, {"item_id": 3, "provider_item_id": "unknown"}]
    mass = _build_mass(mapping_rows=mappings)
    provider = _build_provider(mass, cls=AuthoritativeLibraryProvider)
    provider.skip_unidentified = True
    await provider.sync_library(MediaType.ALBUM)

    assert _removed_mappings(mass) == []


async def test_successful_empty_authoritative_snapshot_removes_account_mappings() -> None:
    """A complete, genuinely empty source must not retain stale results."""
    mass = _build_mass(listed_albums={})
    provider = _build_provider(mass, cls=AuthoritativeLibraryProvider)
    provider.listed_albums = {}
    await provider.sync_library(MediaType.ALBUM)

    assert len(_removed_mappings(mass)) == len(MAPPING_ROWS)
    assert all(provider_id == INSTANCE_ID for _, provider_id, _ in _removed_mappings(mass))
