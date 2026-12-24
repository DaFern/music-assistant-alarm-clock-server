"""Exercise the Autoplay pickers through the core settings API."""

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from music_assistant_models.api import CommandMessage
from music_assistant_models.auth import User, UserRole
from music_assistant_models.config_entries import ProviderConfig
from music_assistant_models.enums import ProviderType
from music_assistant_models.errors import InvalidDataError

from music_assistant.constants import CONF_PLAYER_QUEUES
from music_assistant.controllers.player_queues.autoplay import Autoplay
from music_assistant.controllers.player_queues.autoplay_filters import (
    CONF_AUTOPLAY_EXCLUDED_SOURCES as EXCLUDED,
)
from music_assistant.controllers.player_queues.autoplay_filters import (
    CONF_AUTOPLAY_FILTER_USERS as USERS,
)
from music_assistant.controllers.player_queues.autoplay_filters import (
    CONF_AUTOPLAY_FILTERS_ENABLED as ENABLED,
)
from music_assistant.controllers.player_queues.autoplay_filters import (
    CONF_AUTOPLAY_SEASONAL_SOURCES as SEASONAL,
)
from music_assistant.controllers.webserver.helpers.auth_middleware import set_current_user
from music_assistant.controllers.webserver.websocket_client import WebsocketClientHandler
from music_assistant.helpers.json import json_loads

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigValueType

    from music_assistant import MusicAssistant

SELECTOR = "autoplay_edit_user"
FIRST = "autoplay_profile:1:"
SECOND = "autoplay_profile:2:"


def _source(instance: str, name: str, *, enabled: bool = True) -> ProviderConfig:
    return ProviderConfig(
        values={},
        type=ProviderType.MUSIC,
        domain="test",
        instance_id=instance,
        default_name=name,
        enabled=enabled,
    )


def _picker_choices(
    mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch
) -> tuple[AsyncMock, AsyncMock, ProviderConfig]:
    set_current_user(User("1", "alpha", UserRole.ADMIN, display_name="Alice"))
    users = AsyncMock(
        return_value=[
            User("1", "alpha", UserRole.ADMIN, display_name="Alice"),
            User("2", "beta", UserRole.USER),
            User("3", "disabled", UserRole.USER, enabled=False),
            User("4", "two,users", UserRole.USER),
        ]
    )
    kids = _source("s1", "Original")
    kids.name = "Kids"
    providers = AsyncMock(
        return_value=[
            kids,
            _source("s2", "Winter, holidays"),
            _source("s3", "Mix"),
            _source("s4", "Mix"),
            _source("s5", "Offline", enabled=False),
        ]
    )
    monkeypatch.setattr(mass.webserver.auth, "list_users", users)
    monkeypatch.setattr(mass.config, "get_provider_configs", providers)
    return users, providers, kids


