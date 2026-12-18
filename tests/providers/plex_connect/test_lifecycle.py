"""Offline lifecycle races; no listeners, Plex requests or playback are created."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web

from music_assistant.mass import MusicAssistant
from music_assistant.providers import plex_connect
from music_assistant.providers.plex_connect import PlexConnectProvider
from music_assistant.providers.plex_connect.server import (
    PlayerRemoteInstance,
    PlexRemoteControlServer,
)


def _provider() -> Any:
    """Construct a provider without any external I/O."""
    mass = MagicMock()
    config = MagicMock()
    config.instance_id = "offline-bridge"
    config.get_value.side_effect = lambda key, default=None: {
        "device_class": "speaker",
        "port": 32500,
        "log_level": "GLOBAL",
    }.get(key, default)
    manifest = MagicMock()
    manifest.domain = "plex_connect"
    manifest.type = "plugin"
    provider = PlexConnectProvider(mass, manifest, config)
    provider._plex_provider = MagicMock()
    return provider


def _http_server() -> Any:
    """Build an HTTP lifecycle shell without routes or network initialization."""
    server = object.__new__(PlexRemoteControlServer)
    server._lifecycle_lock = asyncio.Lock()
    server._unsub_callbacks = []
    server.runner = None
    server.http_site = None
    return server


async def test_double_stop_uses_actual_aiohttp_cleanup_without_socket_bind() -> None:
    """Repeated stop cannot remove an already-unregistered aiohttp site."""
    server = _http_server()
    runner = web.AppRunner(web.Application())
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    runner._reg_site(site)
    server.runner = runner
    server.http_site = site
    callback = MagicMock()
    server._unsub_callbacks = [callback]
    await asyncio.gather(server.stop(), server.stop())
    await server.stop()
    callback.assert_called_once()
    assert server.runner is None
    assert server.http_site is None
    assert not runner.sites


async def test_failed_http_start_cleans_partial_runner_and_preserves_error() -> None:
    """A bind failure cleans the prepared runner and can be stopped again."""
    server = _http_server()
    runner = MagicMock()
    runner.cleanup = AsyncMock()

    async def fail() -> None:
        server.runner = runner
        raise OSError("offline occupied port")

    with patch.object(server, "_start_http_server", side_effect=fail):
        try:
            await server.start()
        except OSError:
            pass
        else:
            raise AssertionError("Bind error must propagate")
    runner.cleanup.assert_awaited_once()
    await server.stop()
    runner.cleanup.assert_awaited_once()


async def test_cancelled_http_start_cleans_partial_runner() -> None:
    """Cancellation must propagate after partial listener cleanup."""
    server = _http_server()
    runner = MagicMock()
    runner.cleanup = AsyncMock()

    async def cancel() -> None:
        server.runner = runner
        raise asyncio.CancelledError

    with patch.object(server, "_start_http_server", side_effect=cancel):
        try:
            await server.start()
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("Cancellation must propagate")
    runner.cleanup.assert_awaited_once()
    assert server.runner is None


async def test_repeated_remote_stop_releases_advertiser_and_server_once() -> None:
    """Player removal and unload can safely stop the same instance."""
    instance = PlayerRemoteInstance(
        MagicMock(), "offline-player", "Offline", 32500, remote_control=True
    )
    server = MagicMock()
    server.stop = AsyncMock()
    gdm = MagicMock()
    gdm.stop = AsyncMock()
    instance.server = server
    instance.gdm = gdm
    await asyncio.gather(instance.stop(), instance.stop())
    server.stop.assert_awaited_once()
    gdm.stop.assert_awaited_once()
    assert vars(instance)["server"] is None
    assert vars(instance)["gdm"] is None


async def test_failed_advertiser_start_cleans_already_started_http_server() -> None:
    """Failure after HTTP bind cannot leak the listener."""
    instance = PlayerRemoteInstance(
        MagicMock(), "offline-player", "Offline", 32500, remote_control=True
    )
    server = MagicMock()
    server.start = AsyncMock()
    server.stop = AsyncMock()
    gdm = MagicMock()
    gdm.start.side_effect = RuntimeError("offline advertiser failure")
    gdm.stop = AsyncMock()
    with (
        patch.object(plex_connect.server, "PlexRemoteControlServer", return_value=server),
        patch.object(plex_connect.server, "PlexGDMAdvertiser", return_value=gdm),
    ):
        try:
            await instance.start()
        except RuntimeError:
            pass
        else:
            raise AssertionError("Advertiser failure must propagate")
    server.stop.assert_awaited_once()
    assert instance.server is None


async def test_overlapping_setup_creates_only_one_remote_instance() -> None:
    """An initial player event cannot duplicate the async initialization."""
    provider = _provider()
    instance = MagicMock()
    instance.start = AsyncMock()
    instance.stop = AsyncMock()
    with (
        patch.object(provider, "_resolve_port", AsyncMock(return_value=32500)),
        patch.object(plex_connect, "PlayerRemoteInstance", return_value=instance) as constructor,
        patch.object(provider, "_register_on_plextv", AsyncMock()),
    ):
        provider.mass.create_task.side_effect = lambda coroutine: coroutine.close()
        await asyncio.gather(provider._setup_player_instance(), provider._setup_player_instance())
    constructor.assert_called_once()
    instance.start.assert_awaited_once()
    assert provider._player_instance is instance


async def test_unload_during_start_does_not_publish_or_resurrect_instance() -> None:
    """A stop requested during bind wins before registration is scheduled."""
    provider = _provider()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def start() -> None:
        entered.set()
        await release.wait()

    instance = MagicMock()
    instance.start = AsyncMock(side_effect=start)
    instance.stop = AsyncMock()
    with (
        patch.object(provider, "_resolve_port", AsyncMock(return_value=32500)),
        patch.object(plex_connect, "PlayerRemoteInstance", return_value=instance),
    ):
        startup = asyncio.create_task(provider._setup_player_instance())
        await entered.wait()
        unload = asyncio.create_task(provider.unload())
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(startup, unload)
    assert provider._player_instance is None
    provider.mass.create_task.assert_not_called()
    instance.stop.assert_awaited_once()


async def test_failed_provider_start_releases_partial_instance() -> None:
    """The plugin must clean failed instances before dropping its reference."""
    provider = _provider()
    instance = MagicMock()
    instance.start = AsyncMock(side_effect=OSError("offline occupied port"))
    instance.stop = AsyncMock()
    with (
        patch.object(provider, "_resolve_port", AsyncMock(return_value=32500)),
        patch.object(plex_connect, "PlayerRemoteInstance", return_value=instance),
    ):
        await provider._setup_player_instance()
    instance.stop.assert_awaited_once()
    assert provider._player_instance is None
    provider.mass.create_task.assert_not_called()


async def test_stopped_provider_rejects_queued_setup_and_player_events() -> None:
    """Queued player events cannot revive an unloaded provider."""
    provider = _provider()
    await provider.unload()
    await provider._setup_player_instance()
    provider._on_mass_player_event(MagicMock(object_id=provider.mass_player_id))
    provider.mass.create_task.assert_not_called()
    assert provider._player_instance is None


async def test_listener_port_probe_and_bind_are_serialized_across_instances() -> None:
    """Two saved-port users see the first listener's bind before choosing a port."""
    first, second = _provider(), _provider()
    bound = set()
    chosen = []

    async def resolve() -> int:
        port = 32500 if 32500 not in bound else 32501
        chosen.append(port)
        await asyncio.sleep(0)
        return port

    def instance(**kwargs: Any) -> MagicMock:
        result = MagicMock()

        async def start() -> None:
            assert kwargs["port"] not in bound
            bound.add(kwargs["port"])

        result.start = AsyncMock(side_effect=start)
        result.stop = AsyncMock()
        return result

    for provider in (first, second):
        provider.mass.create_task.side_effect = lambda coroutine: coroutine.close()
    with (
        patch.object(first, "_resolve_port", side_effect=resolve),
        patch.object(second, "_resolve_port", side_effect=resolve),
        patch.object(plex_connect, "PlayerRemoteInstance", side_effect=instance),
    ):
        await asyncio.gather(first._setup_player_instance(), second._setup_player_instance())
    assert chosen == [32500, 32501]


