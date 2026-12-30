"""Playback ownership, permission intersections, transactional failure and safe viewer labels."""

from __future__ import annotations

import asyncio
from contextvars import copy_context
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
from music_assistant_models.auth import User
from music_assistant_models.enums import PlaybackState, QueueOption
from music_assistant_models.errors import InsufficientPermissions, MediaNotFoundError, RateLimited
from music_assistant_models.media_items import ProviderMapping

from music_assistant.constants import ATTR_PLAY_ACTION_IN_PROGRESS
from music_assistant.controllers.music.recency import RecencySnapshot
from music_assistant.controllers.player_queues.media_resolver import ResolvedItem
from music_assistant.controllers.player_queues.playback_profile import (
    catalogue_context,
    catalogue_uri,
    common_providers,
    require_catalogue_access,
)
from music_assistant.controllers.player_queues.state import PlayerQueueData
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_current_user,
    set_current_user,
    set_impersonated_user,
)

from .test_play_next_on_dynamic_queue import (
    NOW,
    _dynamic_playing_queue,
)
from .test_play_next_on_dynamic_queue import (
    _controller as _dynamic_controller,
)
from .test_play_next_on_dynamic_queue import (
    _track as _dynamic_track,
)
from .test_play_request_timeout import _controller, _track

LOADER = "music_assistant.controllers.player_queues.queue_loader"


def _user(name: str, providers: list[str] | None = None, role: str = "user") -> User:
    return User(
        user_id=f"user-{name}",
        username=f"{name}@example.invalid",
        role=role,
        display_name=name,
        provider_filter=providers or [],
    )


@pytest.fixture(autouse=True)
def clean_context() -> Any:
    """Keep identity state isolated between tests."""
    set_current_user(None)
    set_impersonated_user(None)
    yield
    set_current_user(None)
    set_impersonated_user(None)


def _owned() -> tuple[Any, User, User]:
    ctrl, _lock = _controller()
    ctrl.mass.config.get_raw_core_config_value.return_value = True
    ctrl._chapters = Mock()
    owner, requester = _user("A"), _user("B")
    data = ctrl._queue_data["q1"]
    data.userid = owner.user_id
    data.playback_profile_known = True
    data.queue.current_item = data.items[0]
    data.queue.current_index = 0
    data.queue.state = PlaybackState.PAUSED
    data.queue.extra_attributes[ATTR_PLAY_ACTION_IN_PROGRESS] = False
    data.enqueued_media_items = [data.items[0].media_item]
    data.autoplay_override = False
    ctrl.mass.webserver.auth.get_user = AsyncMock(return_value=owner)
    return ctrl, owner, requester


@pytest.mark.parametrize("setting", [None, False])
@pytest.mark.parametrize("option", [QueueOption.ADD, QueueOption.NEXT])
async def test_stock_addition_keeps_requester_and_queue_owner(
    setting: bool | None, option: QueueOption
) -> None:
    """An upgrade keeps stock item attribution even across disjoint catalogues."""
    ctrl, owner, requester = _owned()
    owner.provider_filter = ["other"]
    requester.provider_filter = ["test"]
    ctrl.mass.config.get_raw_core_config_value.return_value = setting
    with patch(f"{LOADER}.get_current_user", return_value=requester):
        await ctrl.play_media("q1", _track("new"), option)
    data = ctrl._queue_data["q1"]
    assert data.userid == owner.user_id
    assert data.items[-1].userid == requester.user_id
    ctrl.mass.music.check_item_playable_for_user.assert_called_with(
        data.items[-1].media_item, requester
    )
    ctrl.mass.webserver.auth.get_user.assert_not_awaited()


@pytest.mark.parametrize("option", [QueueOption.ADD, QueueOption.NEXT, None])
async def test_another_viewers_addition_preserves_profile_and_playback(
    option: QueueOption | None,
) -> None:
    """Add/next, including a config default, keep the profile and current item."""
    ctrl, owner, requester = _owned()
    data = ctrl._queue_data["q1"]
    before = data.items[0]
    ctrl.get_config_value = Mock(return_value=QueueOption.ADD.value)
    with patch(f"{LOADER}.get_current_user", return_value=requester):
        await ctrl.play_media("q1", _track("new"), option)
    assert data.userid == owner.user_id
    assert data.queue.current_item is before
    assert before in data.items
    assert data.queue.state == PlaybackState.PAUSED
    assert data.enqueued_media_items[0] == before.media_item
    assert data.autoplay_override is False
    assert ctrl._media_resolver._resolve_media_items.call_args.kwargs["userid"] == owner.user_id
    ctrl.play_index.assert_not_awaited()


