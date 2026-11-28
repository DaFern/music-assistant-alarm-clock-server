"""Plex Home profile selection and identity verification."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

import requests
from plexapi.exceptions import BadRequest, PlexApiException, Unauthorized
from plexapi.myplex import MyPlexAccount, MyPlexUser

_REQUEST_SECRET = re.compile(
    r"""(?i)([?&](?:pin|x-plex-token|auth(?:entication)?token)=)[^&\s"']+"""
)


class PlexProfileAuthError(Exception):
    """A Plex Home identity could not be authorized or verified."""


class PlexProfilePinError(PlexProfileAuthError):
    """The selected Plex Home profile requires a valid PIN."""


@dataclass(frozen=True)
class PlexHomeProfile:
    """An available Plex Home identity, without its credentials."""

    profile_id: str
    name: str
    protected: bool = False
    user: MyPlexUser | None = field(default=None, repr=False)


def verify_profile_identity(account: MyPlexAccount, profile_id: str) -> None:
    """
    Verify that an authenticated account still belongs to the selected identity.

    :param account: The authenticated Plex account.
    :param profile_id: The persisted or explicitly selected Plex account id.
    """
    _protect_request_logging()
    if not account.authToken or not account.id or str(account.id) != profile_id:
        raise PlexProfileAuthError("The Plex token does not match the selected profile")


def get_home_profiles(auth_token: str) -> tuple[MyPlexAccount, list[PlexHomeProfile]]:
    """
    Return the signed-in account and its available Plex Home profiles.

    :param auth_token: The freshly authorized account token.
    """
    _protect_request_logging()
    try:
        account = MyPlexAccount(token=auth_token)
        if not account.id or not account.authToken:
            raise PlexProfileAuthError("Plex did not return an authenticated account")
        profiles = [
            PlexHomeProfile(
                profile_id=str(account.id),
                name=account.title or account.username or str(account.id),
            )
        ]
        if account.home:
            profiles.extend(
                PlexHomeProfile(
                    profile_id=str(user.id),
                    name=user.title,
                    protected=bool(user.protected),
                    user=user,
                )
                for user in account.users()
                if user.home and user.id and user.id != account.id
            )
        return account, profiles
    except PlexApiException, requests.RequestException:
        # Plex exceptions can include request URLs and credentials.
        raise PlexProfileAuthError("Could not load Plex Home profiles; sign in again") from None


def authorize_home_profile(
    account: MyPlexAccount, profile: PlexHomeProfile, pin: str | None = None
) -> MyPlexAccount:
    """
    Authorize an explicitly selected Home profile without retaining its PIN.

    :param account: The account used to authorize the setup flow.
    :param profile: The selected profile from that account's Home profiles.
    :param pin: The transient profile PIN, if required.
    """
    _protect_request_logging()
    if profile.protected and (
        not pin or len(pin) != 4 or any(char not in "0123456789" for char in pin)
    ):
        raise PlexProfilePinError("Enter the four-digit PIN for this profile")
    try:
        selected = (
            account.switchHomeUser(profile.user, pin=pin) if profile.user is not None else account
        )
        verify_profile_identity(selected, profile.profile_id)
        if profile.user is not None and selected.authToken == account.authToken:
            raise PlexProfileAuthError("Plex did not issue a token for the selected profile")
        return selected
    except Unauthorized, BadRequest:
        if profile.protected:
            raise PlexProfilePinError("The profile PIN was not accepted") from None
        raise PlexProfileAuthError("Could not authorize this Plex Home profile") from None
    except PlexApiException, requests.RequestException:
        raise PlexProfileAuthError("Could not authorize this Plex Home profile") from None


def _protect_request_logging() -> None:
    """Redact credential query parameters, including PlexAPI's switch-profile PIN."""
    # Keep a stateless filter installed: overlapping authorization threads must not remove
    # each other's protection, and no PIN or token values need to be retained in the filter.
    for name in ("plexapi", "urllib3.connectionpool"):
        logging.getLogger(name).addFilter(_redact_request_secrets)


def _redact_request_secrets(record: logging.LogRecord) -> bool:
    """Remove PIN and token query values even when HTTP debug logging is enabled."""
    message = record.getMessage()
    if _REQUEST_SECRET.search(message):
        record.msg = _REQUEST_SECRET.sub(r"\1<redacted>", message)
        record.args = ()
    return True
