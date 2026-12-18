"""Plex Home identity selection, credential isolation, and reauthorization regressions."""

from __future__ import annotations

import logging
import traceback
from copy import deepcopy
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import requests
from cryptography.fernet import Fernet
from music_assistant_models.enums import ConfigEntryType
from music_assistant_models.errors import LoginFailed
from plexapi.exceptions import BadRequest, Unauthorized
from plexapi.myplex import MyPlexAccount, MyPlexUser

from music_assistant.controllers.config.flows import SetupFlowMixin
from music_assistant.models.setup_flow import AbortFlow, SetupFlowError
from music_assistant.providers.plex import PlexProvider
from music_assistant.providers.plex.constants import (
    AUTH_TOKEN_UNAUTH,
    CONF_AUTH_TOKEN,
    CONF_LIBRARY_ID,
    CONF_LOCAL_SERVER_IP,
    CONF_LOCAL_SERVER_PORT,
    CONF_LOCAL_SERVER_SSL,
    CONF_LOCAL_SERVER_VERIFY_CERT,
    CONF_PROFILE_ID,
    CONF_PROFILE_NAME,
    CONF_PROFILE_PIN,
)
from music_assistant.providers.plex.helpers import (
    CONF_LIBRARY_TYPE,
    SUPPORTED_FEATURES,
    PlexSectionInfo,
    PlexServerAccessError,
    get_section_info,
)
from music_assistant.providers.plex.profiles import (
    PlexHomeProfile,
    PlexProfileAuthError,
    PlexProfilePinError,
    authorize_home_profile,
    get_home_profiles,
    verify_profile_identity,
)
from music_assistant.providers.plex.setup_flow import (
    _claimed_libraries,
    _collect_library,
    _select_profile,
    run_setup,
)

OWNER_TOKEN = "test-owner-account-token"
CHILD_TOKEN = "test-child-account-token"
SECOND_TOKEN = "test-second-account-token"
SERVER_TOKEN = "test-scoped-server-token"
PIN = "1234"
SECTION = PlexSectionInfo("Server / Music", "Music", "Server", "artist", False)


def _account(profile_id: int = 1, token: str = OWNER_TOKEN) -> MagicMock:
    account = MagicMock(spec=MyPlexAccount)
    account.id = profile_id
    account.authToken = token
    account.title = f"Profile {profile_id}"
    account.username = f"user-{profile_id}"
    account.home = True
    account.users.return_value = []
    return account


def _user(profile_id: int = 2, *, protected: bool = False, home: bool = True) -> MagicMock:
    user = MagicMock(spec=MyPlexUser)
    user.id = profile_id
    user.title = f"Profile {profile_id}"
    user.protected = protected
    user.home = home
    return user


