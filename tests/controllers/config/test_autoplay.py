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
    from music_assistant import MusicAssistant


def _source(instance: str, name: str, *, enabled: bool = True) -> ProviderConfig:
    return ProviderConfig(
        values={},
        type=ProviderType.MUSIC,
        domain="test",
        instance_id=instance,
        default_name=name,
        enabled=enabled,
    )


async def test_picker_roundtrip(mass: MusicAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """Show legacy selections, change only the submitted fields and keep the runtime schema."""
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
    for key in (USERS, EXCLUDED, SEASONAL):
        assert fields[key]["multi_value"]
        assert fields[key]["default_value"] == []
        assert fields[key]["depends_on"] == ENABLED
    assert fields[USERS]["value"] == ["alpha", "beta"]
    assert [o["title"] for o in fields[USERS]["options"]] == ["Alice (alpha)", "beta"]
    assert fields[EXCLUDED]["value"] == ["s1", "Mix"]
    assert {o["value"]: o["title"] for o in fields[EXCLUDED]["options"]} == {
        "s1": "Kids",
        "s2": "Winter, holidays",
        "s3": "Mix (s3)",
        "s4": "Mix (s4)",
        "Mix": "Unmatched: Mix",
    }
    assert fields[SEASONAL]["value"] == ["s2", "Old"]
    assert fields[SEASONAL]["options"][-1]["title"] == "Unmatched: Old"
    save = mass.config.save_core_config_for_api
    await save(CONF_PLAYER_QUEUES, {ENABLED: True})
    assert raw(CONF_PLAYER_QUEUES, EXCLUDED) == "kids, S1, Mix"
    client = WebsocketClientHandler(
        mass.webserver, make_mocked_request("GET", "/ws", app=web.Application())
    )
    message = CommandMessage(
        message_id="1",
        command="config/core/save",
        args={
            "domain": CONF_PLAYER_QUEUES,
            "values": {EXCLUDED: ["s1", "s4"], SEASONAL: ["Old", "s2"]},
        },
    )
    await client._run_handler(mass.command_handlers[message.command], message)
    reply = client._to_write.get_nowait()
    assert reply is not None
    saved = json_loads(reply)["result"]["values"]
    assert raw(CONF_PLAYER_QUEUES, USERS) == " ALPHA, beta "
    assert raw(CONF_PLAYER_QUEUES, EXCLUDED) == "s1, s4"
    assert raw(CONF_PLAYER_QUEUES, SEASONAL) == "Old, s2"
    assert saved[EXCLUDED]["value"] == ["s1", "s4"]
    kids.name = "Renamed"
    reopened = await mass.config.get_core_config_for_api(CONF_PLAYER_QUEUES)
    assert reopened.values[EXCLUDED].value == ["s1", "s4"]
    internal = await mass.config.get_core_config(CONF_PLAYER_QUEUES)
    assert internal.values[EXCLUDED].value == "s1, s4"


async def test_picker_resets_and_legacy_saves(mass: MusicAssistant) -> None:
    """Accept old clients and picker clears without splitting a username into two accounts."""
    save = mass.config.save_core_config_for_api
    raw = mass.config.get_raw_core_config_value
    await save(CONF_PLAYER_QUEUES, {SEASONAL: "s2", EXCLUDED: "s1"})
    await save(CONF_PLAYER_QUEUES, {USERS: ["beta"], SEASONAL: [], EXCLUDED: None})
    assert raw(CONF_PLAYER_QUEUES, USERS) == "beta"
    assert not raw(CONF_PLAYER_QUEUES, SEASONAL)
    assert raw(CONF_PLAYER_QUEUES, EXCLUDED) is None
    await save(CONF_PLAYER_QUEUES, {USERS: "alpha, beta"})
    with pytest.raises(InvalidDataError):
        await save(CONF_PLAYER_QUEUES, {USERS: ["invalid,user"]})
    assert raw(CONF_PLAYER_QUEUES, USERS) == "alpha, beta"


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
    assert not config.values[USERS].options
    set_current_user(User("1", "alpha", UserRole.ADMIN))
    entries = await mass.config.get_core_config_entries(CONF_PLAYER_QUEUES)
    for entry in entries:
        if entry.key in (USERS, EXCLUDED, SEASONAL):
            assert entry.multi_value
            assert entry.options[0].disabled
