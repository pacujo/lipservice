import asyncio
from unittest.mock import AsyncMock

import pytest

from lipservice.irc import IRCClient
from lipservice.state import ChannelState, NetworkState, ProxyState
from lipservice.storage import MemoryBackend


class FlakyStorage(MemoryBackend):
    def __init__(self) -> None:
        super().__init__()
        self.fail = False

    def next_message_id(self) -> str:
        if self.fail:
            raise RuntimeError("database unavailable")
        return super().next_message_id()

    def append_meta_message(self, network: str, msg: object) -> None:
        if self.fail:
            raise RuntimeError("database unavailable")
        super().append_meta_message(network, msg)


@pytest.fixture
def flaky_proxy() -> ProxyState:
    return ProxyState(storage=FlakyStorage())


@pytest.fixture
def connected_net(flaky_proxy: ProxyState) -> NetworkState:
    client = AsyncMock()
    net = NetworkState(
        name="testnet", host="irc.example.com", port=6697,
        tls=True, nick="bot", nickserv_password="secret",
    )
    net.state = "connecting"
    net.auto_reconnect = True
    net.client = client
    net.channels["#test"] = ChannelState(name="#test", joined=True)
    flaky_proxy.networks["testnet"] = net
    return net


def _run(coro):  # type: ignore[no-untyped-def]
    return asyncio.run(coro)


def test_connected_runs_nickserv_and_rejoin_when_storage_fails(
    flaky_proxy: ProxyState, connected_net: NetworkState,
) -> None:
    storage = flaky_proxy.storage
    assert isinstance(storage, FlakyStorage)
    storage.fail = True

    async def _test() -> None:
        await flaky_proxy.handle_irc_event(
            "testnet", "network_state", {"state": "connected"},
        )

    _run(_test())

    connected_net.client.privmsg.assert_awaited_once_with(
        "NickServ", "IDENTIFY secret",
    )
    connected_net.client.join.assert_awaited_once_with("#test")
    assert connected_net.state == "connected"


def test_disconnected_starts_auto_reconnect_when_storage_fails(
    flaky_proxy: ProxyState,
    connected_net: NetworkState,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = flaky_proxy.storage
    assert isinstance(storage, FlakyStorage)
    storage.fail = True
    connected_net.state = "connected"
    started: list[str] = []
    monkeypatch.setattr(
        flaky_proxy, "_start_reconnect",
        lambda name: started.append(name),
    )

    async def _test() -> None:
        await flaky_proxy.handle_irc_event(
            "testnet", "network_state", {"state": "disconnected"},
        )

    _run(_test())
    assert started == ["testnet"]


def test_read_loop_disconnect_notification_survives_storage_failure(
    flaky_proxy: ProxyState,
) -> None:
    storage = flaky_proxy.storage
    assert isinstance(storage, FlakyStorage)
    storage.fail = True
    flaky_proxy.networks["testnet"] = NetworkState(
        name="testnet", host="irc.example.com", port=6697,
        tls=True, nick="bot",
    )
    flaky_proxy.networks["testnet"].auto_reconnect = True
    reconnects: list[str] = []
    flaky_proxy._start_reconnect = lambda name: reconnects.append(name)  # type: ignore[method-assign]

    async def on_event(
        network: str, kind: str, data: dict[str, object],
    ) -> None:
        await flaky_proxy.handle_irc_event(network, kind, data)

    client = IRCClient(
        "testnet", "irc.example.com", 6697, True,
        "bot", "bot", None, on_event,
    )
    client.connected = True

    from unittest.mock import AsyncMock, MagicMock

    reader = MagicMock()
    reader.readline = AsyncMock(return_value=b"")
    client._reader = reader

    _run(client._read_loop())

    assert reconnects == ["testnet"]