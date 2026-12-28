"""Exercise phone approval and WebSocket ownership for TV sessions."""

from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import CookieJar, test_utils, web
from music_assistant_models.auth import User, UserRole
from music_assistant_models.errors import AuthenticationFailed, RateLimited

from music_assistant.controllers.webserver.helpers.tv_login import (
    MAX_TV_LOGINS,
    TV_LOGIN_TTL,
    TvLogins,
)

from .conftest import _create_ws_client

if TYPE_CHECKING:
    from music_assistant.controllers.webserver.controller import WebserverController


@pytest.mark.parametrize("choice", ["approve", "deny", "disabled"])
async def test_phone_sign_in(webserver: WebserverController, choice: str) -> None:
    """Only explicit consent can issue a session, once and to its original TV."""
    auth = webserver.auth
    owner = _create_ws_client(webserver)
    other = _create_ws_client(webserver)
    user = User(user_id="one", username="alice", role=UserRole.USER)
    provider = AsyncMock()
    provider.build_authorization_url.return_value = "https://ha.example/auth/authorize"
    provider.complete_authorization.return_value = user
    auth.login_providers["homeassistant"] = provider
    app = web.Application()
    app.router.add_get("/auth/tv", webserver._handle_tv_scan)
    app.router.add_get("/auth/tv/callback", webserver._handle_tv_callback)
    app.router.add_post("/auth/tv/confirm", auth.tv_logins.confirm)
    server = test_utils.TestServer(app)
    async with test_utils.TestClient(server, cookie_jar=CookieJar(unsafe=True)) as phone:
        base = str(phone.make_url("/")).rstrip("/")
        with (
            patch.object(auth, "_get_calling_client", return_value=owner) as caller,
            patch.object(auth, "_sync_ha_oauth_provider", new=AsyncMock()),
            patch.object(webserver, "get_auth_callback_base", return_value=base),
            patch.object(auth, "get_user", return_value=None if choice == "disabled" else user),
            patch.object(auth, "create_token", return_value="session-for-tv") as issue,
        ):
            start = await auth.start_tv_login()
            key = start["pair_id"]
            assert start["url"] == f"{base}/auth/tv?pair={key}"
            assert len(start["pin"]) == 6
            confirmation = await _open_consent(phone, provider, start)
            assert await auth.poll_tv_login(key) == {"status": "pending"}
            form = {"choice": "approve", "confirmation": "wrong"}
            assert (await phone.post("/auth/tv/confirm", data=form)).status == 400
            assert await auth.poll_tv_login(key) == {"status": "pending"}
            form = {
                "choice": "deny" if choice == "deny" else "approve",
                "confirmation": confirmation,
            }
            assert (await phone.post("/auth/tv/confirm", data=form)).status == 200
            assert (await phone.post("/auth/tv/confirm", data=form)).status == 400
            caller.return_value = other
            assert await auth.poll_tv_login(key) == {"status": "expired"}
            await auth.cancel_tv_login(key)
            issue.assert_not_awaited()
            caller.return_value = owner
            replies = await asyncio.gather(auth.poll_tv_login(key), auth.poll_tv_login(key))
            if choice == "approve":
                assert {"status": "approved", "access_token": "session-for-tv"} in replies
                issue.assert_awaited_once_with(user, name="MA Family TV")
            else:
                issue.assert_not_awaited()
            assert {"status": "expired"} in replies
            assert await auth.poll_tv_login(key) == {"status": "expired"}


async def _open_consent(
    phone: test_utils.TestClient[web.Request, web.Application],
    provider: AsyncMock,
    start: dict[str, str],
) -> str:
    scan = await phone.get(f"/auth/tv?pair={start['pair_id']}", allow_redirects=False)
    assert scan.status == 302
    assert scan.headers["Location"] == provider.build_authorization_url.return_value
    pending = provider.build_authorization_url.await_args.args[0]
    assert pending.redirect_uri == str(phone.make_url("/auth/tv/callback"))
    callback = f"/auth/tv/callback?state={pending.state}&code=test"
    assert (await phone.get("/auth/tv/callback?state=wrong&code=test")).status == 400
    provider.complete_authorization.assert_not_awaited()
    consent = await phone.get(callback)
    assert consent.status == 200
    text = await consent.text()
    assert start["pin"] in text
    assert "alice" in text
    assert "session-for-tv" not in text
    assert (await phone.get(callback)).status == 400
    provider.complete_authorization.assert_awaited_once_with(pending, {"code": "test"})
    match = re.search(r'name="confirmation" value="([^"]+)"', text)
    assert match
    return match[1]


def test_lifetime_and_capacity() -> None:
    """Replacing, disconnecting, cancelling or expiring a TV request invalidates it."""
    sessions = TvLogins()
    base = "https://ma.example"
    first = sessions.start("TV", base)
    second = sessions.start("TV", base)
    with pytest.raises(AuthenticationFailed):
        sessions.take("TV", first["pair_id"])
    sessions.disconnect("TV")
    with pytest.raises(AuthenticationFailed):
        sessions.take("TV", second["pair_id"])
    third = sessions.start("TV", base)
    sessions.take("TV", third["pair_id"], cancel=True)
    with pytest.raises(AuthenticationFailed):
        sessions.take("TV", third["pair_id"])
    with patch("music_assistant.controllers.webserver.helpers.tv_login.time.monotonic") as clock:
        clock.return_value = 10
        requests = [sessions.start(str(i), base) for i in range(MAX_TV_LOGINS)]
        with pytest.raises(RateLimited):
            sessions.start("overflow", base)
        clock.return_value += TV_LOGIN_TTL
        with pytest.raises(AuthenticationFailed):
            sessions.take("0", requests[0]["pair_id"])
        assert sessions.start("fresh", base)
