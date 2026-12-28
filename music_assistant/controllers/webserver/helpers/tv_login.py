"""One-use Home Assistant sign-in for a TV and a separate phone browser."""

from __future__ import annotations

import html
import secrets
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final
from urllib.parse import urlsplit

from aiohttp import web
from music_assistant_models.errors import AuthenticationFailed, RateLimited

from .login_flow import AUTH_CODE_RE, AuthTransport, PendingLogin

if TYPE_CHECKING:
    from .auth_providers import LoginProvider

TV_LOGIN_TTL: Final = 180
MAX_TV_LOGINS: Final = 64
_COOKIE: Final = "ma_tv_browser"
_HEADERS: Final = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; "
    "base-uri 'none'; form-action 'self'; style-src 'unsafe-inline'",
}


@dataclass
class TvLogin:
    """A request owned by one direct websocket, with a separate browser approval."""

    client_id: str
    base: str
    pin: str
    expires_at: float
    pending: PendingLogin | None = None
    browser: str | None = None
    confirmation: str | None = None
    user_id: str | None = None
    approved: bool = False


class TvLogins:
    """Bounded, event-loop-local TV sign-ins. No access tokens are stored here."""

    def __init__(self) -> None:
        """Initialise the pending TV sessions."""
        self._sessions: dict[str, TvLogin] = {}

    def start(self, client_id: str, base: str) -> dict[str, str]:
        """Replace this socket's previous request and return the QR address and number."""
        self.disconnect(client_id)
        if len(self._sessions) >= MAX_TV_LOGINS:
            raise RateLimited("Too many pending TV sign-ins")
        pair_id = secrets.token_urlsafe(32)
        pin = f"{secrets.randbelow(1_000_000):06d}"
        self._sessions[pair_id] = TvLogin(client_id, base, pin, time.monotonic() + TV_LOGIN_TTL)
        return {"pair_id": pair_id, "pin": pin, "url": f"{base}/auth/tv?pair={pair_id}"}

    def disconnect(self, client_id: str) -> None:
        """Discard requests belonging to a closing socket and prune expired ones."""
        now = time.monotonic()
        for key, session in list(self._sessions.items()):
            if session.client_id == client_id or session.expires_at <= now:
                del self._sessions[key]

    def take(self, client_id: str, pair_id: str, *, cancel: bool = False) -> str | None:
        """Consume an approved user ID once, return None while pending, or reject stale IDs."""
        session = self._get(pair_id)
        if not session or session.client_id != client_id:
            raise AuthenticationFailed("TV sign-in expired")
        if cancel or session.approved:
            del self._sessions[pair_id]
            return None if cancel else session.user_id
        return None

    async def scan(self, request: web.Request, provider: LoginProvider | None) -> web.Response:
        """Start Home Assistant OAuth on the phone, independent of ordinary web sign-ins."""
        pair_id = request.query.get("pair", "")
        session = self._get(pair_id)
        if not provider or not session or session.browser:
            return _expired()
        pending = PendingLogin(
            state=f"tv.{secrets.token_urlsafe(32)}",
            provider_id="homeassistant",
            transport=AuthTransport.DIRECT,
            redirect_uri=f"{session.base}/auth/tv/callback",
            redirect_target="server",
            expires_at=session.expires_at,
            idp_code_verifier=secrets.token_urlsafe(64),
        )
        browser = secrets.token_urlsafe(32)
        session.browser = browser
        url = await provider.build_authorization_url(pending)
        if not url or self._get(pair_id) is not session:
            self._sessions.pop(pair_id, None)
            return _expired()
        session.pending = pending
        response = web.Response(
            status=302,
            headers={
                "Location": url,
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
            },
        )
        response.set_cookie(
            _COOKIE,
            browser,
            max_age=TV_LOGIN_TTL,
            path=f"{urlsplit(session.base).path}/auth/tv",
            secure=session.base.startswith("https://"),
            httponly=True,
            samesite="Lax",
        )
        return response

    async def callback(self, request: web.Request, provider: LoginProvider | None) -> web.Response:
        """Exchange the phone's code once and show consent without issuing a session."""
        match = self._browser_session(request)
        if not match or not provider:
            return _expired()
        pair_id, session = match
        pending = session.pending
        if not pending or request.query.get("state") != pending.state:
            return _expired()
        session.pending = None
        code = request.query.get("code", "")
        if "error" in request.query or not AUTH_CODE_RE.fullmatch(code):
            self._sessions.pop(pair_id, None)
            return _expired()
        try:
            user = await provider.complete_authorization(pending, {"code": code})
        except AuthenticationFailed:
            self._sessions.pop(pair_id, None)
            return _expired()
        if self._get(pair_id) is not session or not user.enabled:
            return _expired()
        session.user_id = user.user_id
        session.confirmation = secrets.token_urlsafe(32)
        return _page(
            f"<h1>Sign in on your TV?</h1><p>This gives the TV access to Music Assistant as "
            f"<strong>{html.escape(user.username)}</strong>.</p>"
            f"<h2>{session.pin}</h2><p>Only approve if you started this on your own TV "
            "and the number on its screen matches.</p>"
            '<form method="post" action="confirm">'
            f'<input type="hidden" name="confirmation" value="{session.confirmation}">'
            '<button name="choice" value="approve">Numbers match — sign in</button>'
            '<button name="choice" value="deny">Cancel</button></form>'
        )

    async def confirm(self, request: web.Request) -> web.Response:
        """Accept only an explicit decision from the browser that completed OAuth."""
        if request.content_type != "application/x-www-form-urlencoded":
            return _expired()
        form = await request.post()
        match = self._browser_session(request)
        if not match:
            return _expired()
        pair_id, session = match
        if not session.confirmation or form.get("confirmation") != session.confirmation:
            return _expired()
        session.confirmation = None
        if form.get("choice") != "approve":
            del self._sessions[pair_id]
            return _page("<h1>TV sign-in cancelled</h1>")
        session.approved = True
        return _page("<h1>Approved</h1><p>Return to your TV to finish signing in.</p>")

    def _get(self, pair_id: str) -> TvLogin | None:
        session = self._sessions.get(pair_id)
        if session and session.expires_at <= time.monotonic():
            del self._sessions[pair_id]
            return None
        return session

    def _browser_session(self, request: web.Request) -> tuple[str, TvLogin] | None:
        if browser := request.cookies.get(_COOKIE):
            for key, session in self._sessions.items():
                if session.browser == browser and session.expires_at > time.monotonic():
                    return key, session
        return None


def _expired() -> web.Response:
    return _page("<h1>Sign-in stopped</h1><p>Get a new code on your TV and try again.</p>", 400)


def _page(body: str, status: int = 200) -> web.Response:
    return web.Response(
        text='<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        "<title>MA Family · TV sign-in</title><style>body{background:#101923;color:white;"
        "font:18px system-ui;max-width:26rem;margin:10vh auto;padding:1rem}h2{font-size:3rem;"
        "letter-spacing:.15em;color:#67f7ff}button{font:inherit;width:100%;border:none;"
        "border-radius:1rem;margin:.5rem 0;padding:1rem}button:first-of-type{background:#67f7ff}"
        f"</style><body>{body}</body></html>",
        status=status,
        content_type="text/html",
        headers=_HEADERS,
    )