async def test_picker_roundtrip(mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """Show legacy selections, change only the submitted fields and keep the runtime schema."""
    users, providers, kids = _picker_choices(mass, monkeypatch)
    raw = mass.config.get_raw_core_config_value
    for key, text in ((USERS, " ALPHA, beta "), (EXCLUDED, "kids, S1, Mix"), (SEASONAL, "s2, Old")):
        mass.config.set_raw_core_config_value(CONF_PLAYER_QUEUES, key, text)
    internal = await mass.config.get_core_config(CONF_PLAYER_QUEUES)
    assert not internal.values[USERS].multi_value
    users.assert_not_awaited()
    providers.assert_not_awaited()
    form = await mass.config.get_core_config_for_api(CONF_PLAYER_QUEUES)
    providers.assert_awaited_once_with(provider_type=ProviderType.MUSIC)
    fields = form.to_dict()["values"]
    assert USERS not in fields
    assert not fields[SELECTOR].get("multi_value")
    assert not fields[SELECTOR].get("depends_on")
    assert fields[SELECTOR]["value"] == "1"
    assert [o["title"] for o in fields[SELECTOR]["options"]] == [
        "Alice (alpha)",
        "beta",
        "two,users",
    ]
    assert fields["autoplay_profile:4:" + EXCLUDED]["value"] == []
    assert not mass.config.get("autoplay_profiles")
    for key in (FIRST + EXCLUDED, FIRST + SEASONAL):
        assert fields[key]["multi_value"]
        assert fields[key]["default_value"] == []
        assert fields[key]["depends_on"] == FIRST + ENABLED
    assert fields[FIRST + EXCLUDED]["value"] == ["s1", "Mix"]
    assert fields[SECOND + EXCLUDED]["value"] == ["s1", "Mix"]
    assert {o["value"]: o["title"] for o in fields[FIRST + EXCLUDED]["options"]} == {
        "s1": "Kids",
        "s2": "Winter, holidays",
        "s3": "Mix (s3)",
        "s4": "Mix (s4)",
        "Mix": "Unmatched: Mix",
    }
    assert fields[FIRST + SEASONAL]["value"] == ["s2", "Old"]
    assert fields[FIRST + SEASONAL]["options"][-1]["title"] == "Unmatched: Old"
    save = mass.config.save_core_config_for_api
    await save(CONF_PLAYER_QUEUES, {FIRST + ENABLED: True})
    assert raw(CONF_PLAYER_QUEUES, EXCLUDED) == "kids, S1, Mix"
    profile = mass.config.get("autoplay_profiles/1")
    assert profile[EXCLUDED] == "kids, S1, Mix"
    assert profile[SEASONAL] == "s2, Old"
    assert mass.config.get("autoplay_profiles/2") is None
    client = WebsocketClientHandler(
        mass.webserver, make_mocked_request("GET", "/ws", app=web.Application())
    )
    message = CommandMessage(
        message_id="1",
        command="config/core/save",
        args={
            "domain": CONF_PLAYER_QUEUES,
            "values": {FIRST + EXCLUDED: ["s1", "s4"], FIRST + SEASONAL: ["Old", "s2"]},
        },
    )
    await client._run_handler(mass.command_handlers[message.command], message)
    reply = client._to_write.get_nowait()
    assert reply is not None
    saved = json_loads(reply)["result"]["values"]
    assert raw(CONF_PLAYER_QUEUES, USERS) == " ALPHA, beta "
    assert raw(CONF_PLAYER_QUEUES, EXCLUDED) == "kids, S1, Mix"
    assert mass.config.get("autoplay_profiles/1")[SEASONAL] == "Old, s2"
    assert saved[FIRST + EXCLUDED]["value"] == ["s1", "s4"]
    assert saved[SECOND + EXCLUDED]["value"] == ["s1", "Mix"]
    kids.name = "Renamed"
    reopened = await mass.config.get_core_config_for_api(CONF_PLAYER_QUEUES)
    assert reopened.values[FIRST + EXCLUDED].value == ["s1", "s4"]
    await save(CONF_PLAYER_QUEUES, {FIRST + EXCLUDED: [], FIRST + SEASONAL: None})
    assert mass.config.get("autoplay_profiles/1")[EXCLUDED] == ""
    assert mass.config.get("autoplay_profiles/1")[SEASONAL] == ""


async def test_independent_profiles(mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """Copy on edit, including explicit off, with no coupling to the editing account."""
    first = User("1", "alpha", UserRole.USER)
    second = User("2", "beta", UserRole.ADMIN)
    third = User("3", "other", UserRole.USER)
    set_current_user(second)
    monkeypatch.setattr(
        mass.webserver.auth, "list_users", AsyncMock(return_value=[first, second, third])
    )
    monkeypatch.setattr(
        mass.config, "get_provider_configs", AsyncMock(return_value=[_source("p2", "Kids")])
    )
    for key, value in (
        (USERS, "alpha, BETA"),
        (ENABLED, True),
        (EXCLUDED, "p1"),
        ("autoplay_season_interval", 4),
    ):
        mass.config.set_raw_core_config_value(CONF_PLAYER_QUEUES, key, value)
    save = mass.config.save_core_config_for_api
    policy = Autoplay(mass.player_queues).source_filters
    result = await save(CONF_PLAYER_QUEUES, {"autoplay_mode": "auto"})
    assert result.values[SELECTOR].value == "2"
    assert mass.config.get("autoplay_profiles") is None
    assert policy(first).excluded == policy(second).excluded == {"p1"}
    assert not policy(third).excluded
    await save(CONF_PLAYER_QUEUES, {FIRST + ENABLED: False})
    assert not policy(first).excluded
    assert policy(second).excluded == {"p1"}
    assert mass.config.get("autoplay_profiles/2") is None
    await save(
        CONF_PLAYER_QUEUES, {SECOND + EXCLUDED: ["p2"], SECOND + "autoplay_season_interval": 6}
    )
    second.username = "renamed"
    await save(CONF_PLAYER_QUEUES, {FIRST + ENABLED: True})
    assert policy(first).excluded == {"p1"}
    assert policy(first).interval == 4
    assert policy(second).excluded == {"p2"}
    assert policy(second).interval == 6
    assert not policy(third).excluded
    before = mass.config.get("autoplay_profiles/1").copy()
    invalid_edits: list[dict[str, ConfigValueType]] = [
        {FIRST + ENABLED: False, SECOND + ENABLED: False},
        {FIRST + EXCLUDED: ["hidden"]},
        {FIRST + "autoplay_season_interval": 26},
        {"autoplay_profile:missing:" + ENABLED: True},
        {USERS: ["alpha"]},
    ]
    for invalid in invalid_edits:
        with pytest.raises(InvalidDataError):
            await save(CONF_PLAYER_QUEUES, invalid)
    assert mass.config.get("autoplay_profiles/1") == before


async def test_dynamic_profile(mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the fixed interval and validate partial edits against this account only."""
    _picker_choices(mass, monkeypatch)
    save = mass.config.save_core_config_for_api
    dynamic = "autoplay_season_dynamic"
    start = "autoplay_season_interval_start"
    end = "autoplay_season_interval_end"
    fixed = "autoplay_season_interval"
    mass.config.set("autoplay_profiles/1", {ENABLED: True, fixed: 5})
    config = await mass.config.get_core_config_for_api(CONF_PLAYER_QUEUES)
    assert config.values[FIRST + dynamic].value is False
    assert config.values[FIRST + start].value == 12
    assert config.values[FIRST + end].value == 3
    result = await save(
        CONF_PLAYER_QUEUES, {FIRST + dynamic: True, FIRST + start: 20, FIRST + end: 7}
    )
    assert result.values[FIRST + dynamic].value is True
    assert result.values[SECOND + dynamic].value is False
    assert result.values[SECOND + start].value == 12
    for invalid in ({start: 7}, {end: 21}, {start: 26}, {end: 1}, {dynamic: 1}):
        with pytest.raises(InvalidDataError):
            await save(CONF_PLAYER_QUEUES, {FIRST + key: value for key, value in invalid.items()})
    result = await save(CONF_PLAYER_QUEUES, {FIRST + dynamic: False})
    assert result.values[FIRST + fixed].value == 5
    assert result.values[FIRST + start].value == 20
    assert result.values[FIRST + end].value == 7


async def test_picker_visibility(mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """Don't enumerate accounts or providers on behalf of read-only callers."""
    users = AsyncMock(return_value=[])
    providers = AsyncMock(return_value=[])
    monkeypatch.setattr(mass.webserver.auth, "list_users", users)
    monkeypatch.setattr(mass.config, "get_provider_configs", providers)
    set_current_user(User("2", "beta", UserRole.USER))
    config = await mass.config.get_core_config_for_api(CONF_PLAYER_QUEUES)
    users.assert_not_awaited()
    providers.assert_not_awaited()
    assert USERS not in config.values
    assert SELECTOR not in config.values
    with pytest.raises(InvalidDataError):
        await mass.config.save_core_config_for_api(CONF_PLAYER_QUEUES, {FIRST + ENABLED: True})
    set_current_user(User("1", "alpha", UserRole.ADMIN))
    users.return_value = [User("1", "alpha", UserRole.ADMIN)]
    entries = await mass.config.get_core_config_entries(CONF_PLAYER_QUEUES)
    by_key = {entry.key: entry for entry in entries}
    assert by_key[SELECTOR].value == "1"
    assert by_key[FIRST + EXCLUDED].options[0].disabled
