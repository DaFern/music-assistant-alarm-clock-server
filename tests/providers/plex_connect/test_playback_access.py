"""Companion HTTP routes with synthetic PMS responses and MA's real queue access policy."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import urlencode
from xml.etree.ElementTree import Element, SubElement

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import make_mocked_request
from music_assistant_models.auth import User, UserRole
from music_assistant_models.config_entries import ProviderAccess
from music_assistant_models.enums import ProviderSharing, QueueOption
from music_assistant_models.errors import MediaNotFoundError
from plexapi.exceptions import BadRequest, NotFound, Unauthorized
from plexapi.playqueue import PlayQueue

from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_current_user,
    user_auth_context,
)
from music_assistant.providers.plex.helpers import LIBRARY_TYPE_MUSIC
from music_assistant.providers.plex.playback_reporter import PlexPlaybackReporter
from music_assistant.providers.plex_connect import access
from music_assistant.providers.plex_connect.server import PlexRemoteControlServer
from tests.common import set_music_source_access
from tests.controllers.player_queues.test_play_media_access import _controller, _track

KEY = "/library/metadata/43"
QUEUE = "/playQueues/5?window=200&own=1"


def _item(section: int, rating: int = 43, kind: str = "track") -> Any:
    return SimpleNamespace(
        key=f"/library/metadata/{rating}" if kind != "playlist" else f"/playlists/{rating}",
        type=kind,
        ratingKey=rating,
        librarySectionID=section,
        playQueueItemID=rating + 100,
    )


def _queue(*items: Any, shuffled: bool = False) -> Any:
    return SimpleNamespace(
        items=list(items),
        playQueueID=5,
        playQueueVersion=2,
        playQueueTotalCount=len(items),
        playQueueSelectedItemID=items[0].playQueueItemID,
        playQueueSelectedItemOffset=0,
        playQueueShuffled=shuffled,
        playQueueSourceURI="library:///directory/%2Fplaylists%2F12",
    )


def _source(mass: Any, label: str, profile: int, section: int, machine: str = "home") -> Any:
    instance = f"plex--{label}"
    return SimpleNamespace(
        mass=mass,
        instance_id=instance,
        _myplex_account=SimpleNamespace(id=profile, uuid=f"uuid-{profile}"),
        _plex_library=SimpleNamespace(key=section),
        _plex_server=Mock(machineIdentifier=machine, fetchItem=Mock(return_value=_item(section))),
        _baseurl="https://configured.invalid",
        playback_reporter=Mock(spec=PlexPlaybackReporter),
        _get_library_type=lambda: LIBRARY_TYPE_MUSIC,
        get_setup_value=lambda _key: str(profile),
        get_track=AsyncMock(side_effect=lambda key: _track(key, instance, instance)),
    )


def _mock_identity(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Serve only synthetic account responses from the configured PMS."""
    http = SimpleNamespace(anonymous=401, invalid=401, status=200, body=None)
    calls: list[str] = []

    @asynccontextmanager
    async def get(url: str, *, allow_redirects: bool, headers: Any = None) -> Any:
        assert not allow_redirects
        assert url == "https://configured.invalid/user"
        calls.append(url)
        profile = (headers or {}).get("X-Plex-Token")
        if not headers:
            yield SimpleNamespace(status=http.anonymous)
        elif profile in ("10", "20", "30", "40"):
            body = f'<User id="{profile}" uuid="uuid-{profile}"/>'.encode()
            yield SimpleNamespace(
                status=http.status, read=AsyncMock(return_value=http.body or body)
            )
        else:
            yield SimpleNamespace(status=http.invalid)

    session = Mock()
    http.session = session
    session.return_value.__aenter__ = AsyncMock(return_value=SimpleNamespace(get=get))
    session.return_value.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(access, "ClientSession", session)
    monkeypatch.setattr(access, "_IDENTITY_LIMIT", AsyncMock())
    monkeypatch.setattr(access, "_MEDIA_LIMIT", AsyncMock())
    return http, calls