@pytest.mark.parametrize("option", [QueueOption.ADD, QueueOption.NEXT, QueueOption.REPLACE])
async def test_an_empty_resolution_changes_nothing(option: QueueOption) -> None:
    """Unavailable batches preserve every persisted field."""
    ctrl, owner, requester = _owned()
    data = ctrl._queue_data["q1"]
    before = data.to_cache()
    items = list(data.items)
    ctrl._media_resolver._resolve_media_items = AsyncMock(return_value=[])
    with (
        patch(f"{LOADER}.get_current_user", return_value=requester),
        pytest.raises(MediaNotFoundError),
    ):
        await ctrl.play_media("q1", _track("missing"), option)
    assert data.to_cache() == before
    assert data.items == items
    assert data.userid == owner.user_id


async def test_rate_limited_start_keeps_new_queue_and_profile_for_retry() -> None:
    """A refused start preserves the loaded tracks under the requesting profile."""
    ctrl, _, requester = _owned()
    data = ctrl._queue_data["q1"]
    refusal = RateLimited("Wait", backoff_time=3600)
    ctrl.play_index.side_effect = refusal
    with (
        patch(f"{LOADER}.get_current_user", return_value=requester),
        pytest.raises(RateLimited) as err,
    ):
        await ctrl.play_media("q1", _track("new"), QueueOption.REPLACE)
    assert err.value is refusal
    assert data.userid == requester.user_id
    assert [item.uri for item in data.items] == [_track("new").uri]
    assert not data.profile_committing
    ctrl.play_index.assert_awaited_once()


async def test_rate_limit_before_start_restores_previous_profile_and_queue() -> None:
    """A rate limit before the queue is loaded must still roll back the transaction."""
    ctrl, owner, requester = _owned()
    data = ctrl._queue_data["q1"]
    before = data.to_cache()
    items = list(data.items)
    ctrl._apply_shuffle = AsyncMock(side_effect=RateLimited("Wait", backoff_time=3600))
    with patch(f"{LOADER}.get_current_user", return_value=requester), pytest.raises(RateLimited):
        await ctrl.play_media("q1", _track("new"), QueueOption.REPLACE)
    assert data.userid == owner.user_id
    assert data.items == items
    assert data.to_cache() == before
    ctrl.play_index.assert_not_awaited()


async def test_failed_start_restores_previous_profile_and_queue_metadata() -> None:
    """An explicit player rejection rolls back the in-memory queue transaction."""
    ctrl, owner, requester = _owned()
    data = ctrl._queue_data["q1"]
    before = data.to_cache()
    items = list(data.items)
    ctrl.play_index.side_effect = RuntimeError("player rejected request")
    with patch(f"{LOADER}.get_current_user", return_value=requester), pytest.raises(RuntimeError):
        await ctrl.play_media("q1", _track("new"), QueueOption.REPLACE)
    assert data.userid == owner.user_id
    assert data.items == items
    assert data.to_cache() == before


@pytest.mark.parametrize("anonymous", [False, True])
async def test_empty_queue_does_not_inherit_a_stale_profile(anonymous: bool) -> None:
    """An empty queue establishes fresh attribution, including trusted anonymous starts."""
    ctrl, _owner, requester = _owned()
    data = ctrl._queue_data["q1"]
    data.items = []
    data.queue.items = 0
    data.queue.current_item = None
    data.queue.current_index = None
    with patch(f"{LOADER}.get_current_user", return_value=None if anonymous else requester):
        await ctrl.play_media("q1", _track("new"), QueueOption.ADD)
    assert data.userid == (None if anonymous else requester.user_id)
    assert data.playback_profile_known
    assert [item.item_id for item in data.enqueued_media_items] == ["new"]
    restored = PlayerQueueData.from_cache(data.to_cache(), data.items_to_cache())
    assert restored.userid == data.userid
    assert restored.playback_profile_known


