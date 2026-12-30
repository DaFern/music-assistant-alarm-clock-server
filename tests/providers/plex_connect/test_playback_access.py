"""Companion HTTP routes with synthetic PMS responses and MA's real queue access policy."""

from __future__ import annotations

import asyncio
import logging
import time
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
from music_assistant_models.enums import (
    EventType,
    PlaybackState,
    PlayerType,
    ProviderSharing,
    QueueOption,
)
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.streamdetails import StreamDetails
from plexapi.exceptions import BadRequest, NotFound, Unauthorized
from plexapi.playqueue import PlayQueue

from music_assistant.controllers.player_queues.helpers import build_queue_item
from music_assistant.controllers.webserver.auth import AuthenticationManager
from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_current_user,
    user_auth_context,
)
from music_assistant.helpers.family_mode import FAMILY_MODE
from music_assistant.providers.plex.helpers import LIBRARY_TYPE_MUSIC
from music_assistant.providers.plex.playback_reporter import PlexPlaybackReporter
from music_assistant.providers.plex_connect import PlexConnectProvider, access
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


def _playing(home: Any) -> None:
    """Supply the device state normally reported after a successful handoff."""
    home.remote.player.configure_mock(
        available=True,
        enabled=True,
        private=False,
        hide_in_ui=False,
        session_only=False,
        synced_to=None,
        active_group=None,
        static_group_members=[],
        group_members=[],
        active_source="q1",
        group_volume=40,
        playback_state=PlaybackState.PLAYING,
    )
    home.data.session_id = home.data.items[0].queue_item_id
    queue = home.data.queue
    queue.current_index = 0
    queue.current_item = item = home.data.items[0]
    queue.state = PlaybackState.PLAYING
    queue.elapsed_time_last_updated = time.time()
    item.streamdetails = _playing_details(home, item, 0)


def _playing_details(home: Any, item: Any, position: int) -> StreamDetails:
    """Match the Plex provider's stream and its already-loaded PMS track."""
    track = item.media_item
    source = home.ctrl.mass.get_provider(track.provider)
    return StreamDetails(
        provider=track.provider,
        item_id=track.item_id,
        data=_item(source._plex_library.key, int(track.item_id.rsplit("/", 1)[1])),
        audio_format=Mock(),
        allow_seek=True,
        seek_position=position,
    )


@pytest.fixture
async def shared(home: Any) -> Any:
    """Start an authenticated three-track queue spanning two allowed Plex sections."""
    home.remote.sharing_enabled = lambda target: target == "q1"
    home.ctrl.play_index.side_effect = lambda *_args: _playing(home)
    with patch.object(PlayQueue, "get", return_value=_queue(_item(1), _item(2, 44), _item(1, 45))):
        assert (await home.send(containerKey=QUEUE)).status == 200
        await asyncio.gather(*home.pending)
    assert len(home.data.items) == 3
    home.ctrl.pause = AsyncMock()
    home.ctrl.stop = AsyncMock()
    home.ctrl.mass.players.play_media = AsyncMock()

    async def prepare(item: Any, **_kwargs: Any) -> Any:
        assert get_current_user() is None
        item.streamdetails.buffer = Mock(has_error=False, clear=AsyncMock())
        return item.streamdetails.buffer

    home.ctrl.mass.streams.audio.get_audio_buffer = AsyncMock(side_effect=prepare)
    home.ctrl.player_media_from_queue_item = AsyncMock()
    home.ctrl.resume = AsyncMock()
    home.ctrl._load_start_item = AsyncMock(side_effect=AssertionError("must not advance"))
    home.remote.player.resolve_output_protocol.return_value.play = AsyncMock()

    async def load(item: Any, **kwargs: Any) -> None:
        assert get_current_user() is None
        assert not kwargs.get("is_start")
        assert kwargs["exact_source"] == (item.media_item.provider, item.media_item.item_id)
        item.streamdetails = _playing_details(home, item, kwargs["seek_position"])

    home.ctrl._load_item = AsyncMock(side_effect=load)
    return home


async def _poll(home: Any, query: str = "commandID=12", headers: Any = None) -> str:
    request = make_mocked_request("GET", f"/player/timeline/poll?{query}", headers=headers or {})
    response = await home.remote.handle_poll(request)
    assert response.status == 200
    return str(response.text)