class FlowSession:
    """Offline form driver that never invokes a real Plex account or server."""

    def __init__(
        self,
        selected: str = "2",
        pins: list[str] | None = None,
        setup_data: dict[str, Any] | None = None,
    ) -> None:
        """Initialize fixed profile choices and transient PIN responses."""
        self.mass = MagicMock()
        self.mass.config.get = lambda _key, default=None: default
        self.context = SimpleNamespace(setup_data=setup_data or {}, instance_id=None)
        self.selected = selected
        self.pins = iter(pins or [])
        self.forms: list[tuple[str, list[Any], dict[str, str] | None]] = []
        self.finished: dict[str, Any] | None = None

    async def form(
        self,
        entries: list[Any],
        step_id: str,
        errors: dict[str, str] | None = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        """Record the displayed form and return its next offline response."""
        self.forms.append((step_id, entries, errors))
        assert len(self.forms) < 15, "Unexpected retry loop"
        if step_id == "profile":
            return {CONF_PROFILE_ID: self.selected}
        if step_id == "profile_pin":
            return {CONF_PROFILE_PIN: next(self.pins)}
        if step_id == "server":
            if errors:
                raise AbortFlow("cancelled")
            return {
                CONF_LOCAL_SERVER_IP: "192.0.2.10",
                CONF_LOCAL_SERVER_PORT: 32400,
                CONF_LOCAL_SERVER_SSL: False,
                CONF_LOCAL_SERVER_VERIFY_CERT: True,
            }
        assert step_id == "library"
        return {CONF_LIBRARY_ID: SECTION.display_name, CONF_LIBRARY_TYPE: "music"}

    async def progress_until(self, awaitable: Any, **_kwargs: Any) -> Any:
        """Run a mocked blocking operation without publishing a live flow."""
        return await awaitable

    async def finish(self, values: dict[str, Any]) -> None:
        """Retain the provider setup data for assertions."""
        self.finished = values


def test_home_picker_excludes_non_home_friends_and_repeated_owner() -> None:
    """Only the owner and switchable Home identities appear once in the picker."""
    owner = _account()
    owner.users.return_value = [_user(1), _user(2), _user(3, protected=True), _user(4, home=False)]
    with patch("music_assistant.providers.plex.profiles.MyPlexAccount", return_value=owner):
        account, profiles = get_home_profiles(OWNER_TOKEN)
    assert account is owner
    assert [profile.profile_id for profile in profiles] == ["1", "2", "3"]
    assert profiles[2].protected
    assert OWNER_TOKEN not in repr(profiles)


def test_non_home_owner_does_not_query_users() -> None:
    """A non-Home account preserves the old setup path without a Home request."""
    owner = _account()
    owner.home = False
    with patch("music_assistant.providers.plex.profiles.MyPlexAccount", return_value=owner):
        _, profiles = get_home_profiles(OWNER_TOKEN)
    assert [profile.profile_id for profile in profiles] == ["1"]
    owner.users.assert_not_called()


@pytest.mark.parametrize("pin", [None, "", "123", "12345", "abcd", "\uff11\uff12\uff13\uff14"])
def test_missing_or_malformed_pin_does_not_attempt_switch(pin: str | None) -> None:
    """Missing or malformed PINs are rejected before a profile-switch request."""
    owner = _account()
    with pytest.raises(PlexProfilePinError):
        authorize_home_profile(owner, PlexHomeProfile("2", "Child", True, _user()), pin)
    owner.switchHomeUser.assert_not_called()


def test_valid_pin_switches_and_verifies_selected_identity() -> None:
    """A valid PIN authorizes only the explicitly selected Home identity."""
    owner, child = _account(), _account(2, CHILD_TOKEN)
    owner.switchHomeUser.return_value = child
    user = _user(protected=True)
    assert authorize_home_profile(owner, PlexHomeProfile("2", "Child", True, user), PIN) is child
    owner.switchHomeUser.assert_called_once_with(user, pin=PIN)


@pytest.mark.parametrize(
    ("returned_id", "returned_token"),
    [(1, OWNER_TOKEN), (3, SECOND_TOKEN), (2, OWNER_TOKEN), (2, "")],
)
def test_switch_must_not_return_owner_wrong_identity_or_unscoped_token(
    returned_id: int, returned_token: str
) -> None:
    """Wrong identities, missing credentials and owner-token reuse fail closed."""
    owner = _account()
    owner.switchHomeUser.return_value = _account(returned_id, returned_token)
    with pytest.raises(PlexProfileAuthError):
        authorize_home_profile(owner, PlexHomeProfile("2", "Child", user=_user()))


@pytest.mark.parametrize("error", [Unauthorized, BadRequest, requests.RequestException])
def test_switch_errors_never_expose_credentials_or_pin(
    error: type[Exception], caplog: pytest.LogCaptureFixture
) -> None:
    """Neither exception text nor traceback context discloses a token or PIN."""
    owner = _account()
    owner.switchHomeUser.side_effect = error(f"url?pin={PIN}&token={OWNER_TOKEN}")
    with pytest.raises(PlexProfileAuthError) as raised:
        authorize_home_profile(owner, PlexHomeProfile("2", "Child", True, _user()), PIN)
    rendered = "".join(traceback.format_exception(raised.value)) + caplog.text
    assert PIN not in rendered
    assert OWNER_TOKEN not in rendered
    assert raised.value.__suppress_context__


async def test_profile_pin_retry_persists_only_scoped_credentials() -> None:
    """PIN retries remain transient and never persist the authorizing owner's token."""
    owner, child = _account(), _account(2, CHILD_TOKEN)
    owner.users.return_value = [_user(protected=True)]
    owner.switchHomeUser.side_effect = [Unauthorized(f"PIN={PIN}"), child]
    session = FlowSession(pins=["", "0000", PIN])
    with patch("music_assistant.providers.plex.profiles.MyPlexAccount", return_value=owner):
        result = await _select_profile(session, OWNER_TOKEN, {})  # type: ignore[arg-type]
    assert result == {
        CONF_AUTH_TOKEN: CHILD_TOKEN,
        CONF_PROFILE_ID: "2",
        CONF_PROFILE_NAME: "Profile 2",
    }
    pin_forms = [
        (entries, errors) for step, entries, errors in session.forms if step == "profile_pin"
    ]
    assert len(pin_forms) == 3
    assert pin_forms[1][1] == pin_forms[2][1] == {CONF_PROFILE_PIN: "invalid_profile_pin"}
    for entries, _errors in pin_forms:
        assert entries[0].type == ConfigEntryType.SECURE_STRING
        assert entries[0].value is None
        assert entries[0].default_value is None
    assert CONF_PROFILE_PIN not in result
    assert OWNER_TOKEN not in result.values()


async def test_unprotected_profile_does_not_request_pin() -> None:
    """An unprotected Home profile can be selected without a PIN form."""
    owner, child = _account(), _account(2, CHILD_TOKEN)
    owner.users.return_value = [_user()]
    owner.switchHomeUser.return_value = child
    session = FlowSession()
    with patch("music_assistant.providers.plex.profiles.MyPlexAccount", return_value=owner):
        result = await _select_profile(session, OWNER_TOKEN, {})  # type: ignore[arg-type]
    assert result[CONF_AUTH_TOKEN] == CHILD_TOKEN
    assert [step for step, _, _ in session.forms] == ["profile"]


async def test_existing_owner_flow_without_managed_profiles_has_no_extra_form() -> None:
    """Owner-only installations have no additional profile-selection step."""
    owner = _account()
    session = FlowSession()
    with patch("music_assistant.providers.plex.profiles.MyPlexAccount", return_value=owner):
        result = await _select_profile(session, OWNER_TOKEN, {})  # type: ignore[arg-type]
    assert result[CONF_AUTH_TOKEN] == OWNER_TOKEN
    assert result[CONF_PROFILE_ID] == "1"
    assert not session.forms
    owner.switchHomeUser.assert_not_called()


async def test_owner_can_be_explicitly_selected_with_managed_profiles_available() -> None:
    """The signed-in owner remains an explicit choice alongside Home profiles."""
    owner = _account()
    owner.users.return_value = [_user()]
    session = FlowSession(selected="1")
    with patch("music_assistant.providers.plex.profiles.MyPlexAccount", return_value=owner):
        result = await _select_profile(session, OWNER_TOKEN, {})  # type: ignore[arg-type]
    assert result[CONF_AUTH_TOKEN] == OWNER_TOKEN
    assert session.forms[0][1][0].value == "1"
    owner.switchHomeUser.assert_not_called()


async def test_reconfigure_prefills_original_profile_not_owner() -> None:
    """Reauthorization selects the persisted identity rather than defaulting to owner."""
    owner, child = _account(), _account(2, CHILD_TOKEN)
    owner.users.return_value = [_user()]
    owner.switchHomeUser.return_value = child
    session = FlowSession(setup_data={CONF_PROFILE_ID: "2"})
    with patch("music_assistant.providers.plex.profiles.MyPlexAccount", return_value=owner):
        result = await _select_profile(session, OWNER_TOKEN, session.context.setup_data)  # type: ignore[arg-type]
    assert session.forms[0][1][0].value == "2"
    assert result[CONF_PROFILE_ID] == "2"


async def test_removed_profile_never_defaults_to_owner_during_reconfigure() -> None:
    """A removed Home identity aborts reconfiguration without changing its binding."""
    owner = _account()
    session = FlowSession(setup_data={CONF_PROFILE_ID: "2"})
    with (
        patch("music_assistant.providers.plex.profiles.MyPlexAccount", return_value=owner),
        pytest.raises(AbortFlow, match="profile_unavailable"),
    ):
        await _select_profile(session, OWNER_TOKEN, session.context.setup_data)  # type: ignore[arg-type]
    owner.switchHomeUser.assert_not_called()
    assert not session.forms
    assert session.finished is None


@pytest.mark.parametrize("previous_id", ["1", "2"])
async def test_bound_identity_cannot_be_reconfigured_as_unauthenticated_local(
    previous_id: str,
) -> None:
    """A bound profile cannot silently become an unauthenticated owner connection."""
    session = FlowSession()
    with pytest.raises(AbortFlow, match="profile_reauthorization_required"):
        await _select_profile(session, AUTH_TOKEN_UNAUTH, {CONF_PROFILE_ID: previous_id})  # type: ignore[arg-type]


async def test_legacy_local_setup_is_unchanged() -> None:
    """The preexisting local-only setup remains supported without profile metadata."""
    session = FlowSession()
    assert await _select_profile(session, AUTH_TOKEN_UNAUTH, {}) == {  # type: ignore[arg-type]
        CONF_AUTH_TOKEN: AUTH_TOKEN_UNAUTH
    }
    assert not session.forms


async def test_libraries_are_discovered_only_after_switching_profile() -> None:
    """Library discovery uses the child token, never the authorizing owner token."""
    owner, child = _account(), _account(2, CHILD_TOKEN)
    owner.users.return_value = [_user()]
    owner.switchHomeUser.return_value = child
    session = FlowSession()
    with (
        patch(
            "music_assistant.providers.plex.setup_flow.discover_local_servers",
            AsyncMock(return_value=(None, None)),
        ),
        patch(
            "music_assistant.providers.plex.setup_flow._authenticate",
            AsyncMock(return_value=OWNER_TOKEN),
        ),
        patch("music_assistant.providers.plex.profiles.MyPlexAccount", return_value=owner),
        patch(
            "music_assistant.providers.plex.setup_flow.get_section_info",
            AsyncMock(return_value=[SECTION]),
        ) as sections,
    ):
        await run_setup(session)  # type: ignore[arg-type]
    assert sections.call_args.args[1] == CHILD_TOKEN
    assert [step for step, _, _ in session.forms] == ["server", "profile", "library"]
    assert session.finished is not None
    assert session.finished[CONF_PROFILE_ID] == "2"
    assert session.finished[CONF_AUTH_TOKEN] == CHILD_TOKEN
    assert CONF_PROFILE_PIN not in session.finished


async def test_profile_without_server_access_is_not_retried_as_owner() -> None:
    """Denied server access prompts correction and never falls back to owner access."""
    owner, child = _account(), _account(2, CHILD_TOKEN)
    owner.users.return_value = [_user()]
    owner.switchHomeUser.return_value = child
    session = FlowSession()
    with (
        patch(
            "music_assistant.providers.plex.setup_flow.discover_local_servers",
            AsyncMock(return_value=(None, None)),
        ),
        patch(
            "music_assistant.providers.plex.setup_flow._authenticate",
            AsyncMock(return_value=OWNER_TOKEN),
        ),
        patch("music_assistant.providers.plex.profiles.MyPlexAccount", return_value=owner),
        patch(
            "music_assistant.providers.plex.setup_flow.get_section_info",
            AsyncMock(side_effect=PlexServerAccessError("No access")),
        ) as sections,
        pytest.raises(AbortFlow, match="cancelled"),
    ):
        await run_setup(session)  # type: ignore[arg-type]
    assert sections.call_args.args[1] == CHILD_TOKEN
    assert session.forms[-1][2] == {"base": "server_access_denied"}
    assert session.finished is None


def _provider(profile_id: str | None, token: str = CHILD_TOKEN) -> PlexProvider:
    cipher = Fernet(Fernet.generate_key())
    values = {
        CONF_AUTH_TOKEN: token,
        CONF_LIBRARY_ID: "Server / Music",
        CONF_LOCAL_SERVER_IP: "192.0.2.10",
        CONF_LOCAL_SERVER_PORT: 32400,
        CONF_LOCAL_SERVER_SSL: False,
        CONF_LOCAL_SERVER_VERIFY_CERT: True,
    }
    if profile_id is not None:
        values[CONF_PROFILE_ID] = profile_id
    encrypted = {
        key: cipher.encrypt(value.encode()).decode() if isinstance(value, str) else value
        for key, value in values.items()
    }
    mass, manifest, config = MagicMock(), MagicMock(), MagicMock()
    mass.config.get = lambda key, default=None: (
        encrypted if key.endswith("/setup_data") else default
    )
    mass.config.decrypt_string = lambda value: cipher.decrypt(value.encode()).decode()
    mass.config.get_raw_provider_config_value.return_value = None
    config.instance_id = f"plex_profile_{profile_id}"
    config.get_value = lambda key, default=None: {"log_level": "INFO"}.get(key, default)
    manifest.type = "music"
    manifest.domain = "plex"
    provider = PlexProvider(mass, manifest, config, SUPPORTED_FEATURES)
    provider._cleanup_stale_library_mappings = AsyncMock()  # type: ignore[method-assign]
    return provider


async def test_encrypted_binding_survives_provider_reconstruction() -> None:
    """New provider objects restore their encrypted identity and scoped credentials."""
    child = _account(2, CHILD_TOKEN)
    for _restart in range(2):
        provider = _provider("2")
        assert provider.get_setup_value(CONF_PROFILE_ID) == "2"
        with patch(
            "music_assistant.providers.plex.MyPlexAccount", return_value=child
        ) as constructor:
            assert (
                await provider.get_myplex_account_and_refresh_token(
                    str(provider.get_setup_value(CONF_AUTH_TOKEN))
                )
                is child
            )
        constructor.assert_called_once_with(token=CHILD_TOKEN)
        assert provider.get_setup_value(CONF_AUTH_TOKEN) == CHILD_TOKEN


@pytest.mark.parametrize("token", [AUTH_TOKEN_UNAUTH, OWNER_TOKEN, "", "None"])
async def test_bound_provider_rejects_unscoped_or_missing_token(token: str) -> None:
    """A bound identity cannot load with an owner, missing or local sentinel token."""
    provider = _provider("2", token)
    with (
        patch(
            "music_assistant.providers.plex.MyPlexAccount", return_value=_account()
        ) as constructor,
        pytest.raises(LoginFailed, match="Reauthorize the selected Plex Home profile"),
    ):
        await provider.get_myplex_account_and_refresh_token(token)
    if token in (AUTH_TOKEN_UNAUTH, "", "None"):
        constructor.assert_not_called()


async def test_revoked_profile_token_has_sanitized_reauthorization_error() -> None:
    """Revoked credentials produce a safe error that requires profile reauthorization."""
    provider = _provider("2")
    with (
        patch(
            "music_assistant.providers.plex.MyPlexAccount",
            side_effect=Unauthorized(f"token={CHILD_TOKEN}"),
        ),
        pytest.raises(LoginFailed) as raised,
    ):
        await provider.get_myplex_account_and_refresh_token(CHILD_TOKEN)
    assert CHILD_TOKEN not in "".join(traceback.format_exception(raised.value))
    assert provider._myplex_account is None


async def test_two_profiles_keep_separate_server_tokens_and_provider_instances() -> None:
    """Two profiles can bind the same server/library without sharing credentials."""
    instances = [_provider("2", CHILD_TOKEN), _provider("3", SECOND_TOKEN)]
    accounts = {CHILD_TOKEN: _account(2, CHILD_TOKEN), SECOND_TOKEN: _account(3, SECOND_TOKEN)}
    with (
        patch(
            "music_assistant.providers.plex.MyPlexAccount",
            side_effect=lambda token: accounts[token],
        ),
        patch(
            "music_assistant.providers.plex.resolve_server_auth_token",
            side_effect=lambda token, *_args, **_kwargs: f"{token}-scoped",
        ) as resolve,
        patch("music_assistant.providers.plex.PlexServer") as server,
    ):
        for provider in instances:
            await provider.handle_async_init()
    assert [call.args[1] for call in server.call_args_list] == [
        f"{CHILD_TOKEN}-scoped",
        f"{SECOND_TOKEN}-scoped",
    ]
    assert [call.kwargs["myplex_account"].id for call in resolve.call_args_list] == [2, 3]
    assert instances[0].instance_id != instances[1].instance_id
    assert all(
        provider.get_setup_value(CONF_LIBRARY_ID) == "Server / Music" for provider in instances
    )


def test_library_suggestions_do_not_claim_another_profiles_library() -> None:
    """Another profile's claimed library does not suppress this profile's suggestions."""
    mass = MagicMock()
    mass.config.get.return_value = {
        "plex-child": {"domain": "plex", "setup_data": {CONF_LIBRARY_ID: "encrypted-library"}},
    }
    mass.config.get_provider_setup_value.return_value = "2"
    assert _claimed_libraries(mass, None, "3") == (set(), False)
    mass.config.get_provider_setup_value.assert_called_once_with("plex-child", CONF_PROFILE_ID)


def test_identity_verification_rejects_invalid_identity() -> None:
    """A token carrying a different account identity is never accepted."""
    with pytest.raises(PlexProfileAuthError):
        verify_profile_identity(_account(1), "2")


def test_http_debug_logging_redacts_pin_and_token(caplog: pytest.LogCaptureFixture) -> None:
    """PlexAPI's PIN query parameter never appears in even HTTP debug output."""
    owner, child = _account(), _account(2, CHILD_TOKEN)

    def switch(*_args: Any, **_kwargs: Any) -> MagicMock:
        logging.getLogger("urllib3.connectionpool").debug(
            "POST %s HTTP/1.1",
            f"/api/home/users/2/switch?pin={PIN}&X-Plex-Token={OWNER_TOKEN}",
        )
        return child

    owner.switchHomeUser.side_effect = switch
    authorize_home_profile(owner, PlexHomeProfile("2", "Child", True, _user()), PIN)
    assert "<redacted>" in caplog.text
    assert PIN not in caplog.text
    assert OWNER_TOKEN not in caplog.text


async def test_profile_discovery_failure_is_sanitized_and_never_opens_library_form() -> None:
    """Revoked sign-in fails closed before library discovery or owner fallback."""
    session = FlowSession()
    with (
        patch(
            "music_assistant.providers.plex.profiles.MyPlexAccount",
            side_effect=Unauthorized(f"token={OWNER_TOKEN}"),
        ),
        pytest.raises(AbortFlow, match="profile_reauthorization_required") as raised,
    ):
        await _select_profile(session, OWNER_TOKEN, {})  # type: ignore[arg-type]
    assert OWNER_TOKEN not in "".join(traceback.format_exception(raised.value))
    assert not session.forms


async def test_library_suggestions_decrypt_only_the_matching_identity() -> None:
    """Encrypted setup metadata is scoped and decrypted for library suggestions."""
    mass = MagicMock()
    mass.config.get.return_value = {
        "plex-child": {"domain": "plex", "setup_data": {CONF_LIBRARY_ID: "encrypted-library"}}
    }
    stored = {
        CONF_PROFILE_ID: "2",
        CONF_LIBRARY_ID: "Server / Music",
        CONF_LIBRARY_TYPE: "music",
    }
    mass.config.get_provider_setup_value.side_effect = lambda _instance, key: stored[key]
    assert _claimed_libraries(mass, None, "2") == ({"Server / Music"}, False)


async def test_restricted_profiles_only_discover_libraries_for_their_server_token() -> None:
    """Real library-discovery code uses each profile's scoped server resource."""
    allowed = {CHILD_TOKEN: ["Music"], SECOND_TOKEN: ["Music", "Books"]}
    cache_keys = []
    for profile_id, token in [("2", CHILD_TOKEN), ("3", SECOND_TOKEN)]:
        account = _account(int(profile_id), token)
        scoped_token = f"{token}-scoped"
        account.resources.return_value = [
            SimpleNamespace(
                clientIdentifier="server-1",
                provides="server",
                owned=False,
                accessToken=scoped_token,
            )
        ]
        request_session = MagicMock(spec=requests.Session)
        request_session.get.return_value.json.return_value = {
            "MediaContainer": {"machineIdentifier": "server-1"}
        }
        mass = MagicMock()
        mass.cache.get = AsyncMock(return_value=None)
        mass.cache.set = AsyncMock()
        server = MagicMock()
        server.friendlyName = "Server"
        server.library.sections.return_value = [
            SimpleNamespace(type="artist", title=name, settings=list) for name in allowed[token]
        ]
        with (
            patch(
                "music_assistant.providers.plex.helpers.requests.Session",
                return_value=request_session,
            ),
            patch("music_assistant.providers.plex.helpers.MyPlexAccount", return_value=account),
            patch(
                "music_assistant.providers.plex.helpers.PlexServer", return_value=server
            ) as client,
        ):
            sections = await get_section_info(
                mass, token, False, "192.0.2.10", "32400", True, f"plex-{profile_id}"
            )
        assert [section.section_title for section in sections] == allowed[token]
        assert client.call_args.args[1] == scoped_token
        cache_keys.append(mass.cache.set.call_args.kwargs)
    assert cache_keys[0]["provider"] != cache_keys[1]["provider"]
    assert cache_keys[0]["checksum"] != cache_keys[1]["checksum"]


async def test_personal_playlist_requests_stay_on_the_selected_server_session() -> None:
    """Both profiles can use the same library without sharing playlist requests."""
    for profile_id, token in [("2", CHILD_TOKEN), ("3", SECOND_TOKEN)]:
        provider = _provider(profile_id, token)
        account = _account(int(profile_id), token)
        server = MagicMock()
        server.library.section.return_value.playlists.return_value = [
            SimpleNamespace(title=f"Personal playlist {profile_id}")
        ]
        provider._parse_playlist = AsyncMock(  # type: ignore[method-assign]
            side_effect=lambda playlist: playlist.title
        )
        with (
            patch("music_assistant.providers.plex.MyPlexAccount", return_value=account),
            patch(
                "music_assistant.providers.plex.resolve_server_auth_token",
                return_value=f"{token}-scoped",
            ),
            patch("music_assistant.providers.plex.PlexServer", return_value=server),
        ):
            await provider.handle_async_init()
            playlists = [playlist async for playlist in provider.get_library_playlists()]
        assert playlists == [f"Personal playlist {profile_id}"]
        server.library.section.assert_called_once_with("Music")


async def test_expired_credentials_at_library_discovery_request_reauthorization() -> None:
    """Expiry between profile switching and library discovery cannot leak a token."""
    owner, child = _account(), _account(2, CHILD_TOKEN)
    owner.users.return_value = [_user()]
    owner.switchHomeUser.return_value = child
    session = FlowSession()
    with (
        patch(
            "music_assistant.providers.plex.setup_flow.discover_local_servers",
            AsyncMock(return_value=(None, None)),
        ),
        patch(
            "music_assistant.providers.plex.setup_flow._authenticate",
            AsyncMock(return_value=OWNER_TOKEN),
        ),
        patch("music_assistant.providers.plex.profiles.MyPlexAccount", return_value=owner),
        patch(
            "music_assistant.providers.plex.setup_flow.get_section_info",
            AsyncMock(side_effect=Unauthorized(f"token={CHILD_TOKEN}")),
        ),
        pytest.raises(AbortFlow, match="profile_reauthorization_required") as raised,
    ):
        await run_setup(session)  # type: ignore[arg-type]
    assert CHILD_TOKEN not in "".join(traceback.format_exception(raised.value))
    assert session.finished is None


@pytest.mark.parametrize(
    "error", [requests.exceptions.ConnectionError, requests.exceptions.SSLError]
)
async def test_profile_connection_error_keeps_upstream_feedback_without_owner_fallback(
    error: type[requests.exceptions.ConnectionError],
) -> None:
    """A connection failure keeps the selected profile and reports cannot_connect safely."""
    owner, child = _account(), _account(2, CHILD_TOKEN)
    owner.users.return_value = [_user()]
    owner.switchHomeUser.return_value = child
    session = FlowSession()
    with (
        patch(
            "music_assistant.providers.plex.setup_flow.discover_local_servers",
            AsyncMock(return_value=(None, None)),
        ),
        patch(
            "music_assistant.providers.plex.setup_flow._authenticate",
            AsyncMock(return_value=OWNER_TOKEN),
        ) as authenticate,
        patch("music_assistant.providers.plex.profiles.MyPlexAccount", return_value=owner),
        patch(
            "music_assistant.providers.plex.setup_flow.get_section_info",
            AsyncMock(side_effect=error(f"token={CHILD_TOKEN}")),
        ) as sections,
        pytest.raises(AbortFlow, match="cancelled"),
    ):
        await run_setup(session)  # type: ignore[arg-type]
    assert session.forms[-1][2] == {"base": "cannot_connect"}
    assert sections.await_args is not None
    assert sections.await_args.args[1] == CHILD_TOKEN
    sections.assert_awaited_once()
    authenticate.assert_awaited_once()
    assert session.finished is None


async def test_revoked_server_access_at_runtime_cannot_reconnect_as_owner() -> None:
    """Profile revocation also fails closed after an instance has been restored."""
    provider = _provider("2")
    with (
        patch(
            "music_assistant.providers.plex.MyPlexAccount", return_value=_account(2, CHILD_TOKEN)
        ),
        patch(
            "music_assistant.providers.plex.resolve_server_auth_token",
            side_effect=PlexServerAccessError("revoked"),
        ),
        patch("music_assistant.providers.plex.PlexServer") as server,
        pytest.raises(LoginFailed, match="Reauthorize the selected Plex Home profile"),
    ):
        await provider.handle_async_init()
    server.assert_not_called()


async def test_native_setup_finish_encrypts_profile_identity_and_scoped_token() -> None:
    """The existing setup engine encrypts profile metadata and the switched token."""
    cipher = Fernet(Fernet.generate_key())
    controller: Any = SimpleNamespace()
    controller.encrypt_string = lambda value: cipher.encrypt(value.encode()).decode()
    controller._encrypt_values = lambda values: SetupFlowMixin._encrypt_values(controller, values)
    controller._create_provider_instance = AsyncMock(
        return_value=SimpleNamespace(instance_id="plex-child")
    )
    controller._provider_finish_step_id = lambda _instance: "finish"
    session: Any = SimpleNamespace(
        context=SimpleNamespace(domain="plex"), finish_step_id=None, finish_options={}
    )
    result = await SetupFlowMixin._finish_provider_setup(
        controller,
        session,
        {CONF_AUTH_TOKEN: CHILD_TOKEN, CONF_PROFILE_ID: "2", CONF_PROFILE_NAME: "Child"},
    )
    stored = controller._create_provider_instance.call_args.kwargs["setup_data"]
    assert stored[CONF_AUTH_TOKEN] != CHILD_TOKEN
    assert cipher.decrypt(stored[CONF_AUTH_TOKEN].encode()).decode() == CHILD_TOKEN
    assert cipher.decrypt(stored[CONF_PROFILE_ID].encode()).decode() == "2"
    assert CONF_PROFILE_PIN not in stored
    assert OWNER_TOKEN not in str(stored)
    assert result == {"instance_id": "plex-child"}


@pytest.mark.parametrize("reload_fails", [False, True])
async def test_native_reconfigure_is_isolated_and_rolls_back_on_failure(
    reload_fails: bool,
) -> None:
    """Reconfiguring one encrypted profile never changes another provider instance."""
    cipher = Fernet(Fernet.generate_key())

    def encrypt(value: str) -> str:
        return cipher.encrypt(value.encode()).decode()

    store = {
        "plex-child": {
            "values": {},
            "setup_data": {
                CONF_AUTH_TOKEN: encrypt(CHILD_TOKEN),
                CONF_PROFILE_ID: encrypt("2"),
            },
        },
        "plex-second": {
            "setup_data": {
                CONF_AUTH_TOKEN: encrypt(SECOND_TOKEN),
                CONF_PROFILE_ID: encrypt("3"),
            }
        },
    }
    before = deepcopy(store)
    controller: Any = SimpleNamespace()
    controller.encrypt_string = encrypt
    controller._encrypt_values = lambda values: SetupFlowMixin._encrypt_values(controller, values)
    controller.get = lambda path: store[path.split("/")[1]]

    def set_value(path: str, value: Any) -> None:
        _, instance, section = path.split("/")
        store[instance][section] = value

    controller.set = set_value
    controller.get_provider_config = AsyncMock(
        return_value=SimpleNamespace(instance_id="plex-child")
    )
    controller.mass = SimpleNamespace(
        load_provider=AsyncMock(),
        load_provider_config=AsyncMock(
            side_effect=LoginFailed("reauthorize") if reload_fails else None
        ),
    )
    controller.update_provider_last_error = MagicMock()
    session: Any = SimpleNamespace(
        context=SimpleNamespace(instance_id="plex-child"), finish_options={"enabled": True}
    )
    values: dict[str, Any] = {CONF_AUTH_TOKEN: "rotated-child-token", CONF_PROFILE_ID: "2"}
    if reload_fails:
        with pytest.raises(SetupFlowError):
            await SetupFlowMixin._finish_provider_reconfigure(controller, session, values)
        assert store == before
        controller.mass.load_provider.assert_awaited_once_with("plex-child")
    else:
        await SetupFlowMixin._finish_provider_reconfigure(controller, session, values)
        assert store["plex-child"]["values"] == session.finish_options
        stored = store["plex-child"]["setup_data"]
        assert cipher.decrypt(stored[CONF_PROFILE_ID].encode()).decode() == "2"
        assert cipher.decrypt(stored[CONF_AUTH_TOKEN].encode()).decode() == "rotated-child-token"
    assert store["plex-second"] == before["plex-second"]


async def test_reconfigure_does_not_prefill_library_removed_from_profile_access() -> None:
    """Restricted reconfiguration never offers a previously authorized owner-only library."""
    session = FlowSession()
    await _collect_library(
        session,  # type: ignore[arg-type]
        [SECTION],
        {CONF_LIBRARY_ID: "Server / Adults only"},
        "plex-child",
        "2",
    )
    library = session.forms[0][1][0]
    assert library.value == "Server / Music"
    assert [option.value for option in library.options] == ["Server / Music"]