@pytest.mark.parametrize("restricted", ["owner", "requester", "both"])
async def test_restricted_additions_reject_the_whole_batch(restricted: str) -> None:
    """Neither party's provider restrictions can be bypassed."""
    ctrl, owner, requester = _owned()
    if restricted in ("owner", "both"):
        owner.provider_filter = ["other"]
    if restricted in ("requester", "both"):
        requester.provider_filter = ["other"]
    data = ctrl._queue_data["q1"]
    before = data.to_cache()
    with (
        patch(f"{LOADER}.get_current_user", return_value=requester),
        pytest.raises(InsufficientPermissions),
    ):
        await ctrl.play_media("q1", [_track("new"), _track("restricted")], QueueOption.ADD)
    assert data.to_cache() == before
    ctrl._media_resolver._resolve_media_items.assert_not_awaited()
    ctrl.mass.music.mark_item_played.assert_not_called()


async def test_authorized_shared_provider_is_bound_before_resolution() -> None:
    """A common eligible instance permits addition without changing attribution."""
    ctrl, owner, requester = _owned()
    owner.provider_filter = requester.provider_filter = ["test"]
    new = _track("new")
    ctrl.mass.music.get_item_by_uri = AsyncMock(return_value=new)
    with patch(f"{LOADER}.get_current_user", return_value=requester):
        await ctrl.play_media("q1", new, QueueOption.ADD)
    assert ctrl._queue_data["q1"].userid == owner.user_id
    assert ctrl._queue_data["q1"].items[-1].media_item.item_id == "new"


async def test_a_deleted_owner_is_not_replaced_by_the_viewer() -> None:
    """Missing owners fail closed rather than inheriting a viewer's credentials."""
    ctrl, owner, requester = _owned()
    ctrl.mass.webserver.auth.get_user.return_value = None
    with (
        patch(f"{LOADER}.get_current_user", return_value=requester),
        pytest.raises(InsufficientPermissions),
    ):
        await ctrl.play_media("q1", _track("new"), QueueOption.NEXT)
    assert ctrl._queue_data["q1"].userid == owner.user_id


async def test_a_restricted_expanded_member_rolls_back_the_whole_request() -> None:
    """A permitted container cannot smuggle in a leaf from a different provider."""
    ctrl, owner, requester = _owned()
    owner.provider_filter = requester.provider_filter = ["test"]
    source = _track("source")
    restricted = _track("restricted")
    restricted.provider = "forbidden"
    ctrl.mass.music.get_item_by_uri = AsyncMock(return_value=source)
    ctrl._media_resolver._resolve_media_items = AsyncMock(
        return_value=[ResolvedItem(source), ResolvedItem(restricted)]
    )
    before = ctrl._queue_data["q1"].to_cache()
    with (
        patch(f"{LOADER}.get_current_user", return_value=requester),
        pytest.raises(InsufficientPermissions),
    ):
        await ctrl.play_media("q1", source, QueueOption.ADD)
    assert ctrl._queue_data["q1"].to_cache() == before
    ctrl.mass.music.mark_item_played.assert_not_called()


async def test_an_anonymous_automation_add_does_not_steal_the_profile() -> None:
    """A hardware/automation addition still uses the existing user's attribution."""
    ctrl, owner, _requester = _owned()
    with patch(f"{LOADER}.get_current_user", return_value=None):
        await ctrl.play_media("q1", _track("new"), QueueOption.NEXT)
    assert ctrl._queue_data["q1"].userid == owner.user_id
    assert ctrl._media_resolver._resolve_media_items.call_args.kwargs["userid"] == owner.user_id


def test_empty_intersection_does_not_mean_unrestricted_or_grant_a_role() -> None:
    """The restricted resolution context never grants an administrator role."""
    requester = _user("B", ["caller-only"])
    owner = _user("A", ["owner-only"], "admin")
    set_current_user(requester)
    assert common_providers(requester, owner) == set()
    with catalogue_context(requester, owner):
        effective = get_current_user()
        assert effective is not None
        assert effective.user_id == requester.user_id
        assert effective.role == "user"
        assert effective.provider_filter
        assert not set(effective.provider_filter) & {"caller-only", "owner-only"}
    assert get_current_user() is requester


def test_library_mappings_are_constrained_without_mutating_cached_items() -> None:
    """Stream fallback cannot select a mapping outside the permission intersection."""
    track = _track("new")
    track.provider = "library"
    track.provider_mappings.add(
        ProviderMapping(item_id="secret", provider_domain="test", provider_instance="secret")
    )
    filtered = require_catalogue_access(track, {"test"})
    assert {mapping.provider_instance for mapping in filtered.provider_mappings} == {"test"}
    assert len(track.provider_mappings) == 2