async def test_shared_poll_supplies_companion_queue_locally(
    shared: Any, aiohttp_server: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """A new connection gets the queue reference; callbacks and strict listeners do not."""
    caplog.set_level(logging.DEBUG, logger="music_assistant.providers.plex_connect.server")
    shared.data.items[0].media_item.name = "Private <A&B>"
    server = await aiohttp_server(shared.remote.app, access_log=None)
    async with ClientSession() as client:
        async with client.get(
            server.make_url("/player/timeline/poll?commandID=7&wait=1&includeMetadata=1")
        ) as result:
            assert result.status == 200
            assert result.headers["Cache-Control"] == "no-store"
            xml = await result.text()
        async with client.get(server.make_url("/player/playback/pause?commandID=8")) as result:
            assert result.status == 200
    assert 'commandID="7"' in xml
    assert 'ratingKey="43"' in xml
    assert 'title="Private &lt;A&amp;B&gt;"' in xml
    assert 'duration="180000"' in xml
    assert 'state="playing"' in xml
    assert "skipNext" in xml
    assert "skipPrevious" not in xml
    assert f'key="{KEY}"' in xml
    assert 'playQueueID="5"' in xml
    assert 'playQueueVersion="2"' in xml
    assert 'playQueueItemID="143"' in xml
    assert 'containerKey="/playQueues/5"' in xml
    assert 'address="configured.invalid"' in xml
    assert 'protocol="https"' in xml
    assert 'port="443"' in xml
    for text in ("private-", "plex--", "adult", 'ratingKey="44"'):
        assert text not in xml
    assert "shared control" in caplog.text
    assert "Private <A&B>" not in caplog.text
    assert "ratingKey" not in await shared.remote._build_timeline_xml()
    shared.remote.sharing_enabled = lambda _: False
    assert "ratingKey" not in await _poll(shared)
    assert (await shared.send(None, "pause", commandID="9")).status == 403
    shared.ctrl.pause.assert_awaited_once_with("q1")
    assert KEY in await _poll(shared, "token=10")


async def test_shared_transport_retains_owner_and_exact_item(shared: Any) -> None:
    """Use real queue seek/skip dispatch without resolving media as the owner."""
    ctrl = shared.ctrl
    queue = shared.data.queue
    with user_auth_context(shared.users["other"]):
        assert (await shared.send(None, "pause", commandID="1")).status == 200
        queue.state = PlaybackState.PAUSED
        assert (await shared.send(None, "play", commandID="2")).status == 200
        shared.remote.player.resolve_output_protocol.return_value.play.assert_awaited_once()
        queue.state = PlaybackState.PLAYING
        assert (await shared.send(None, "seekTo", commandID="3", offset="34789")).status == 200
        assert queue.elapsed_time == 34
        assert (await shared.send(None, "skipNext", commandID="4")).status == 200
        assert queue.current_item is shared.data.items[1]
        assert queue.current_item.streamdetails.provider == "plex--christmas"
        assert 'ratingKey="44"' in await _poll(shared)
        assert (await shared.send(None, "skipPrevious", commandID="5")).status == 200
        assert queue.current_item is shared.data.items[0]
        assert (await shared.send(None, "stop", commandID="6")).status == 200
        assert get_current_user() is shared.users["other"]
    assert shared.data.userid == "adult"
    assert [item.userid for item in shared.data.items] == ["adult"] * 3
    ctrl.resume.assert_not_awaited()
    ctrl.stop.assert_awaited_once_with("q1")
    assert ctrl.mass.players.play_media.await_count == 3
    ctrl._load_start_item.assert_not_awaited()


@pytest.mark.parametrize(
    "command",
    [
        "playMedia",
        "createPlayQueue",
        "refreshPlayQueue",
        "skipTo",
        "setParameters",
        "play",
        "skipPrevious",
    ],
)
async def test_shared_refuses_unbounded_commands(shared: Any, command: str) -> None:
    """Queue mutation, keyed selection, generic resume and out-of-window steps fail closed."""
    assert (await shared.send(None, command, commandID="8")).status == 403
    assert shared.data.queue.current_item is shared.data.items[0]
    shared.ctrl.resume.assert_not_awaited()
    shared.ctrl.mass.players.play_media.assert_not_awaited()


@pytest.mark.parametrize("offset", ["-1", "180000", "9999999999999", "1.2", "", "NaN"])
async def test_shared_seek_bounds(shared: Any, offset: str) -> None:
    """Only integral millisecond offsets inside the current item are allowed."""
    assert (await shared.send(None, "seekTo", commandID="5", offset=offset)).status == 403
    shared.ctrl._load_item.assert_not_awaited()


@pytest.mark.parametrize(
    ("profile", "headers", "query"),
    [
        ("20", {}, {}),
        ("invalid", {}, {}),
        ("", {}, {}),
        (None, {"Authorization": "invalid"}, {}),
        (None, {"X-Plex-Token": ""}, {}),
        ("10", {"X-Plex-Token": "20"}, {}),
        (None, {"Cookie": "token=invalid"}, {}),
        (None, {"X-Plex-Target-Client-Identifier": "different"}, {}),
        (None, {}, {"key": KEY}),
        (None, {}, {"uri": "private"}),
        (None, {}, {"type": "video"}),
        (None, {}, {"machineIdentifier": "different"}),
    ],
)
async def test_shared_never_downgrades(
    shared: Any, profile: str | None, headers: dict[str, str], query: dict[str, str]
) -> None:
    """A bad credential or unexpected selector cannot enter the shared path."""
    result = await shared.send(profile, "pause", headers, commandID="8", **query)
    assert result.status in (403, 404)
    if profile is not None:
        query["token"] = profile
    assert "ratingKey" not in await _poll(shared, urlencode(query), headers)
    shared.ctrl.pause.assert_not_awaited()
    shared.ctrl.mass.players.cmd_pause.assert_not_called()


@pytest.mark.parametrize(
    "field",
    [
        "active_group",
        "synced_to",
        "group_members",
        "static_group_members",
        "hide_in_ui",
        "private",
        "session_only",
        "offline_by_power_control",
        "available",
        "enabled",
        "type",
        "active_source",
    ],
)
async def test_shared_rechecks_player(shared: Any, field: str) -> None:
    """A hidden, replaced, grouped or unavailable speaker immediately loses its grant."""
    values = {
        "group_members": ["q1", "other"],
        "available": False,
        "enabled": False,
        "type": PlayerType.GROUP,
        "active_source": "other",
    }
    setattr(shared.remote.player, field, values.get(field, True))
    assert "ratingKey" not in await _poll(shared)
    assert (await shared.send(None, "pause", commandID="10")).status == 403
    shared.ctrl.pause.assert_not_awaited()


@pytest.mark.parametrize(
    "change",
    [
        "owner",
        "deleted",
        "disabled",
        "revoked",
        "permissions",
        "filter",
        "source",
        "machine",
        "section",
        "stream",
        "unknown",
        "ended",
        "empty",
        "mixed",
        "stale",
        "restart",
        "session",
    ],
)
async def test_shared_rechecks_grant(shared: Any, change: str) -> None:
    """The handoff is never itself proof of current authorization."""
    owner = shared.users["adult"]
    match change:
        case "owner":
            shared.data.userid = "other"
        case "deleted":
            del shared.users["adult"]
        case "disabled":
            owner.enabled = False
        case "revoked":
            shared.remote._revoke_shared_access(owner)
        case "permissions":
            owner.player_filter = ["q2"]
        case "filter":
            owner.provider_filter = ["plex--christmas"]
        case "source":
            shared.sources.pop(0)
        case "machine":
            shared.sources[0]._plex_server.machineIdentifier = "different"
        case "section":
            shared.sources[0]._plex_library.key = 7
        case "stream":
            shared.data.items[0].streamdetails.provider = "plex--second"
        case "unknown":
            shared.data.playback_profile_known = False
        case "ended":
            shared.data.queue.ended = True
        case "empty":
            shared.remote._bound_item_ids = ()
        case "mixed":
            shared.data.items[-1].userid = None
        case "stale":
            shared.data.items[-1].queue_item_id = "replacement"
        case "restart":
            await shared.remote.stop()
        case "session":
            shared.data.session_id = None
    assert "ratingKey" not in await _poll(shared)
    assert (await shared.send(None, "pause", commandID="8")).status == 403
    shared.ctrl.pause.assert_not_awaited()


@pytest.mark.parametrize(
    "change", ["failed", "guard", "source", "section", "revoked", "disabled", "revision", "session"]
)
async def test_shared_preparation_denial_is_non_destructive(shared: Any, change: str) -> None:
    """A failure or access change during resolution cannot stop or advance existing audio."""
    queue = shared.data.queue
    previous = queue.current_item
    target = shared.data.items[1]
    session = shared.data.session_id

    async def change_during_load(item: Any, **_kwargs: Any) -> None:
        assert item is not target
        item.streamdetails = _playing_details(shared, item, 0)
        match change:
            case "failed":
                raise MediaNotFoundError("missing")
            case "guard":
                queue.extra_attributes[FAMILY_MODE] = True
                target.media_item.metadata.explicit = True
            case "source":
                item.streamdetails.provider = "plex--second"
            case "section":
                item.streamdetails.data.librarySectionID = 1
            case "revoked":
                shared.remote._revoke_shared_access(shared.users["adult"])
            case "disabled":
                shared.remote.sharing_enabled = lambda _: False
            case "revision":
                shared.remote.play_queue_version += 1
            case "session":
                shared.data.session_id = "new"

    shared.ctrl._load_item.side_effect = change_during_load
    assert (await shared.send(None, "skipNext", commandID="11")).status == 403
    shared.ctrl._load_item.assert_awaited_once()
    shared.ctrl.mass.streams.audio.get_audio_buffer.assert_not_awaited()
    shared.ctrl._load_start_item.assert_not_awaited()
    shared.ctrl.mass.players.play_media.assert_not_awaited()
    assert target.streamdetails is None
    assert previous is queue.current_item
    assert shared.data.session_id == ("new" if change == "session" else session)


async def test_shared_never_crosses_handoffs(shared: Any) -> None:
    """Pin the original generation before command serialization and refuse a repeated command."""
    assert (await shared.send(None, "pause", commandID="1")).status == 200
    async with shared.remote._command_lock:
        replacement = asyncio.create_task(shared.send("20"))
        await asyncio.sleep(0)
        pending = asyncio.create_task(shared.send(None, "pause", commandID="2"))
        await asyncio.sleep(0)
    assert (await replacement).status == 200
    assert (await pending).status == 403
    _playing(shared)
    assert (await shared.send(None, "pause", commandID="1")).status == 403
    assert (await shared.send(None, "pause", commandID="2")).status == 403
    shared.ctrl.pause.assert_awaited_once()
    assert shared.data.userid == "other"
    assert (await shared.send(None, "pause", commandID="3")).status == 200


async def test_shared_listener_revocation_and_restart(shared: Any) -> None:
    """Exercise the authentication manager subscription without binding a network port."""
    remote = shared.remote
    mass = shared.ctrl.mass
    mass.loop = asyncio.get_running_loop()
    mass.webserver.mass = mass
    auth = AuthenticationManager(mass.webserver)
    mass.webserver.auth.subscribe_user_access_revoked = auth.subscribe_user_access_revoked
    with (
        patch.object(web.TCPSite, "start", new_callable=AsyncMock),
        patch.object(remote, "_sync_initial_queue_to_plex", new_callable=AsyncMock),
    ):
        await remote.start()
        try:
            auth._notify_user_access_revoked(shared.users["other"])
            await asyncio.sleep(0)
            assert 'ratingKey="43"' in await _poll(shared)
            auth._notify_user_access_revoked(shared.users["adult"])
            await asyncio.sleep(0)
            assert "ratingKey" not in await _poll(shared)
            assert (await shared.send(None, "pause", commandID="6")).status == 403
            assert (await shared.send("10")).status == 200
            assert 'ratingKey="43"' in await _poll(shared)
        finally:
            await remote.stop()
        assert not auth._access_revoked_callbacks
        await remote.start()
        try:
            assert "ratingKey" not in await _poll(shared)
            assert (await shared.send(None, "pause", commandID="7")).status == 403
        finally:
            await remote.stop()
        await asyncio.gather(*shared.pending)
    shared.ctrl.pause.assert_not_awaited()


@pytest.mark.parametrize("stale", [False, True])
async def test_authenticated_skip_retains_only_a_current_grant(shared: Any, stale: bool) -> None:
    """Changing streams under authenticated transport cannot revive a stale grant."""
    if stale:
        shared.data.session_id = "unrelated"

    async def skip(_player: str) -> None:
        shared.data.session_id = "next-stream"
        queue = shared.data.queue
        queue.current_index = 1
        queue.current_item = item = shared.data.items[1]
        item.streamdetails = _playing_details(shared, item, 0)

    shared.ctrl.mass.players.cmd_next_track = AsyncMock(side_effect=skip)
    assert (await shared.send("10", "skipNext", commandID="22")).status == 200
    assert ('ratingKey="44"' in await _poll(shared)) is not stale


async def test_shared_grant_requires_eligibility_before_handoff(home: Any) -> None:
    """Enabling sharing mid-queue cannot expose an earlier strict handoff."""
    home.ctrl.play_index.side_effect = lambda *_args: _playing(home)
    home.remote.sharing_enabled = lambda _: False
    assert (await home.send("10")).status == 200
    home.remote.sharing_enabled = lambda _: True
    assert "ratingKey" not in await _poll(home)
    assert (await home.send(None, "pause", commandID="23")).status == 403
    assert (await home.send("10")).status == 200
    assert 'ratingKey="43"' in await _poll(home)


async def test_shared_opt_out_during_buffer_wait(shared: Any) -> None:
    """An active probe cannot commit after consent is withdrawn and restored."""
    audio = shared.ctrl.mass.streams.audio
    started, resume = asyncio.Event(), asyncio.Event()
    prepare = audio.get_audio_buffer.side_effect

    async def wait(item: Any, **kwargs: Any) -> Any:
        buffer = await prepare(item, **kwargs)
        started.set()
        await resume.wait()
        assert not kwargs["consumer_connected"]()
        return buffer

    audio.get_audio_buffer.side_effect = wait
    original = shared.data.queue.current_item
    async with asyncio.timeout(3):
        pending = asyncio.create_task(shared.send(None, "skipNext", commandID="30"))
        await started.wait()
        shared.remote.withdraw_sharing()
        resume.set()
        assert (await pending).status == 403
    assert shared.data.queue.current_item is original
    assert "ratingKey" not in await _poll(shared)
    shared.ctrl.mass.players.play_media.assert_not_awaited()


@pytest.mark.parametrize("change", ["group", "disabled", "opt-out", "session", "source"])
async def test_sharing_does_not_revive_after_lifecycle_change(shared: Any, change: str) -> None:
    """A fresh handoff is necessary even after returning to an eligible player."""
    remote = shared.remote
    assert 'ratingKey="43"' in await _poll(shared)
    if change == "source":
        shared.sources[1] = _source(shared.ctrl.mass, "christmas", 10, 2)
    elif change == "session":
        shared.data.session_id = "restarted"
    else:
        plugin: Any = PlexConnectProvider.__new__(PlexConnectProvider)
        plugin.mass = shared.ctrl.mass
        plugin.mass.players.resolve_player_id.side_effect = lambda value: value
        plugin.mass_player_id = plugin._instance_player_id = "q1"
        plugin._player_instance = SimpleNamespace(server=remote)
        plugin._availability = Mock()
        plugin._is_stopping = lambda: False
        if change == "opt-out":
            plugin.mass.config.get_raw_core_config_value.return_value = True
            for _ in range(2):
                await plugin.update_config(Mock(), {"values/trusted_speaker"})
            plugin.mass.load_provider.assert_not_called()
        else:
            event = SimpleNamespace(object_id="q1", event=EventType.PLAYER_UPDATED)
            remote.player.group_members = ["q1", "q2"] if change == "group" else []
            remote.player.enabled = change != "disabled"
            plugin._on_mass_player_event(event)
            remote.player.group_members = []
            remote.player.enabled = True
            plugin._on_mass_player_event(event)
        assert remote.shared_binding is None
    assert "ratingKey" not in await _poll(shared)
    assert (await shared.send(None, "pause", commandID="19")).status == 403
    shared.ctrl.pause.assert_not_awaited()


def _configure_receiver(shared: Any, guard: bool | None, trusted: bool | None) -> Any:
    """Use the live provider policy against the test speaker's saved settings."""
    mass = shared.ctrl.mass
    plugin: Any = PlexConnectProvider.__new__(PlexConnectProvider)
    plugin.mass = mass
    plugin.config = Mock(instance_id="plex_connect--kitchen")
    plugin._is_stopping = lambda: False
    plugin.mass_player_id = plugin._instance_player_id = "q1"
    plugin._plex_provider = shared.sources[0]
    plugin.plex_provider_id = plugin._plex_provider.instance_id
    mass.players.resolve_player_id.side_effect = lambda value: value
    providers = {p.instance_id: p for p in [plugin, *shared.sources]}
    mass.get_provider.side_effect = lambda key, **_kwargs: providers.get(key)
    mass.config.get_raw_core_config_value.side_effect = lambda _domain, key, default=None: (
        guard if key == "library_guard" else default
    )
    mass.config.get_raw_provider_config_value.return_value = trusted
    shared.remote.sharing_enabled = plugin._sharing_enabled
    return plugin


@pytest.mark.parametrize("trusted", [False, True])
async def test_live_guard_change_rechecks_active_receiver(shared: Any, trusted: bool) -> None:
    """Enabling the guard withdraws only untrusted grants, even without a player change."""
    plugin = _configure_receiver(shared, False, trusted)
    plugin._player_instance = SimpleNamespace(server=shared.remote)
    assert 'playQueueID="5"' in await _poll(shared)
    read = plugin.mass.config.get_raw_core_config_value
    read.side_effect = None
    read.return_value = True
    event = SimpleNamespace(object_id="q1", event=EventType.QUEUE_UPDATED)
    plugin._on_mass_player_event(event)
    assert ('playQueueID="5"' in await _poll(shared)) is trusted
    read.return_value = False
    plugin._on_mass_player_event(event)
    assert ('playQueueID="5"' in await _poll(shared)) is trusted
    assert (await shared.send("10")).status == 200
    assert 'ratingKey="43"' in await _poll(shared)


@pytest.mark.parametrize(
    ("guard", "trusted"), [(None, None), (False, False), (True, True), (True, False)]
)
async def test_album_autoplay_preserves_companion_queue_and_controls(
    shared: Any, guard: bool | None, trusted: bool | None
) -> None:
    """Load one selection, eleven background items and six real MA Autoplay additions."""
    remote = shared.remote
    plugin = _configure_receiver(shared, guard, trusted)
    album = [_item(1, n) for n in range(43, 55)]
    with patch.object(PlayQueue, "get", return_value=_queue(*album)):
        assert (await shared.send(containerKey=QUEUE)).status == 200
        await asyncio.gather(*shared.pending)
    assert len(shared.data.items) == 12
    compatible = not guard or trusted
    assert ('playQueueID="5"' in await _poll(shared)) == compatible
    if not guard:
        plugin._player_instance = SimpleNamespace(server=remote)
        await plugin.update_config(plugin.config, {"values/trusted_speaker"})
        assert 'playQueueID="5"' in await _poll(shared)
    extra = [_item(2, n) for n in range(55, 61)]
    picks = [
        build_queue_item("q1", await shared.sources[1].get_track(t.key), userid="adult")
        for t in extra
    ]
    await shared.ctrl._append_autoplay_items("q1", picks)
    assert len(shared.data.items) == 18
    assert ('playQueueID="5"' in await _poll(shared)) == compatible
    assert (await shared.send(None, "skipTo", key="155", commandID="35")).status == 403
    by_key = {t.key: t for t in album + extra}
    shared.sources[0]._plex_server.fetchItem.side_effect = by_key.__getitem__
    mirror = _queue(*album, *extra)
    mirror.playQueueID = 879
    with patch.object(PlayQueue, "create", return_value=mirror):
        await remote._sync_ma_queue_to_plex()
    xml = await _poll(shared)
    if not compatible:
        assert "ratingKey" not in xml
        assert "playQueueID" not in xml
        assert (await shared.send(None, "pause", commandID="36")).status == 403
        assert 'playQueueID="879"' in await _poll(shared, "token=10")
        shared.ctrl.pause.assert_not_awaited()
        return
    assert 'containerKey="/playQueues/879"' in xml
    assert 'playQueueItemID="143"' in xml
    assert (await shared.send(None, "pause", commandID="36")).status == 200
    shared.ctrl.pause.assert_awaited_once_with("q1")
    assert (await shared.send(None, "skipTo", key="155", commandID="37")).status == 200
    assert shared.data.queue.current_item is picks[0]
    assert 'ratingKey="55"' in await _poll(shared)
    assert (await shared.send(None, "skipNext", commandID="38")).status == 200
    assert 'playQueueItemID="156"' in await _poll(shared)
    assert shared.data.userid == "adult"


async def test_partial_mirror_does_not_authorize_missing_autoplay_tail(shared: Any) -> None:
    """A PMS window confirming only the old queue cannot grant a skip to the new tail."""
    extra = _item(2, 46)
    pick = build_queue_item("q1", await shared.sources[1].get_track(extra.key), userid="adult")
    await shared.ctrl._append_autoplay_items("q1", [pick])
    original = [_item(1), _item(2, 44), _item(1, 45)]
    by_key = {t.key: t for t in [*original, extra]}
    shared.sources[0]._plex_server.fetchItem.side_effect = by_key.__getitem__
    window = _queue(*original)
    window.playQueueID = 881
    window.playQueueTotalCount = 4
    with (
        patch.object(PlayQueue, "create", return_value=window),
        patch.object(PlayQueue, "get", return_value=window),
    ):
        await shared.remote._sync_ma_queue_to_plex()
    assert 'playQueueID="881"' in await _poll(shared)
    assert (await shared.send(None, "skipTo", key="145", commandID="51")).status == 200
    assert "skipNext" not in await _poll(shared)
    assert (await shared.send(None, "skipNext", commandID="52")).status == 403
    assert shared.data.queue.current_item is shared.data.items[2]


async def test_shared_shuffle_tracks_the_new_plex_order(shared: Any) -> None:
    """Restoring the original order moves both the queue IDs and the section proofs."""
    ctrl = shared.ctrl
    del ctrl.set_shuffle
    shared.data.queue.shuffle_enabled = True
    shared.data.items[1].sort_index = 2
    shared.data.items[2].sort_index = 1
    assert (await shared.send(None, "setParameters", commandID="47", shuffle="0")).status == 200
    ordered = [_item(1), _item(1, 45), _item(2, 44)]
    shared.sources[0]._plex_server.fetchItem.side_effect = {t.key: t for t in ordered}.__getitem__
    mirror = _queue(*ordered)
    mirror.playQueueID = 880
    with patch.object(PlayQueue, "create", return_value=mirror):
        await shared.remote._handle_queue_items_updated(SimpleNamespace(object_id="q1"))
    xml = await _poll(shared)
    assert 'playQueueID="880"' in xml
    assert 'shuffle="0"' in xml
    assert (await shared.send(None, "skipNext", commandID="48")).status == 200
    assert 'playQueueItemID="145"' in await _poll(shared)


async def test_shared_companion_parameters_and_steps(shared: Any) -> None:
    """Limit stock parameter changes to this speaker and step within this item."""
    shared.ctrl.mass.players.cmd_volume_set = AsyncMock()
    shared.ctrl.set_repeat = AsyncMock()
    response = await shared.send(
        None, "setParameters", commandID="45", volume="32", shuffle="1", repeat="2"
    )
    assert response.status == 200
    shared.ctrl.mass.players.cmd_volume_set.assert_awaited_once_with("q1", 32)
    shared.ctrl.set_repeat.assert_awaited_once_with("q1", "all")
    shared.ctrl.set_shuffle.assert_awaited_once_with("q1", True)
    assert (await shared.send(None, "stepForward", commandID="46")).status == 200
    assert shared.data.queue.elapsed_time == 30
    assert (await shared.send(None, "stepBack", commandID="47")).status == 200
    assert shared.data.queue.elapsed_time == 20


@pytest.mark.parametrize(
    ("command", "params"),
    [
        ("setParameters", {"volume": "101"}),
        ("setParameters", {"shuffle": "-1"}),
        ("setParameters", {"repeat": "3", "volume": "50"}),
        ("setParameters", {"volume": "50", "source": "other"}),
        ("skipTo", {"key": "999"}),
        ("skipTo", {"key": "/library/metadata/999"}),
        ("skipTo", {"key": KEY, "containerKey": "/playQueues/8"}),
    ],
)
async def test_shared_companion_rejects_unbound_targets(
    shared: Any, command: str, params: dict[str, str]
) -> None:
    """Reject out-of-range or unrelated controls before any device action."""
    assert (await shared.send(None, command, commandID="41", **params)).status == 403
    shared.ctrl.mass.players.cmd_volume_set.assert_not_called()
    shared.ctrl._load_item.assert_not_awaited()


async def test_shared_refresh_and_reverse_sync(shared: Any) -> None:
    """Verified refresh can replace the tail; an MA edit cannot add to the shared grant."""
    refreshed = _queue(_item(1), _item(2, 48))
    refreshed.playQueueVersion = 3
    with patch.object(PlayQueue, "get", return_value=refreshed):
        assert (await shared.send("10", "refreshPlayQueue", playQueueID="5")).status == 200
    assert "skipNext" in await _poll(shared)
    assert (await shared.send(None, "skipNext", commandID="21")).status == 200
    assert 'ratingKey="48"' in await _poll(shared)
    with user_auth_context(shared.users["adult"]):
        track = await shared.sources[0].get_track("/library/metadata/49")
        await shared.ctrl.play_media("q1", track, QueueOption.ADD)
    shared.sources[0]._plex_server.fetchItem.side_effect = lambda key: _item(
        2 if key.endswith("/48") else 1, int(key.rsplit("/", 1)[1])
    )
    mirrored = _queue(_item(1), _item(2, 48), _item(1, 49))
    with patch.object(PlayQueue, "create", return_value=mirrored) as create:
        await shared.remote._sync_ma_queue_to_plex()
        create.assert_called_once()
    assert "ratingKey" not in await _poll(shared)
    assert (await shared.send(None, "skipNext", commandID="22")).status == 403
    assert shared.data.queue.current_item is shared.data.items[1]


async def test_shared_child_and_guard_are_independent(shared: Any) -> None:
    """A child handoff only admits Kids, even when clean filtering is disabled."""
    shared.users["child"].provider_filter = ["plex--kids"]
    kids = [_track(f"/library/metadata/{key}", "plex--kids", "plex--kids") for key in (43, 46)]
    shared.ctrl.mass.music.get_item_by_uri = AsyncMock(
        side_effect={t.uri: t for t in kids}.__getitem__
    )
    with patch.object(PlayQueue, "get", return_value=_queue(_item(3), _item(1, 44))):
        assert (await shared.send("30", containerKey=QUEUE)).status == 403
    with patch.object(PlayQueue, "get", return_value=_queue(_item(3), _item(3, 46))):
        assert (await shared.send("30", containerKey=QUEUE)).status == 200
        await asyncio.gather(*shared.pending)
    assert shared.data.userid == "child"
    shared.data.items[1].media_item.metadata.explicit = True
    shared.data.queue.extra_attributes[FAMILY_MODE] = True
    assert "skipNext" not in await _poll(shared)
    assert (await shared.send(None, "skipNext", commandID="23")).status == 403
    shared.data.queue.extra_attributes[FAMILY_MODE] = False
    assert "skipNext" in await _poll(shared)
    assert (await shared.send(None, "playMedia", key=KEY)).status == 403
    assert (await shared.send(None, "skipNext", commandID="24")).status == 200
    assert shared.data.queue.current_item.userid == "child"
    assert shared.data.queue.current_item.streamdetails.provider == "plex--kids"


async def test_shared_public_section_does_not_expose_private_tail(shared: Any) -> None:
    """Public access to the configured section cannot change or browse a private queue."""
    shared.records["plex--ordinary"].sharing = ProviderSharing.EVERYONE
    set_music_source_access(shared.ctrl.mass, shared.records)
    assert (await shared.send(None, "skipNext", commandID="25")).status == 200
    assert 'ratingKey="44"' in await _poll(shared)
    assert (await shared.send(None, "refreshPlayQueue", playQueueID="5")).status == 403
    assert (await shared.send(None, "skipTo", key=KEY)).status == 403
    shared.remote.withdraw_sharing()
    assert "ratingKey" not in await _poll(shared)
    assert (await shared.send(None, "pause", commandID="26")).status == 403
    assert shared.data.userid == "adult"


async def test_subscription_never_inherits_shared_poll(shared: Any) -> None:
    """A subscription remains state-only before and after losing shared access."""
    remote = shared.remote
    post = shared.ctrl.mass.http_session.post
    post.return_value.__aenter__.return_value.status = 200
    headers = {"X-Plex-Client-Identifier": "listener"}
    request = make_mocked_request("GET", "/player/timeline/subscribe?port=9000", headers=headers)
    assert (await remote.handle_subscribe(request)).status == 200
    assert 'ratingKey="43"' in await _poll(shared, headers=headers)
    remote.withdraw_sharing()
    await remote._send_timeline("listener")
    assert post.call_count == 2
    for call in post.call_args_list:
        xml = call.kwargs["data"]
        assert all(value not in xml for value in ("ratingKey", "title=", KEY, "playQueue"))
    remote.subscriptions["listener"]["last_update"] = time.time() - 100
    await PlexRemoteControlServer._broadcast_timeline(remote)
    assert not remote.subscriptions
    assert post.call_count == 2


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