async def _queue_pms(home: Any, aiohttp_server: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Serve empty /user and distinct per-account records over real loopback HTTP."""
    monkeypatch.setattr(access, "ClientSession", ClientSession)
    http = home.http
    http.body = b'<MediaContainer size="0"/>'
    http.anonymous = http.invalid = 403
    http.machine = "home"
    http.posts = []
    http.controls = [403, 403]
    responses: dict[str, web.Response] = {}
    http.responses = responses
    http.on_request = lambda _token: None
    http.records = {
        token: {"id": 876500 + i, "owner": i, "clientIdentifier": "speaker"}
        for i, profile in enumerate(("10", "20", "30", "40"), 1)
        for token in (profile, f"private-{profile}")
    }

    async def user(request: web.Request) -> web.Response:
        assert "X-Plex-Pms-Api-Version" not in request.headers
        token = request.headers.get("X-Plex-Token")
        if token not in http.records:
            return web.Response(status=http.invalid if token else http.anonymous)
        return web.Response(body=http.body, content_type="application/xml")

    async def identity(request: web.Request) -> web.Response:
        assert "X-Plex-Token" not in request.headers
        assert "X-Plex-Pms-Api-Version" not in request.headers
        return web.json_response({"MediaContainer": {"machineIdentifier": http.machine}})

    async def queue(request: web.Request) -> web.Response:
        # Model a PMS that does not expose this endpoint on the default legacy API.
        if request.headers.getall("X-Plex-Pms-Api-Version", []) != ["1.0.0"]:
            return web.Response(status=404)
        assert request.headers["X-Plex-Client-Identifier"] == "speaker"
        assert request.headers["X-Plex-Product"] == "Music Assistant"
        assert not request.query
        assert not await request.read()
        assert not request.cookies
        token = request.headers.get("X-Plex-Token")
        if token not in http.records:
            http.posts.append("invalid" if token else "anonymous")
            return web.Response(status=http.controls[int(bool(token))])
        http.posts.append(token)
        http.on_request(token)
        if token is not None and token in responses:
            return responses[token]
        return web.json_response(
            {"MediaContainer": {"size": 1, "DownloadQueue": [http.records[token]]}}
        )

    app = web.Application()
    app.router.add_get("/user", user)
    app.router.add_get("/identity", identity)
    app.router.add_post("/downloadQueue", queue)
    server = await aiohttp_server(app)
    for source in home.sources:
        source._baseurl = str(server.make_url("")).rstrip("/")
        source._plex_server._token = f"private-{source._myplex_account.id}"
    home.sources[-1]._plex_server._token = "private-elsewhere"


@pytest.fixture
async def home(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, aiohttp_server: Any
) -> Any:
    """Two adults, a restricted child, and a matching rating key on a different server."""
    ctrl = _controller()
    mass = ctrl.mass
    mass.player_queues = ctrl
    mass.players.get_player.return_value.configure_mock(player_id="q1", attached_protocols={})
    mass.players.get_playback_owner.side_effect = lambda player: player
    mass.players.get_active_queue.return_value = ctrl.get("q1")
    ctrl.set_shuffle = AsyncMock()
    users = {
        name: User(user_id=name, username=name, role=UserRole.USER)
        for name in ("adult", "other", "child")
    }
    mass.webserver.auth.get_user = AsyncMock(side_effect=users.get)
    sources = [
        _source(mass, "ordinary", 10, 1),
        _source(mass, "christmas", 10, 2),
        _source(mass, "second", 20, 1),
        _source(mass, "kids", 30, 3),
        _source(mass, "elsewhere", 10, 2, "away"),
    ]
    # Two libraries on this account resolve the same rating key identically.
    sources[1]._plex_server = sources[0]._plex_server
    records = {
        source.instance_id: ProviderAccess(owner=owner, sharing=ProviderSharing.PRIVATE)
        for source, owner in zip(
            sources, ("adult", "adult", "other", "child", "adult"), strict=True
        )
    }
    set_music_source_access(mass, records)
    mass.get_provider_instances.return_value = sources
    mass.get_provider.side_effect = lambda key, **_kwargs: next(
        (s for s in sources if s.instance_id == key), None
    )
    pending: list[asyncio.Task[Any]] = []

    def schedule(coro: Any, **_kwargs: Any) -> None:
        pending.append(asyncio.create_task(coro))

    mass.create_task.side_effect = schedule
    remote = PlexRemoteControlServer(sources[0], ma_player_id="q1", client_id="speaker")
    monkeypatch.setattr(remote, "_broadcast_timeline", AsyncMock())
    remote.app.freeze()
    http, calls = _mock_identity(monkeypatch)

    async def send(
        profile: str | None = "10", command: str = "playMedia", headers: Any = None, **query: str
    ) -> Any:
        if command == "playMedia":
            query.setdefault("key", KEY)
            query.setdefault("machineIdentifier", "home")
        if profile is not None:
            query["token"] = profile
        path = f"/player/playback/{command}?{urlencode(query)}"
        request = make_mocked_request("GET", path, headers=headers or {})
        match = await remote.app.router.resolve(request)
        return await match.handler(request)

    result = SimpleNamespace(
        ctrl=ctrl,
        data=ctrl._queue_data["q1"],
        remote=remote,
        records=records,
        sources=sources,
        users=users,
        pending=pending,
        send=send,
        calls=calls,
        http=http,
    )
    if getattr(request, "param", None) in ("queue", "queue404"):
        await _queue_pms(result, aiohttp_server, monkeypatch)
        if request.param == "queue404":
            http.controls = [404, 404]
    return result


@pytest.fixture
async def queue_home(home: Any, aiohttp_server: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Simulate a PMS that accepts the handoff but supplies no user fields."""
    await _queue_pms(home, aiohttp_server, monkeypatch)
    return home


async def test_queue_identity_selects_exact_account(
    queue_home: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Compare server records, not client fields, and keep the proof out of logs."""
    caplog.set_level(logging.INFO, logger="music_assistant.providers.plex_connect.server")
    home = queue_home
    home.sources[0]._plex_server.fetchItem.return_value = _item(2)
    response = await home.send(
        headers={"X-Plex-Client-Identifier": "phone", "X-Plex-Pms-Api-Version": "0.0"},
        address="private-host",
        owner="3",
        userID="30",
        downloadQueueID="876503",
    )
    assert response.status == 200
    assert home.http.posts == [
        "anonymous",
        "invalid",
        "10",
        "private-10",
        "private-20",
        "private-30",
    ]
    assert home.data.userid == "adult"
    assert home.data.items[0].media_item.provider == "plex--christmas"
    assert home.remote._binding.identity == ("10", "uuid-10")
    assert "queue_probe=matched has_id=False has_uuid=False owner_match=matched" in caplog.text
    assert not any(text in caplog.text for text in ("private-", "87650", "uuid-"))
    assert (await home.send("20")).status == 200
    assert home.data.userid == "other"
    assert home.data.items[0].media_item.provider == "plex--second"


@pytest.mark.parametrize(
    ("token", "changes"),
    [
        ("private-20", {"owner": 1, "id": 876501}),
        ("private-20", {"owner": 1}),
        ("private-20", {"id": 876501}),
        ("10", {"clientIdentifier": "phone"}),
        ("10", {"owner": 2}),
        ("10", {"id": 876502}),
        ("10", {"owner": None}),
        ("10", {"id": True}),
    ],
)
async def test_queue_identity_requires_coherent_records(
    queue_home: Any, token: str, changes: dict[str, Any]
) -> None:
    """Neither half of a PMS record, nor a collision across profiles, proves identity."""
    queue_home.http.records[token].update(changes)
    assert (await queue_home.send()).status == 403
    assert not queue_home.data.items
    queue_home.sources[0]._plex_server.fetchItem.assert_not_called()


@pytest.mark.parametrize(
    "body",
    [
        b'<MediaContainer size="0" friendlyName="private-server" version="private-version"/>',
        b'<MediaContainer size="1"/>',
        b'<MediaContainer totalSize="1" offset="0"/>',
        b"<MediaContainer>private-text</MediaContainer>",
        b'<MediaContainer owner="10" title="private-title">uuid-10</MediaContainer>',
    ],
)
async def test_container_metadata_never_selects_the_account(
    queue_home: Any, body: bytes, caplog: pytest.LogCaptureFixture
) -> None:
    """Use only the independent PMS proof, even if the container suggests another user."""
    caplog.set_level(logging.INFO, logger="music_assistant.providers.plex_connect.server")
    home = queue_home
    home.http.body = body
    assert (await home.send("40")).status == 403
    assert not home.data.items
    assert home.remote._binding is None
    assert "owner_match=queue-unmatched" in caplog.text
    assert (await home.send("20")).status == 200
    assert home.data.userid == "other"
    assert home.data.items[0].media_item.provider == "plex--second"
    assert "queue_probe=matched" in caplog.text
    assert "private-" not in caplog.text
    assert "uuid-10" not in caplog.text


@pytest.mark.parametrize(
    ("caller", "body", "machine"),
    [
        (None, b"<MediaContainer/>", "home"),
        ("invalid", b"<MediaContainer/>", "home"),
        ("10", b"<MediaContainer/>", "away"),
        ("10", b'<MediaContainer userID="10"/>', "home"),
        ("10", b"<MediaContainer><Unknown/></MediaContainer>", "home"),
        ("10", b'<MediaContainer size="1" userUUID="" title="private"/>', "home"),
        ("10", b'<MediaContainer size="1" accountID="10"/>', "home"),
        ("10", b'<MediaContainer userId="10" userUUID="uuid-10"/>', "home"),
        ("10", b'<MediaContainer id="10" uuid="uuid-10"/>', "home"),
        ("10", b'<MediaContainer title="private"><User id="10"/></MediaContainer>', "home"),
        ("10", b'<MediaContainer title="private">', "home"),
    ],
)
async def test_queue_probe_requires_authenticated_container_without_identity(
    queue_home: Any, caller: str | None, body: bytes, machine: str
) -> None:
    """Never use the comparison to rescue malformed, partial or conflicting identities."""
    queue_home.http.body = body
    queue_home.http.machine = machine
    assert (await queue_home.send(caller)).status == 403
    assert not queue_home.http.posts


@pytest.mark.parametrize("control", [0, 1])
@pytest.mark.parametrize("status", [200, 302, 400])
async def test_queue_probe_rejects_unsafe_controls(
    queue_home: Any, control: int, status: int, caplog: pytest.LogCaptureFixture
) -> None:
    """Stop if either queue control succeeds, redirects or fails unexpectedly."""
    caplog.set_level(logging.WARNING, logger="music_assistant.providers.plex_connect.server")
    queue_home.http.controls[control] = status
    assert (await queue_home.send()).status == 403
    assert queue_home.http.posts == ["anonymous", "invalid"][: control + 1]
    assert not queue_home.data.items
    assert queue_home.remote._binding is None


@pytest.mark.parametrize("control", ["anonymous", "invalid"])
@pytest.mark.parametrize("status", [200, 302, 404])
async def test_queue_404_requires_independent_authentication(
    queue_home: Any, control: str, status: int
) -> None:
    """No queue comparison can compensate for missing /user authentication."""
    queue_home.http.controls = [404, 404]
    setattr(queue_home.http, control, status)
    assert (await queue_home.send()).status == 403
    assert not queue_home.http.posts
    assert not queue_home.data.items
    assert queue_home.remote._binding is None


@pytest.mark.parametrize("controls", [(404, 403), (403, 404), (404, 404)])
@pytest.mark.parametrize("caller", ["10", "40"])
async def test_queue_404_requires_positive_account_match(
    queue_home: Any,
    controls: tuple[int, int],
    caller: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """PMS hides the route from controls; only an exact authenticated match can play."""
    caplog.set_level(logging.INFO, logger="music_assistant.providers.plex_connect.server")
    home = queue_home
    home.http.controls = controls
    response = await home.send(caller, address="private-host", owner="private-value")
    assert home.http.posts == [
        "anonymous",
        "invalid",
        caller,
        "private-10",
        "private-20",
        "private-30",
    ]
    [line] = [m for m in caplog.messages if m.startswith("Plex identity check:")]
    assert f"queue_anonymous={controls[0]} queue_invalid={controls[1]}" in line
    assert "anonymous=403 invalid=403 caller=200" in line
    assert not any(text in caplog.text for text in ("private-", "speaker", "87650", "uuid-"))
    if caller == "10":
        assert response.status == 200
        assert line.endswith("owner_match=matched")
        assert home.remote._binding.identity == ("10", "uuid-10")
        assert home.data.userid == "adult"
        assert home.data.items[0].media_item.provider == "plex--ordinary"
        return
    assert (response.status, response.text) == (403, "Playback denied")
    assert line.endswith("owner_match=queue-unmatched")
    assert home.remote._binding is None
    assert not home.data.items
    home.ctrl.mass.webserver.auth.get_user.assert_not_awaited()
    home.sources[0]._plex_server.fetchItem.assert_not_called()


@pytest.mark.parametrize(
    ("stage", "status", "expected", "result"),
    [
        ("invalid", 200, [], 403),
        ("invalid", 429, [], 502),
        ("10", 404, ["10"], 403),
        ("10", 403, ["10"], 403),
        ("10", 302, ["10"], 403),
        ("10", 200, ["10"], 403),
        ("10", 503, ["10"], 502),
        ("private-20", 403, ["10", "private-10", "private-20"], 403),
        ("private-20", 404, ["10", "private-10", "private-20"], 403),
        ("private-20", 429, ["10", "private-10", "private-20"], 502),
    ],
)
async def test_queue_404_stops_on_error(
    queue_home: Any,
    stage: str,
    status: int,
    expected: list[str],
    result: int,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Stop at the first failure and distinguish temporary errors from denials."""
    caplog.set_level(logging.INFO, logger="music_assistant.providers.plex_connect.server")
    http = queue_home.http
    http.controls = [404, status if stage == "invalid" else 403]
    http.responses[stage] = web.Response(
        status=status,
        body=b"private-response",
        content_type="application/json",
        headers={"Location": "/private-location"},
    )
    assert (await queue_home.send()).status == result
    assert http.posts == ["anonymous", "invalid", *expected]
    assert queue_home.remote._binding is None
    assert "private-" not in caplog.text
    assert not queue_home.data.items


async def test_queue_404_timeout(queue_home: Any) -> None:
    """A comparison timeout is temporary and cannot bind a user."""
    queue_home.http.controls = [403, 404]
    with patch.object(access, "asyncio", wraps=asyncio) as clock:
        clock.timeout.side_effect = lambda _seconds: asyncio.timeout(0)
        assert (await queue_home.send()).status == 502
        clock.timeout.assert_called_once_with(4)
    assert not any(token.startswith("private-") for token in queue_home.http.posts)
    assert queue_home.remote._binding is None


async def test_queue_404_rejects_collisions(
    queue_home: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """A later colliding profile invalidates an apparent match."""
    caplog.set_level(logging.INFO, logger="music_assistant.providers.plex_connect.server")
    queue_home.http.controls = [404, 403]
    queue_home.http.records["private-30"]["owner"] = 1
    assert (await queue_home.send()).status == 403
    assert "owner_match=queue-ambiguous" in caplog.text
    assert queue_home.remote._binding is None


async def test_queue_404_authentication_independent_of_logging(
    queue_home: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Always compare fresh records, even with suppressed or exhausted diagnostics."""
    home = queue_home
    home.http.controls = [404, 404]
    caplog.set_level(logging.WARNING, logger="music_assistant.providers.plex_connect.server")
    assert (await home.send()).status == 200
    assert home.http.posts.count("10") == 1
    caplog.set_level(logging.INFO, logger="music_assistant.providers.plex_connect.server")
    with patch("music_assistant.providers.plex_connect.server.time") as clock:
        clock.monotonic.return_value = 100
        assert (await home.send()).status == 200
        assert (await home.send()).status == 200
        clock.monotonic.return_value = 130
        assert (await home.send()).status == 200
        home.remote._identity_logs_left = 0
        clock.monotonic.return_value = 160
        assert (await home.send()).status == 200
        home.http.records["10"]["owner"] = 99
        assert (await home.send()).status == 403
    assert home.http.posts.count("10") == home.http.posts.count("private-30") == 6
    assert caplog.text.count("owner_match=matched") == 2


async def test_queue_404_preserves_binding(
    queue_home: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """A second user's failed handoff cannot take over a playing queue or use a stale profile."""
    caplog.set_level(logging.INFO, logger="music_assistant.providers.plex_connect.server")
    home = queue_home
    assert (await home.send()).status == 200
    binding = home.remote._binding
    items = list(home.data.items)
    home.http.posts.clear()
    home.http.controls = [404, 403]

    def rotate(_token: str) -> None:
        home.sources[2]._plex_server._token = "private-replaced"

    home.http.on_request = rotate
    assert (await home.send("20")).status == 403
    assert home.http.posts == ["anonymous", "invalid", "20"]
    assert home.remote._binding is binding
    assert home.data.items == items
    assert home.data.userid == "adult"
    assert "owner_match=queue-unverified" in caplog.text


@pytest.mark.parametrize(
    "reason",
    [
        "unknown",
        "profile",
        "disabled",
        "restricted",
        "revoked",
        "reloaded",
        "conflict",
        "split-profile",
        "duplicate-uuid",
        "foreign-url",
    ],
)
async def test_queue_identity_cannot_grant_wrong_account(queue_home: Any, reason: str) -> None:
    """Reject weak authentication, mismatched records, restricted users and stale probes."""
    home = queue_home
    http = home.http
    caller = "10"
    if reason == "unknown":
        caller = "40"
    elif reason == "profile":
        home.sources[0].get_setup_value = lambda _key: "30"
    elif reason == "disabled":
        home.users["adult"].enabled = False
    elif reason == "restricted":
        caller = "30"
        home.sources[3]._plex_server.fetchItem.return_value = _item(2)
    elif reason == "revoked":
        http.on_request = lambda _token: set_music_source_access(home.ctrl.mass, {})
    elif reason == "reloaded":

        def replace_source(token: str) -> None:
            if token == "private-30":
                home.sources[0] = SimpleNamespace(**vars(home.sources[0]))

        http.on_request = replace_source
    elif reason == "conflict":
        home.records["plex--christmas"].owner = "other"
        set_music_source_access(home.ctrl.mass, home.records)
    elif reason == "split-profile":
        home.sources[1]._plex_server = Mock(machineIdentifier="home", _token="private-40")
    elif reason == "duplicate-uuid":
        home.sources[2]._myplex_account.uuid = "uuid-10"
    elif reason == "foreign-url":
        home.sources[2]._baseurl = "https://other.invalid"
        caller = "20"
    assert (await home.send(caller, userID="10", owner="1")).status == 403
    assert not home.data.items
    assert home.remote._binding is None
    if reason == "foreign-url":
        assert "private-20" not in http.posts
    for source in home.sources:
        source.get_track.assert_not_awaited()


async def test_queue_probe_needs_complete_comparison(queue_home: Any) -> None:
    """A match on the first profile does not excuse a later inaccessible profile."""
    http = queue_home.http
    http.responses["private-20"] = web.Response(status=403)
    assert (await queue_home.send()).status == 403
    assert http.posts == ["anonymous", "invalid", "10", "private-10", "private-20"]
    assert not queue_home.data.items


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (403, b"", 403),
        (302, b"", 403),
        (429, b"", 502),
        (500, b"", 502),
        (200, b"{", 403),
        (200, b" " * 8193, 403),
        (200, b'{"MediaContainer":{"size":1,"DownloadQueue":[]}}', 403),
        (200, b'{"MediaContainer":{"size":1,"DownloadQueue":[{},{}]}}', 403),
        (
            200,
            b'{"MediaContainer":{"size":1,"DownloadQueue":[{"id":0,"id":876501,'
            b'"owner":1,"clientIdentifier":"speaker"}]}}',
            403,
        ),
    ],
)
async def test_queue_probe_failure_stops_before_profiles(
    queue_home: Any, status: int, body: bytes, expected: int, caplog: pytest.LogCaptureFixture
) -> None:
    """Never follow redirects, retry refusals or read a profile after a failed caller probe."""
    home = queue_home
    home.http.responses["10"] = web.Response(
        status=status,
        body=body,
        content_type="application/json",
        headers={"Location": "/private-url"},
    )
    assert (await home.send()).status == expected
    assert home.http.posts == ["anonymous", "invalid", "10"]
    assert not home.data.items
    assert "private-" not in caplog.text
    assert "876501" not in caplog.text


async def test_anonymous_reproduction_and_owner_playback(home: Any) -> None:
    """Reproduce #5, then verify exact source, queue owner and item history via HTTP."""
    ordinary, christmas, other = home.sources[:3]
    with pytest.raises(MediaNotFoundError) as error:
        await home.ctrl.play_media("q1", await christmas.get_track(KEY), QueueOption.REPLACE)
    assert error.value.translation_key == "media_not_available_for_user"
    for caller, source, user in [
        ("10", ordinary, "adult"),
        ("10", christmas, "adult"),
        ("20", other, "other"),
    ]:
        server = other._plex_server if caller == "20" else ordinary._plex_server
        server.fetchItem.return_value = _item(source._plex_library.key)
        response = await home.send(caller, address="untrusted.invalid", port="80")
        assert response.status == 200
        assert home.data.userid == user
        assert [
            (i.userid, i.media_item.provider, i.media_item.item_id) for i in home.data.items
        ] == [(user, source.instance_id, KEY)]
        assert get_current_user() is None
    assert len(home.calls) == 9
    home.sources[-1].get_track.assert_not_awaited()


async def test_identity_checks_use_advertised_speaker_only(home: Any) -> None:
    """All identity probes use the same MA client, independent of caller headers."""
    assert (await home.send(headers={"X-Plex-Client-Identifier": "phone"})).status == 200
    assert home.http.session.call_args.kwargs["headers"] == {
        "Accept": "application/xml",
        "X-Plex-Client-Identifier": "speaker",
        "X-Plex-Product": "Music Assistant",
    }


async def test_identity_diagnostics_exclude_request_and_response_values(
    home: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Even rejected credentials and unexpected identity XML only produce safe fields."""
    caplog.set_level(logging.INFO, logger="music_assistant.providers.plex_connect.server")
    home.http.body = b'<User id="12345678" title="private-title" authToken="xml-secret"/>'
    assert (await home.send(address="private-host", title="private-song")).status == 403
    assert (await home.send(None, "pause", {"X-Plex-Token": "header-secret"})).status == 403
    assert (await home.send("query-secret", "refreshPlayQueue")).status == 403
    assert (await home.send(None, "pause")).status == 403
    assert [m for m in caplog.messages if m.startswith("Plex identity check:")] == [
        "Plex identity check: command=playMedia credential_present=True anonymous=401 "
        "invalid=401 caller=200 xml=User[id] has_id=True has_uuid=False owner_match=unverified",
        "Plex identity check: command=pause credential_present=True anonymous=401 "
        "invalid=401 caller=401 xml=none has_id=None has_uuid=None owner_match=unverified",
        "Plex identity check: command=refreshPlayQueue credential_present=True anonymous=401 "
        "invalid=401 caller=401 xml=none has_id=None has_uuid=None owner_match=unverified",
        "Plex identity check: command=pause credential_present=False anonymous=None "
        "invalid=None caller=None xml=none has_id=None has_uuid=None owner_match=unverified",
    ]
    for marker in ("private-", "12345678", "xml-secret", "header-secret", "query-secret"):
        assert marker not in caplog.text
    assert len(home.calls) == 9


@pytest.mark.parametrize(
    ("body", "shape"),
    [
        (b"<User", "invalid"),
        (b"<MediaContainer/>", "MediaContainer"),
        (
            b'<MediaContainer accountID="private-id" accountUUID="private-uuid">'
            b'<private-tag private-attribute="private-data"><User id="10" uuid="uuid-10">'
            b"<private-child/></User></private-tag><userId>private-text</userId>"
            b"<Directory/><private-extra/></MediaContainer>",
            "MediaContainer[accountID,accountUUID](other(User[id,uuid](...)),userId,Directory,...)",
        ),
        (
            b'<User xmlns="https://private-host" id="10" uuid="uuid-10"/>',
            "other[id,uuid]",
        ),
    ],
)
async def test_unknown_identity_xml_only_logs_safe_outline(
    home: Any, caplog: pytest.LogCaptureFixture, body: bytes, shape: str
) -> None:
    """Unknown tags, attributes, namespace URIs and text cannot enter the diagnostic."""
    caplog.set_level(logging.INFO, logger="music_assistant.providers.plex_connect.server")
    home.http.body = body
    assert (await home.send()).status == 403
    [line] = [m for m in caplog.messages if m.startswith("Plex identity check:")]
    assert f"xml={shape} " in line
    assert "private-" not in caplog.text
    assert "uuid-10" not in caplog.text
    assert len(home.calls) == 3
    home.sources[0]._plex_server.fetchItem.assert_not_called()


@pytest.mark.parametrize(
    "body",
    [
        b'<MediaContainer><user id="10" uuid="uuid-10"/></MediaContainer>',
        b'<MediaContainer userID="10" userUUID="uuid-10"/>',
        b'<MediaContainer userId="10" userUuid="uuid-10"/>',
        b'<User userID="10" userUUID="uuid-10"/>',
    ],
)
async def test_pms_user_fields_require_exact_private_owner(home: Any, body: bytes) -> None:
    """A verified PMS user pair selects the right library but grants no anonymous control."""
    home.http.anonymous = home.http.invalid = 403
    home.http.body = body
    home.sources[0]._plex_server.fetchItem.return_value = _item(2)
    assert (await home.send()).status == 200
    assert home.data.userid == "adult"
    assert home.data.items[0].media_item.provider == "plex--christmas"
    binding = home.remote._binding
    assert (await home.send(None, "stop")).status == 403
    assert home.remote._binding is binding
    assert len(home.calls) == 3


async def test_followup_probe_is_not_authorization(
    home: Any, aiohttp_server: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Check independent cookie and connection signals over real Companion HTTP."""
    caplog.set_level(logging.INFO, logger="music_assistant.providers.plex_connect.server")
    server = await aiohttp_server(home.remote.app, access_log=None)
    poll = server.make_url("/player/timeline/poll")
    start = server.make_url("/player/playback/playMedia")
    params = {"key": KEY, "machineIdentifier": "home", "token": "10", "containerKey": QUEUE}
    home.ctrl.mass.players.get_player.return_value.group_volume = 40
    async with ClientSession() as client, ClientSession() as other:
        with patch.object(PlayQueue, "get", return_value=_queue(_item(1))):
            async with client.get(start, params=params) as result:
                assert result.status == 200
                [cookie] = result.cookies.values()
                assert cookie["path"] == "/player/"
                assert cookie["max-age"] == "120"
                assert cookie["httponly"]
                assert cookie["samesite"] == "Strict"
                await result.read()
        home.data.queue.current_index = 0
        home.data.queue.current_item = home.data.items[0]
        headers = {"Cookie": f"{cookie.key}={cookie.value}", "Authorization": "private-marker"}
        for _ in range(2):
            async with client.get(poll, headers=headers) as result:
                assert result.status == 200
                assert KEY not in await result.text()
                assert "playQueueID=" not in await result.text()
        async with client.get(server.make_url("/player/playback/pause"), headers=headers) as result:
            assert result.status == 403
        async with other.get(poll, headers=headers) as result:
            assert KEY not in await result.text()
        async with other.get(poll, params={"token": "10"}) as result:
            assert KEY in await result.text()
    assert [m for m in caplog.messages if m.startswith("Plex follow-up:")] == [
        "Plex follow-up: command=poll cookie_returned=True same_connection=True "
        "authorization_header=True",
        "Plex follow-up: command=pause cookie_returned=True same_connection=True "
        "authorization_header=True",
        "Plex follow-up: command=poll cookie_returned=True same_connection=False "
        "authorization_header=True",
        "Plex follow-up: command=poll cookie_returned=False same_connection=False "
        "authorization_header=False",
    ]
    assert cookie.value not in caplog.text
    assert "private-marker" not in caplog.text


async def test_followup_probe_is_temporary_and_scoped(
    home: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Rotate only on successful handoff and stop sampling on expiry or shutdown."""
    caplog.set_level(logging.INFO, logger="music_assistant.providers.plex_connect.server")
    assert not (await home.send(None)).cookies
    with patch("music_assistant.providers.plex_connect.server.time") as clock:
        clock.monotonic.return_value = 0
        [first] = (await home.send()).cookies.values()
        headers = {"Cookie": f"{first.key}={first.value}"}
        assert not (await home.send("invalid")).cookies
        assert (await home.send(None, "stop", headers)).status == 403
        [second] = (await home.send("20")).cookies.values()
        assert second.value != first.value
        assert (await home.send(None, "stop", headers)).status == 403
        clock.monotonic.return_value = 120
        assert (await home.send(None, "pause", headers)).status == 403
        assert (await home.send()).cookies
        await home.remote.stop()
        assert (await home.send(None, "play", headers)).status == 403
    lines = [m for m in caplog.messages if m.startswith("Plex follow-up:")]
    assert len(lines) == 2
    assert "command=stop cookie_returned=True" in lines[0]
    assert "command=stop cookie_returned=False" in lines[1]


async def test_identity_diagnostics_limit_logs_without_skipping_verification(
    home: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Repeated polls are quiet but still checked, including when the account changes."""
    caplog.set_level(logging.INFO, logger="music_assistant.providers.plex_connect.server")
    assert (await home.send()).status == 200
    home.ctrl.mass.players.get_player.return_value.group_volume = 40
    with patch("music_assistant.providers.plex_connect.server.time") as clock:
        for now, profile in [(0, "10"), (1, "10"), (2, "40"), (30, "10"), (31, "10")]:
            clock.monotonic.return_value = now
            request = make_mocked_request("GET", f"/player/timeline/poll?token={profile}")
            assert (await home.remote.handle_poll(request)).status == 200
    lines = [m for m in caplog.messages if m.startswith("Plex identity check:")]
    assert len(lines) == 4
    assert "command=playMedia" in lines[0]
    assert all("command=poll" in line for line in lines[1:])
    assert lines[1].endswith("has_id=True has_uuid=True owner_match=matched")
    assert lines[2].endswith("owner_match=no-unique-owner")
    assert lines[3] == lines[1]
    assert len(home.calls) == 18
    home.remote._identity_logs_left = 0
    assert (await home.send(None, "pause")).status == 403
    assert [m for m in caplog.messages if m.startswith("Plex identity check:")] == lines


@pytest.mark.parametrize("caller", [None, "invalid", "40", "30"])
async def test_identity_cannot_be_claimed_by_request_fields(home: Any, caller: str | None) -> None:
    """Even a valid child's account cannot relabel an adult section with a rating key."""
    home.sources[3]._plex_server.fetchItem.return_value = _item(2)
    with user_auth_context(home.users["adult"]):
        response = await home.send(
            caller,
            headers={"X-Plex-Username": "adult", "X-Plex-Client-Identifier": "speaker"},
            librarySectionID="3",
            userID="10",
        )
        assert get_current_user() is home.users["adult"]
    assert response.status == 403
    assert not home.data.items
    for source in home.sources:
        source.get_track.assert_not_awaited()


@pytest.mark.parametrize(
    "reason", ["lan", "disabled", "player", "uuid", "profile", "owner", "duplicate"]
)
async def test_unverifiable_or_ambiguous_bindings_fail_closed(home: Any, reason: str) -> None:
    """Permissions, PMS authentication and unambiguous section ownership are all required."""
    if reason == "lan":
        home.http.anonymous = 200
    elif reason == "disabled":
        home.users["adult"].enabled = False
    elif reason == "player":
        home.users["adult"].player_filter = ["elsewhere"]
    elif reason == "uuid":
        home.sources[0]._myplex_account.uuid = "unexpected"
    elif reason == "profile":
        home.sources[0].get_setup_value = lambda _key: "999"
    elif reason == "owner":
        home.records["plex--christmas"].owner = "other"
        set_music_source_access(home.ctrl.mass, home.records)
    else:
        home.sources[1]._plex_library.key = 1
    assert (await home.send()).status == 403
    assert not home.data.items


async def test_server_key_and_section_must_match(home: Any) -> None:
    """A server ID, path, or rating mismatch must not select another provider."""
    assert (await home.send(machineIdentifier="away")).status == 403
    assert not home.calls
    assert (await home.send(key="https://untrusted.invalid/library/metadata/43")).status == 403
    home.sources[0]._plex_server.fetchItem.return_value = _item(1, 42)
    assert (await home.send()).status == 403
    home.sources[0]._plex_server.fetchItem.return_value = _item(7)
    assert (await home.send()).status == 403
    assert not home.data.items


async def test_shared_anonymous_play_stays_in_its_section(
    home: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """The shared provider's server account cannot open its other private sections."""
    caplog.set_level(logging.INFO, logger="music_assistant.providers.plex_connect.server")
    home.records["plex--ordinary"].sharing = ProviderSharing.EVERYONE
    set_music_source_access(home.ctrl.mass, home.records)
    response = await home.send(None)
    assert response.status == 200
    assert not response.cookies
    assert home.data.userid is None
    home.sources[0]._plex_server.fetchItem.return_value = _item(2)
    assert (await home.send(None)).status == 403
    assert not home.calls


@pytest.mark.parametrize("anonymous", [200, 404])
async def test_shared_legacy_pms_never_elevates_the_caller(home: Any, anonymous: int) -> None:
    """A PMS lacking reliable identity can serve only the configured public library."""
    home.http.anonymous = anonymous
    home.records["plex--ordinary"].sharing = ProviderSharing.EVERYONE
    set_music_source_access(home.ctrl.mass, home.records)
    assert (await home.send()).status == 200
    assert home.data.userid is None
    assert home.remote._binding.sources == (home.sources[0],)
    home.sources[0]._plex_server.fetchItem.return_value = _item(2)
    assert (await home.send()).status == 403
    home.sources[1].get_track.assert_not_awaited()


async def test_shared_reconnect_and_refresh_validate_section(home: Any) -> None:
    """Only mirror exact public mappings, and allow a public queue to be refreshed."""
    home.records["plex--ordinary"].sharing = ProviderSharing.EVERYONE
    set_music_source_access(home.ctrl.mass, home.records)
    assert (await home.send(None)).status == 200
    await home.remote.stop()
    server = home.sources[0]._plex_server
    server.fetchItem.return_value = _item(2)
    with patch.object(PlayQueue, "create", return_value=_queue(_item(1))) as create:
        await home.remote._sync_initial_queue_to_plex()
        create.assert_not_called()
        server.fetchItem.return_value = _item(1)
        await home.remote._sync_initial_queue_to_plex()
        create.assert_called_once()
    with patch.object(PlayQueue, "get", return_value=_queue(_item(1), _item(1, 44))):
        assert (await home.send(None, "refreshPlayQueue", playQueueID="5")).status == 200
    assert [item.userid for item in home.data.items] == [None, None]


@pytest.mark.parametrize("home", ["user", "queue", "queue404"], indirect=True)
@pytest.mark.parametrize("kind", ["album", "playlist", "create", "queue"])
async def test_container_and_deferred_append_use_each_section(home: Any, kind: str) -> None:
    """A shuffled queue spanning ordinary and Christmas sections stays in Plex order."""
    queue = _queue(_item(2), _item(1, 44), shuffled=True)
    item = _item(1, 12, "album" if kind == "album" else "playlist")
    home.sources[0]._plex_server.fetchItem.return_value = item
    with (
        patch.object(PlayQueue, "create", return_value=queue),
        patch.object(PlayQueue, "get", return_value=queue),
    ):
        if kind == "create":
            response = await home.send(command="createPlayQueue", uri=item.key, source="home")
        elif kind == "queue":
            response = await home.send(containerKey=QUEUE)
        else:
            response = await home.send(key=item.key, shuffle="1")
        assert response.status == 200
        await asyncio.gather(*home.pending)
    assert [(i.userid, i.media_item.provider) for i in home.data.items] == [
        ("adult", "plex--christmas"),
        ("adult", "plex--ordinary"),
    ]
    assert home.remote.play_queue_item_ids == {0: 143, 1: 144}
    assert home.remote._collect_synced_keys("q1") == [KEY, "/library/metadata/44"]
    assert home.data.queue.shuffle_enabled
    assert get_current_user() is None


async def test_denial_never_retries_or_leaks_request(
    home: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Only a missing queue may use the independent single-track fallback."""
    home.ctrl.play_media = AsyncMock(
        side_effect=MediaNotFoundError("private", translation_key="media_not_available_for_user")
    )
    with patch.object(PlayQueue, "get", return_value=_queue(_item(2))):
        assert (await home.send(containerKey=QUEUE)).status == 403
    home.ctrl.play_media.assert_awaited_once()
    assert home.remote.play_queue_id is None
    with patch.object(PlayQueue, "get", side_effect=Unauthorized("sensitive-marker")):
        assert (await home.send(containerKey=QUEUE)).status == 403
    home.sources[0]._plex_server.fetchItem.assert_not_called()
    assert "sensitive-marker" not in caplog.text
    assert "sensitive-marker" not in (await home.send("sensitive-marker")).text
    assert "sensitive-marker" not in caplog.text


@pytest.mark.parametrize("profile", [None, "10"])
async def test_only_verified_handoffs_may_claim_queues(home: Any, profile: str | None) -> None:
    """A public library does not grant the right to take control of its owner's PMS queue."""
    home.records["plex--ordinary"].sharing = ProviderSharing.EVERYONE
    set_music_source_access(home.ctrl.mass, home.records)
    with patch.object(PlayQueue, "get", return_value=_queue(_item(1))) as fetch:
        assert (await home.send(profile, containerKey=QUEUE)).status == 200
        assert fetch.call_args.kwargs["own"] is (profile is not None)
        assert (await home.send(profile, "refreshPlayQueue", playQueueID="5")).status == 200
        assert fetch.call_args.kwargs["own"] is False


@pytest.mark.parametrize("total", [None, 1, 0])
async def test_empty_window_requires_confirmed_empty_queue(home: Any, total: int | None) -> None:
    """An omitted or inaccessible selection is not an empty play queue."""
    queue = _queue(_item(1))
    queue.items.clear()
    queue.playQueueTotalCount = total
    with patch.object(PlayQueue, "get", return_value=queue):
        assert (await home.send(containerKey=QUEUE)).status == (200 if total == 0 else 403)
    assert len(home.data.items) == int(total == 0)


@pytest.mark.parametrize("home", ["user", "queue", "queue404"], indirect=True)
async def test_missing_queue_fallback_and_transport_failure(home: Any) -> None:
    """A missing queue can fall back once, but a network failure is not an access error."""
    home.sources[0]._plex_server.fetchItem.return_value = _item(2)
    with patch.object(PlayQueue, "get", side_effect=NotFound("missing")):
        assert (await home.send(containerKey=QUEUE)).status == 200
    assert home.data.items[0].media_item.provider == "plex--christmas"
    assert home.data.userid == "adult"
    home.http.anonymous = 503
    assert (await home.send()).status == 502
    home.sources[0]._plex_server.fetchItem.assert_called_once_with(KEY)


@pytest.mark.parametrize(("status", "expected"), [(403, 403), (429, 502), (503, 502)])
async def test_plexapi_failure_is_distinguished_without_retry(
    home: Any, status: int, expected: int, caplog: pytest.LogCaptureFixture
) -> None:
    """PlexAPI reports both access and availability failures as BadRequest."""
    source = home.sources[0]
    source.get_track.side_effect = BadRequest(f"({status}) sensitive-marker")
    with patch.object(PlayQueue, "get", return_value=_queue(_item(1))):
        response = await home.send(containerKey=QUEUE)
    assert response.status == expected
    assert "sensitive-marker" not in response.text
    assert "sensitive-marker" not in caplog.text
    source.get_track.assert_awaited_once()
    source._plex_server.fetchItem.assert_not_called()
    assert not home.data.items


async def test_append_denial_cancels_other_lookups(home: Any) -> None:
    """A refused continuation must not leave other track requests behind."""
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def resolve(key: str) -> None:
        if key.endswith("/44"):
            await started.wait()
            raise Unauthorized("refused")
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    home.sources[0].get_track.side_effect = resolve
    queue = _queue(_item(2), _item(1, 44), _item(1, 45))
    with patch.object(PlayQueue, "get", return_value=queue):
        assert (await home.send(containerKey=QUEUE)).status == 200
        await asyncio.wait_for(asyncio.gather(*home.pending), 2)
    assert cancelled.is_set()
    assert len(home.data.items) == 1
    assert home.remote.play_queue_item_ids == {0: 143}


@pytest.mark.parametrize("home", ["user", "queue", "queue404"], indirect=True)
async def test_refresh_is_reauthenticated_and_paged(home: Any) -> None:
    """A queue id alone grants no continuation or replacement rights."""
    with patch.object(PlayQueue, "get", return_value=_queue(_item(2))):
        assert (await home.send(containerKey=QUEUE)).status == 200
    first = _queue(_item(2))
    first.playQueueTotalCount = 2
    with patch.object(PlayQueue, "get", side_effect=[first, _queue(_item(1, 44))]) as fetch:
        for caller in (None, "20", "30"):
            assert (await home.send(caller, "refreshPlayQueue", playQueueID="5")).status == 403
        fetch.assert_not_called()
        assert (await home.send("10", "refreshPlayQueue", playQueueID="5")).status == 200
        assert fetch.call_count == 2
        assert fetch.call_args_list[0].args[0] is fetch.call_args_list[1].args[0]
    assert [i.userid for i in home.data.items] == ["adult", "adult"]
    assert home.data.userid == "adult"


async def test_create_preserves_selected_track_and_offset(home: Any) -> None:
    """Ask PMS for the selected track, and reject a different returned selection."""
    album, first, selected = _item(2, 12, "album"), _item(2), _item(2, 44)
    home.sources[0]._plex_server.fetchItem.side_effect = [album, selected, album, selected]
    home.remote._seek_to_offset_after_playback = AsyncMock()
    params = {
        "uri": f"server://home/com.plexapp.plugins.library{album.key}",
        "key": selected.key,
        "offset": "8000",
    }
    queue = _queue(first, selected)
    with patch.object(PlayQueue, "create", return_value=queue) as create:
        assert (await home.send(command="createPlayQueue", **params)).status == 403
        assert not home.data.items
        queue.playQueueSelectedItemID = selected.playQueueItemID
        queue.playQueueSelectedItemOffset = 1
        assert (await home.send(command="createPlayQueue", **params)).status == 200
        await asyncio.gather(*home.pending)
    assert create.call_args.kwargs["startItem"] is selected
    home.remote._seek_to_offset_after_playback.assert_awaited_once_with("q1", 8000)
    assert [item.media_item.item_id for item in home.data.items] == [selected.key, first.key]
    assert home.remote.play_queue_item_ids == {0: 144, 1: 143}


@pytest.mark.parametrize("change", ["selection", "version", "section"])
async def test_created_queue_must_match_expanded_window(home: Any, change: str) -> None:
    """Expanding a partial create response must not substitute a different selection."""
    home.sources[0]._plex_server.fetchItem.return_value = _item(1, 12, "album")
    created = _queue(_item(3 if change == "section" else 1))
    created.playQueueTotalCount = 2
    expanded = _queue(_item(1), _item(1, 44))
    if change == "selection":
        expanded.playQueueSelectedItemID = 144
    if change == "version":
        expanded.playQueueVersion += 1
    with (
        patch.object(PlayQueue, "create", return_value=created),
        patch.object(PlayQueue, "get", return_value=expanded),
    ):
        assert (await home.send(key="/library/metadata/12")).status == 403
    assert not home.data.items


async def test_private_create_requires_server_identity(home: Any) -> None:
    """A rating key alone cannot identify the requested PMS."""
    assert (await home.send(command="createPlayQueue", uri=KEY)).status == 403
    assert (await home.send(machineIdentifier="")).status == 403
    home.sources[0]._plex_server.fetchItem.assert_not_called()


@pytest.mark.parametrize("missing", [True, False])
async def test_full_refresh_starts_at_selection_or_fails(home: Any, missing: bool) -> None:
    """Do not replace the queue with a different edition when the selected track is gone."""
    with patch.object(PlayQueue, "get", return_value=_queue(_item(1))):
        assert (await home.send(containerKey=QUEUE)).status == 200
    home.data.queue.current_index = None
    queue = _queue(_item(1), _item(2, 44), _item(1, 45))
    queue.playQueueSelectedItemID = 144
    queue.playQueueSelectedItemOffset = 1
    queue.playQueueVersion = 3
    if missing:
        home.sources[1].get_track.side_effect = MediaNotFoundError("missing")
    with patch.object(PlayQueue, "get", return_value=queue):
        response = await home.send(command="refreshPlayQueue", playQueueID="5")
    assert response.status == (404 if missing else 200)
    assert home.remote.play_queue_version == (2 if missing else 3)
    ids = [143] if missing else [144, 145, 143]
    assert home.remote.play_queue_item_ids == dict(enumerate(ids))
    assert [i.media_item.item_id for i in home.data.items] == [
        f"/library/metadata/{item_id - 100}" for item_id in ids
    ]


async def test_refresh_removes_empty_tail(home: Any) -> None:
    """A successful refresh to just the playing track must not resurrect the old tail."""
    with patch.object(PlayQueue, "get", return_value=_queue(_item(2), _item(1, 44))):
        assert (await home.send(containerKey=QUEUE)).status == 200
        await asyncio.gather(*home.pending)
    first = home.data.items[0]
    home.data.queue.current_index = 0
    home.data.queue.current_item = first
    with patch.object(PlayQueue, "get", return_value=_queue(_item(2))):
        assert (await home.send(command="refreshPlayQueue", playQueueID="5")).status == 200
    assert home.data.items == [first]
    assert home.data.userid == "adult"
    assert home.remote.play_queue_item_ids == {0: 143}


async def test_inflight_append_cannot_cross_request_generations(home: Any) -> None:
    """A slow append loses its rights on a second adult's successful REPLACE."""
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow(key: str) -> Any:
        entered.set()
        await release.wait()
        assert get_current_user() is home.users["adult"]
        return _track(key, "plex--ordinary", "plex--ordinary")

    home.sources[0].get_track.side_effect = slow
    with patch.object(PlayQueue, "get", return_value=_queue(_item(2), _item(1, 44))):
        assert (await home.send(containerKey=QUEUE)).status == 200
        await asyncio.wait_for(entered.wait(), 2)
        try:
            assert (await home.send("20")).status == 200
        finally:
            release.set()
            await asyncio.gather(*home.pending)
    assert home.data.userid == "other"
    assert [i.media_item.provider for i in home.data.items] == ["plex--second"]
    assert not home.remote.play_queue_item_ids
    assert get_current_user() is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("invalid", 200),
        ("anonymous", 302),
        ("status", 307),
        ("body", b"<User"),
        ("body", b'<User id="10"/>'),
        ("body", b'<MediaContainer><User id="10" uuid="uuid-10"/><User/></MediaContainer>'),
        ("body", b'<MediaContainer id="10" uuid="uuid-10"/>'),
        ("body", b'<MediaContainer userID="10" userUUID="uuid-20"/>'),
        ("body", b'<MediaContainer userID="10" userUUID="uuid-10"><Directory/></MediaContainer>'),
        ("body", b'<MediaContainer userID="20"><User id="10" uuid="uuid-10"/></MediaContainer>'),
        ("body", b'<User id="10" uuid="uuid-10" userID="20" userUUID="uuid-20"/>'),
        ("body", b'<User id="10" uuid="uuid-10"><User id="20" uuid="uuid-20"/></User>'),
        ("body", b'<User userID="10" uuid="uuid-10"/>'),
        ("body", b'<User userID="10" userUUID=""/>'),
        ("body", b'<Account id="10" uuid="uuid-10"/>'),
    ],
)
async def test_ambiguous_pms_responses_are_denied(home: Any, field: str, value: Any) -> None:
    """Accept neither LAN fallback, redirects nor malformed or ambiguous identities."""
    setattr(home.http, field, value)
    assert (await home.send()).status == 403
    home.sources[0]._plex_server.fetchItem.assert_not_called()


async def test_mixed_sections_rejected_before_start(home: Any) -> None:
    """An inaccessible continuation must not start even the allowed first track."""
    first = _queue(_item(1))
    first.playQueueTotalCount = 2
    with patch.object(PlayQueue, "get", side_effect=[first, _queue(_item(3, 44))]):
        assert (await home.send(containerKey=QUEUE)).status == 403
    assert not home.pending
    assert not home.data.items
    home.sources[0].get_track.assert_not_awaited()


@pytest.mark.parametrize("reason", ["hidden", "absent", "metadata", "key", "foreign", "page"])
async def test_queue_cannot_substitute_another_selection(home: Any, reason: str) -> None:
    """Only an initial missing queue can fall back, never an inaccessible selection."""
    queue = _queue(_item(1))
    responses = [queue]
    if reason == "hidden":
        queue.playQueueSelectedItemID = None
    elif reason == "absent":
        queue.playQueueSelectedItemID = 999
    elif reason == "metadata":
        queue.playQueueSelectedMetadataItemID = 44
    elif reason == "foreign":
        queue.playQueueSourceURI = f"server://away/com.plexapp.plugins.library{KEY}"
    elif reason == "page":
        queue.playQueueTotalCount = 2
        responses.append(NotFound("lost continuation"))
    with patch.object(PlayQueue, "get", side_effect=responses):
        key = "/library/metadata/44" if reason == "key" else KEY
        assert (await home.send(key=key, containerKey=QUEUE)).status == 403
    assert not home.data.items
    home.sources[0]._plex_server.fetchItem.assert_not_called()


async def test_legacy_playlist_key_matches_the_queue_origin(home: Any) -> None:
    """Legacy clients can submit the original container alongside the queue ID."""
    playlist = _item(1, 12, "playlist")
    home.sources[0]._plex_server.fetchItem.return_value = playlist
    with patch.object(PlayQueue, "get", return_value=_queue(_item(2))):
        assert (await home.send(key=playlist.key, containerKey=QUEUE)).status == 200
    assert home.data.items[0].media_item.provider == "plex--christmas"


async def test_permission_revoked_during_append(home: Any) -> None:
    """Recheck owner and permissions after resolving the last background track."""

    async def revoke(key: str) -> Any:
        home.users["adult"].enabled = False
        return _track(key, "plex--ordinary", "plex--ordinary")

    home.sources[0].get_track.side_effect = revoke
    with patch.object(PlayQueue, "get", return_value=_queue(_item(2), _item(1, 44))):
        assert (await home.send(containerKey=QUEUE)).status == 200
        await asyncio.gather(*home.pending)
    assert len(home.data.items) == 1
    assert home.remote.play_queue_item_ids == {0: 143}
    assert (await home.send(command="skipNext")).status == 403


@pytest.mark.parametrize("home", ["user", "queue", "queue404"], indirect=True)
async def test_private_timeline_and_reporting_are_scoped(home: Any) -> None:
    """Do not publish queue IDs to other listeners or unrelated Plex reporters."""
    with patch.object(PlayQueue, "get", return_value=_queue(_item(2))):
        assert (await home.send(containerKey=QUEUE)).status == 200
    home.data.queue.current_index = 0
    home.data.queue.current_item = home.data.items[0]
    home.ctrl.mass.players.get_player.return_value.group_volume = 40
    callbacks = [
        source.playback_reporter.add_play_queue.call_args.args[1] for source in home.sources[:2]
    ]
    assert callbacks[0](KEY) is None
    assert callbacks[1]("/library/metadata/44") is None
    assert callbacks[1](KEY) == (
        "speaker",
        {"containerKey": "/playQueues/5", "playQueueItemID": "143"},
    )
    for suffix in ("", "?token=20", "?token=10"):
        request = make_mocked_request("GET", f"/player/timeline/poll{suffix}")
        result = await home.remote.handle_poll(request)
        assert ("playQueueID=" in result.text) == (suffix == "?token=10")
        assert (KEY in result.text) == (suffix == "?token=10")
    assert KEY not in await home.remote._build_timeline_xml()
    assert (await home.send("20")).status == 200
    assert callbacks[1](KEY) is None
    home.sources[1].playback_reporter.add_play_queue.return_value.assert_called_once()


@pytest.mark.parametrize("home", ["user", "queue", "queue404"], indirect=True)
async def test_reconnect_does_not_inherit_the_last_listener(home: Any) -> None:
    """Only a fresh verified selection can bind a restarted private listener."""
    with patch.object(PlayQueue, "get", return_value=_queue(_item(1))):
        assert (await home.send(containerKey=QUEUE)).status == 200
    await home.remote.stop()
    with patch.object(PlayQueue, "create") as create:
        await home.remote._sync_initial_queue_to_plex()
        create.assert_not_called()
    assert home.remote.play_queue_id is None
    assert (await home.send(None, "play")).status == 403
    assert (await home.send("20", "play")).status == 403
    assert (await home.send("20")).status == 200
    assert home.data.userid == "other"


@pytest.mark.parametrize("home", ["user", "queue", "queue404"], indirect=True)
async def test_overlapping_commands_restore_context(home: Any) -> None:
    """Serialize competing REPLACE commands without losing either request's identity."""
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow(key: str) -> Any:
        entered.set()
        await release.wait()
        assert get_current_user() is home.users["adult"]
        return _track(key, "plex--ordinary", "plex--ordinary")

    home.sources[0].get_track.side_effect = slow
    first = asyncio.create_task(home.send())
    await asyncio.wait_for(entered.wait(), 2)
    second = asyncio.create_task(home.send("20"))
    await asyncio.sleep(0)
    release.set()
    assert [r.status for r in await asyncio.gather(first, second)] == [200, 200]
    assert home.data.userid == "other"
    assert [i.userid for i in home.data.items] == ["other"]
    assert get_current_user() is None


async def test_ignored_replace_cannot_take_over_existing_queue(home: Any) -> None:
    """MA can ignore a play command during an announcement without raising."""
    assert (await home.send()).status == 200
    previous = home.remote._binding
    home.ctrl.play_media = AsyncMock()
    with patch.object(PlayQueue, "get", return_value=_queue(_item(1))):
        for caller in ("10", "20"):
            assert (await home.send(caller, containerKey=QUEUE)).status == 403
    assert home.remote._binding is previous
    assert home.remote.play_queue_id is None
    assert home.data.userid == "adult"


@pytest.mark.parametrize("home", ["user", "queue", "queue404"], indirect=True)
async def test_control_rechecks_user_and_queue_generation(home: Any) -> None:
    """An authenticated pause works only while the same queue is still bound."""
    assert (await home.send()).status == 200
    callers = []

    async def pause(player_id: str) -> None:
        assert player_id == "q1"
        callers.append(get_current_user())

    home.ctrl.mass.players.cmd_pause = pause
    assert (await home.send(None, "pause")).status == 403
    assert (await home.send("20", "pause")).status == 403
    assert (await home.send(None, "pause", headers={"X-Plex-Token": "10"})).status == 200
    with user_auth_context(home.users["adult"]):
        await home.ctrl.play_media("q1", await home.sources[0].get_track(KEY), QueueOption.REPLACE)
    assert (await home.send("10", "pause")).status == 403
    assert callers == [home.users["adult"]]
    assert get_current_user() is None
    with patch.object(PlayQueue, "create") as create:
        await home.remote._sync_ma_queue_to_plex()
        create.assert_not_called()
    assert home.remote._binding is None


@pytest.mark.parametrize("change", ["none", "revoked", "replaced", "edition"])
async def test_reverse_sync_is_bound_to_the_verified_account(home: Any, change: str) -> None:
    """Use the second adult's client and discard a stale or mismatched PMS response."""
    assert (await home.send("20")).status == 200
    source = home.sources[2]
    with user_auth_context(home.users["other"]):
        await home.ctrl.play_media(
            "q1", await source.get_track("/library/metadata/44"), QueueOption.ADD
        )
    source._plex_server.fetchItem.side_effect = lambda key: _item(1, int(key.rsplit("/", 1)[1]))
    entered, release = asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()

    def create(*_args: Any, **_kwargs: Any) -> Any:
        loop.call_soon_threadsafe(entered.set)
        asyncio.run_coroutine_threadsafe(release.wait(), loop).result(timeout=4)
        return _queue(_item(1), _item(1, 45 if change == "edition" else 44))

    with patch.object(PlayQueue, "create", side_effect=create) as post:
        sync = asyncio.create_task(home.remote._sync_ma_queue_to_plex())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            if change == "revoked":
                home.users["other"].enabled = False
            elif change == "replaced":
                with user_auth_context(home.users["adult"]):
                    await home.ctrl.play_media(
                        "q1", await home.sources[0].get_track(KEY), QueueOption.REPLACE
                    )
        finally:
            release.set()
            await sync
        assert post.call_args.args[0]._server is source._plex_server
    home.sources[0]._plex_server.fetchItem.assert_not_called()
    if change == "none":
        assert home.remote.play_queue_id == "5"
        assert home.remote.play_queue_item_ids == {0: 143, 1: 144}
    else:
        assert home.remote.play_queue_id is None
        assert not home.remote.play_queue_item_ids


@pytest.mark.parametrize("offset", [1, 251])
async def test_real_plexapi_queue_parsing_and_selected_section(home: Any, offset: int) -> None:
    """Pass PMS XML through PlexAPI rather than substituting a PlayQueue object."""
    root = Element(
        "MediaContainer",
        playQueueID="5",
        playQueueVersion="2",
        playQueueTotalCount="2",
        playQueueSelectedItemID="144",
        playQueueSelectedItemOffset=str(offset),
        size="2",
    )
    for section, rating in ((1, 43), (2, 44)):
        SubElement(
            root,
            "Track",
            title=f"Track {rating}",
            type="track",
            librarySectionID=str(section),
            ratingKey=str(rating),
            key=f"/library/metadata/{rating}",
            playQueueItemID=str(rating + 100),
        )
    if offset > 1:
        root.set("playQueueTotalCount", "252")
        continuation = Element("MediaContainer", root.attrib)
        continuation.set("size", "0")
        home.sources[0]._plex_server.query.side_effect = [root, continuation]
    else:
        home.sources[0]._plex_server.query.return_value = root
    response = await home.send(key="/library/metadata/44", containerKey=QUEUE)
    assert response.status == 200
    await asyncio.gather(*home.pending)
    assert home.sources[0]._plex_server.query.call_count == (2 if offset > 1 else 1)
    assert [item.media_item.provider for item in home.data.items] == [
        "plex--christmas",
        "plex--ordinary",
    ]
    assert home.remote.play_queue_item_ids == {0: 144, 1: 143}