async def test_same_domain_uri_never_falls_back_to_a_forbidden_instance() -> None:
    """Domain aliases select only an allowed concrete instance."""
    ctrl, _owner, _requester = _owned()
    ctrl.mass.providers = [
        Mock(domain="test", instance_id="test--private", available=True),
        Mock(domain="test", instance_id="test--shared", available=True),
    ]
    assert (
        await catalogue_uri(ctrl.mass, "test://track/new", {"test--shared"})
        == "test--shared://track/new"
    )
    with pytest.raises(InsufficientPermissions):
        await catalogue_uri(ctrl.mass, "test--private://track/new", {"test--shared"})


async def test_virtual_endless_mixes_validate_the_seed_not_a_plugin_account() -> None:
    """Existing endless mixes remain usable without treating the plugin as a user credential."""
    ctrl, _owner, _requester = _owned()
    ctrl.mass.providers = [
        Mock(domain="test", instance_id="test--shared", available=True),
    ]
    assert (
        await catalogue_uri(
            ctrl.mass, "radio_playlist://playlist/test://track/new", {"test--shared"}
        )
        == "radio_playlist://playlist/test--shared://track/new"
    )
    with pytest.raises(InsufficientPermissions):
        await catalogue_uri(
            ctrl.mass, "radio_playlist://playlist/forbidden://track/new", {"test--shared"}
        )


@pytest.mark.parametrize(
    ("viewer", "expected"),
    [("owner", "named"), ("other", "private"), ("admin", "named"), ("anonymous", "private")],
)
async def test_profile_names_use_existing_visibility_permissions(
    viewer: str, expected: str
) -> None:
    """Only the owner or an existing users.read viewer sees the display name."""
    ctrl, owner, requester = _owned()
    set_current_user(
        {
            "owner": owner,
            "other": requester,
            "admin": _user("Admin", role="admin"),
            "anonymous": None,
        }[viewer]
    )
    result = await ctrl.get_playback_profile("q1")
    assert result == {"status": expected, "display_name": "A" if expected == "named" else None}
    assert "user-" not in str(result)
    assert "@example" not in str(result)


@pytest.mark.parametrize("name", [None, "", " ", "A@example.invalid", "user-A"])
async def test_profile_never_falls_back_to_emails_or_account_identifiers(name: str | None) -> None:
    """Display fallbacks never expose account identifiers."""
    ctrl, owner, _requester = _owned()
    owner.display_name = name
    set_current_user(owner)
    assert await ctrl.get_playback_profile("q1") == {"status": "unknown", "display_name": None}


@pytest.mark.parametrize(
    ("active", "items", "known", "expected"),
    [
        (False, True, True, "external"),
        (True, False, True, "empty"),
        (True, True, True, "shared"),
        (True, True, False, "unknown"),
    ],
)
async def test_non_account_fallbacks_are_truthful(
    active: bool, items: bool, known: bool, expected: str
) -> None:
    """Shared, external, empty and legacy attribution stay distinguishable."""
    ctrl, _owner, _requester = _owned()
    data = ctrl._queue_data["q1"]
    data.userid = None
    data.playback_profile_known = known
    data.queue.active = active
    if not items:
        data.items = []
    assert await ctrl.get_playback_profile("q1") == {"status": expected, "display_name": None}


async def test_forbidden_player_does_not_disclose_the_library_name() -> None:
    """Queue visibility respects the existing player filter."""
    ctrl, _owner, requester = _owned()
    requester.player_filter = ["different-player"]
    set_current_user(requester)
    ctrl.mass.players.get_player.return_value = None
    with pytest.raises(InsufficientPermissions):
        await ctrl.get_playback_profile("q1")


async def test_owner_change_while_reading_does_not_return_a_stale_name() -> None:
    """An async account lookup cannot return a name from the previous queue."""
    ctrl, owner, _requester = _owned()
    set_current_user(owner)

    async def change_owner(_userid: str) -> User:
        ctrl._queue_data["q1"].userid = "different"
        return owner

    ctrl.mass.webserver.auth.get_user.side_effect = change_owner
    assert await ctrl.get_playback_profile("q1") == {"status": "unknown", "display_name": None}