async def test_stopped_registration_does_not_publish_after_identity_lookup() -> None:
    """Shutdown after an awaited lookup cannot publish a stale connection."""
    provider = _provider()
    provider._allocated_port = 32500
    client = MagicMock()

    async def lookup(_token: str) -> str:
        provider._stop_called = True
        return "offline-device"

    client.get_device_id = AsyncMock(side_effect=lookup)
    client.publish_connection = AsyncMock()
    with (
        patch.object(provider, "_plextv_token", return_value="offline"),
        patch.object(provider, "_plextv_client", return_value=client),
    ):
        await provider._register_on_plextv()
    client.publish_connection.assert_not_awaited()


async def test_same_provider_loads_are_serialized() -> None:
    """Concurrent dependent reload requests cannot initialize the same ID twice."""
    mass = object.__new__(MusicAssistant)
    mass._provider_load_locks = {}
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def load(_conf: Any, *, auto_setup: bool) -> None:
        calls.append(auto_setup)
        entered.set()
        await release.wait()

    config = MagicMock(instance_id="offline-provider")
    with patch.object(mass, "_load_provider_locked", side_effect=load):
        first = asyncio.create_task(mass._load_provider(config, auto_setup=True))
        await entered.wait()
        second = asyncio.create_task(mass._load_provider(config))
        await asyncio.sleep(0)
        assert calls == [True]
        release.set()
        await asyncio.gather(first, second)
    assert calls == [True, False]