async def test_reads_never_expose_provisional_replacement_attribution() -> None:
    """Old playback remains named during resolution; a half-committed replacement is not named."""
    ctrl, owner, requester = _owned()
    set_current_user(_user("Admin", role="admin"))
    viewer_context = copy_context()
    ctrl.mass.webserver.auth.get_user = AsyncMock(
        side_effect=lambda userid: owner if userid == owner.user_id else requester
    )
    names = []
    resolve = ctrl._media_resolver._resolve_media_items
    enqueue = ctrl._enqueue_with_option

    async def during_resolution(*args: Any, **kwargs: Any) -> Any:
        """Read while the existing queue still owns playback."""
        names.append(
            await asyncio.create_task(
                ctrl.get_playback_profile("q1"), context=viewer_context.copy()
            )
        )
        return await resolve(*args, **kwargs)

    async def during_commit(*args: Any, **kwargs: Any) -> None:
        """Do not present provisional new ownership as current playback."""
        names.append(
            await asyncio.create_task(
                ctrl.get_playback_profile("q1"), context=viewer_context.copy()
            )
        )
        await enqueue(*args, **kwargs)

    ctrl._media_resolver._resolve_media_items = during_resolution
    ctrl._enqueue_with_option = during_commit
    with patch(f"{LOADER}.get_current_user", return_value=requester):
        await ctrl.play_media("q1", _track("new"), QueueOption.REPLACE)
    assert names == [
        {"status": "named", "display_name": "A"},
        {"status": "unknown", "display_name": None},
    ]
    assert await ctrl.get_playback_profile("q1") == {"status": "named", "display_name": "B"}


@pytest.mark.parametrize("option", [QueueOption.ADD, QueueOption.NEXT])
async def test_dynamic_additions_preserve_existing_items_and_owner(option: QueueOption) -> None:
    """The managed pool never discards an established tail because another viewer adds media."""
    ctrl: Any = _dynamic_controller(RecencySnapshot(now=NOW))
    ctrl._chapters = Mock()
    _dynamic_playing_queue(
        ctrl, [_dynamic_track(f"dynamic-{index}", artist=str(index)) for index in range(40)]
    )
    data = ctrl._queue_data["q1"]
    data.items.append(data.items[0].__class__.from_media_item("q1", _dynamic_track("existing")))
    data.queue.items = len(data.items)
    data.userid = "user-A"
    data.playback_profile_known = True
    existing = list(data.items)
    ctrl.mass.webserver.auth.get_user = AsyncMock(return_value=_user("A"))
    with patch(f"{LOADER}.get_current_user", return_value=_user("B")):
        await ctrl._handle_play_media("q1", _dynamic_track("wish"), option)
    assert data.userid == "user-A"
    assert all(item in data.items for item in existing)
    assert data.items[0] is existing[0]
    ctrl.play_index.assert_not_awaited()


async def test_dynamic_pool_resolution_failure_keeps_queue_and_owner() -> None:
    """A dynamic provider failure is confined to staging, never the live queue."""
    ctrl: Any = _dynamic_controller(RecencySnapshot(now=NOW))
    ctrl._chapters = Mock()
    _dynamic_playing_queue(ctrl, [])
    data = ctrl._queue_data["q1"]
    data.userid = "user-A"
    data.queue.extra_attributes[ATTR_PLAY_ACTION_IN_PROGRESS] = False
    before = data.to_cache()
    existing = list(data.items)
    ctrl.mass.webserver.auth.get_user = AsyncMock(return_value=_user("A"))
    ctrl._managed_pool.blend = AsyncMock(side_effect=RuntimeError("provider failed"))
    with patch(f"{LOADER}.get_current_user", return_value=_user("B")), pytest.raises(RuntimeError):
        await ctrl._handle_play_media("q1", _dynamic_track("wish"), QueueOption.ADD)
    assert data.items == existing
    assert data.to_cache() == before


async def test_existing_dynamic_source_does_not_mask_a_failed_addition() -> None:
    """An existing pool is not proof that an unrelated requested item was successfully resolved."""
    ctrl: Any = _dynamic_controller(RecencySnapshot(now=NOW))
    ctrl._chapters = Mock()
    _dynamic_playing_queue(ctrl, [])
    data = ctrl._queue_data["q1"]
    data.queue.extra_attributes[ATTR_PLAY_ACTION_IN_PROGRESS] = False
    before = data.to_cache()
    ctrl.mass.music.get_item_by_uri = AsyncMock(side_effect=MediaNotFoundError("gone"))
    with pytest.raises(MediaNotFoundError):
        await ctrl._handle_play_media("q1", "test://track/missing", QueueOption.ADD)
    assert data.to_cache() == before