async def test_different_provider_loads_remain_parallel() -> None:
    """The fix must not serialize unrelated provider startup."""
    mass = object.__new__(MusicAssistant)
    mass._provider_load_locks = {}
    entered = set()
    both = asyncio.Event()

    async def load(conf: Any, *, auto_setup: bool) -> None:
        assert not auto_setup
        entered.add(conf.instance_id)
        if len(entered) == 2:
            both.set()
        await both.wait()

    with patch.object(mass, "_load_provider_locked", side_effect=load):
        await asyncio.wait_for(
            asyncio.gather(
                mass._load_provider(MagicMock(instance_id="first")),
                mass._load_provider(MagicMock(instance_id="second")),
            ),
            timeout=2,
        )
    assert entered == {"first", "second"}


async def test_cancelled_load_releases_its_instance_lock() -> None:
    """Cancellation must not block subsequent reloads of this provider."""
    mass = object.__new__(MusicAssistant)
    mass._provider_load_locks = {}
    config = MagicMock(instance_id="offline-provider")
    with patch.object(mass, "_load_provider_locked", side_effect=asyncio.CancelledError):
        try:
            await mass._load_provider(config)
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("Cancellation must propagate")
    with patch.object(mass, "_load_provider_locked", new_callable=AsyncMock) as load:
        await asyncio.wait_for(mass._load_provider(config), timeout=2)
    load.assert_awaited_once_with(config, auto_setup=False)


async def test_http_stop_waits_for_start_before_cleaning_runner() -> None:
    """Concurrent stop waits until initialization releases its lifecycle lock."""
    server = _http_server()
    entered = asyncio.Event()
    release = asyncio.Event()
    runner = MagicMock()
    runner.cleanup = AsyncMock()

    async def start() -> None:
        server.runner = runner
        entered.set()
        await release.wait()

    with patch.object(server, "_start_http_server", side_effect=start):
        startup = asyncio.create_task(server.start())
        await entered.wait()
        stop = asyncio.create_task(server.stop())
        await asyncio.sleep(0)
        runner.cleanup.assert_not_awaited()
        release.set()
        await asyncio.gather(startup, stop)
    runner.cleanup.assert_awaited_once()


async def test_cancelled_provider_start_cleans_instance_and_propagates() -> None:
    """A cancelled provider cannot leak its partially initialized remote control."""
    provider = _provider()
    instance = MagicMock()
    instance.start = AsyncMock(side_effect=asyncio.CancelledError)
    instance.stop = AsyncMock()
    with (
        patch.object(provider, "_resolve_port", AsyncMock(return_value=32500)),
        patch.object(plex_connect, "PlayerRemoteInstance", return_value=instance),
    ):
        try:
            await provider._setup_player_instance()
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("Cancellation must propagate")
    instance.stop.assert_awaited_once()
    assert provider._player_instance is None


async def test_registration_is_cancelled_before_listener_teardown() -> None:
    """Teardown joins the registration task before stopping its listener."""
    provider = _provider()
    entered = asyncio.Event()
    cancelled = asyncio.Event()

    async def register() -> None:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    task = asyncio.create_task(register())
    await entered.wait()
    provider._plextv_register_task = task
    instance = MagicMock()

    async def stop() -> None:
        assert cancelled.is_set()

    instance.stop = AsyncMock(side_effect=stop)
    provider._player_instance = instance
    await provider._teardown_player_instance()
    assert task.cancelled()
    instance.stop.assert_awaited_once()


async def test_available_saved_port_is_preserved() -> None:
    """Lifecycle synchronization does not renumber an available saved port."""
    provider = _provider()
    with (
        patch.object(plex_connect, "is_port_in_use", AsyncMock(return_value=False)),
        patch.object(plex_connect, "select_free_port", AsyncMock()) as select,
    ):
        assert await provider._resolve_port() == 32500
    select.assert_not_awaited()
    provider.mass.config.set_raw_provider_config_value.assert_not_called()


async def test_occupied_saved_port_uses_existing_allocation_policy() -> None:
    """A real collision keeps the existing free-port selection and persistence."""
    provider = _provider()
    with (
        patch.object(plex_connect, "is_port_in_use", AsyncMock(return_value=True)),
        patch.object(plex_connect, "select_free_port", AsyncMock(return_value=32501)),
    ):
        assert await provider._resolve_port() == 32501
    provider.mass.config.set_raw_provider_config_value.assert_called_once_with(
        provider.instance_id, "port", 32501
    )


async def test_failed_load_releases_its_instance_lock() -> None:
    """Ordinary initialization errors cannot deadlock the next load."""
    mass = object.__new__(MusicAssistant)
    mass._provider_load_locks = {}
    config = MagicMock(instance_id="offline-provider")
    with patch.object(mass, "_load_provider_locked", side_effect=RuntimeError("offline")):
        try:
            await mass._load_provider(config)
        except RuntimeError:
            pass
        else:
            raise AssertionError("Load failure must propagate")
    with patch.object(mass, "_load_provider_locked", new_callable=AsyncMock) as load:
        await asyncio.wait_for(mass._load_provider(config), timeout=2)
    load.assert_awaited_once_with(config, auto_setup=False)
