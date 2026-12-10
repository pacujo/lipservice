from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from lipservice.irc import IRCClient
    from lipservice.models import Message, NetworkConfig
    from lipservice.storage import StorageBackend

log: logging.Logger = logging.getLogger(__name__)

_RECONNECT_DELAY_MAX: float = 300.0
_DB_PROBE_INTERVAL: float = 30.0
_DB_LOST_TEXT: str = "Database connection lost"
_DB_RESTORED_TEXT: str = "Database connection restored"


@dataclass
class MemberInfo:
    nick: str
    prefix: str = ""
    user: str = ""
    host: str = ""


class ChannelState:
    __slots__ = ("name", "topic", "topic_set_by", "members", "joined")

    def __init__(
        self, name: str, *, topic: str = "", topic_set_by: str = "",
        joined: bool = True,
    ) -> None:
        self.name = name
        self.topic = topic
        self.topic_set_by = topic_set_by
        self.members: dict[str, MemberInfo] = {}
        self.joined: bool = joined


@dataclass
class NetworkState:
    name: str
    host: str
    port: int
    tls: bool
    nick: str
    server_password: str | None = None
    nickserv_password: str | None = None
    state: str = "disconnected"
    channels: dict[str, ChannelState] = field(default_factory=dict)
    irc_user: str = ""
    irc_host: str = ""
    modes: str = ""
    client: IRCClient | None = None
    read_task: asyncio.Task[None] | None = None
    auto_reconnect: bool = False
    reconnect_delay: float = 1.0
    reconnect_task: asyncio.Task[None] | None = None


class EventBus:
    def __init__(self) -> None:
        self._subscribers: list[asyncio.Queue[dict[str, Any]]] = []
        self._counter: int = 0

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=4096)
        self._subscribers.append(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        try:
            self._subscribers.remove(q)
        except ValueError:
            pass

    async def publish(self, event_type: str, data: dict[str, Any]) -> None:
        self._counter += 1
        event: dict[str, Any] = {
            "id": f"evt_{self._counter:06d}",
            "event": event_type,
            "data": data,
        }
        for q in self._subscribers:
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                pass


class ProxyState:
    def __init__(self, storage: StorageBackend) -> None:
        self.networks: dict[str, NetworkState] = {}
        self.event_bus: EventBus = EventBus()
        self.start_time: float = time.time()
        self.storage: StorageBackend = storage
        self._join_waiters: dict[
            tuple[str, str], asyncio.Future[None]
        ] = {}
        self._db_ok: bool = True
        self._pending_db_meta: list[tuple[str, Message]] = []
        self._tmp_id_counter: int = 0
        self._db_monitor_task: asyncio.Task[None] | None = None

    def expect_join(
        self, network: str, channel: str,
    ) -> asyncio.Future[None]:
        key = (network, channel)
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._join_waiters[key] = fut
        return fut

    def _resolve_join(
        self, network: str, channel: str, error: str | None = None,
    ) -> None:
        key = (network, channel)
        fut = self._join_waiters.pop(key, None)
        if fut and not fut.done():
            if error:
                fut.set_exception(RuntimeError(error))
            else:
                fut.set_result(None)

    def _inject_meta(self, net: NetworkState, text: str) -> None:
        msg: Message = {
            "id": self.storage.next_message_id(),
            "time": datetime.now(timezone.utc).isoformat(),
            "from": "",
            "type": "meta",
            "text": text,
        }
        self.storage.append_meta_message(net.name, msg)

    def _try_inject_meta(self, net: NetworkState, text: str) -> None:
        try:
            self._inject_meta(net, text)
        except Exception:
            log.exception("Failed to persist network meta for %s", net.name)

    def _try_persist_network(self, net: NetworkState) -> None:
        try:
            self._persist_network(net)
        except Exception:
            log.exception("Failed to persist network config for %s", net.name)

    async def start_db_monitor(self) -> None:
        if not hasattr(self.storage, "ping"):
            return
        if self._db_monitor_task and not self._db_monitor_task.done():
            return
        self._db_monitor_task = asyncio.create_task(self._db_monitor_loop())

    async def stop_db_monitor(self) -> None:
        if self._db_monitor_task and not self._db_monitor_task.done():
            self._db_monitor_task.cancel()
            try:
                await self._db_monitor_task
            except asyncio.CancelledError:
                pass
            self._db_monitor_task = None

    async def _db_monitor_loop(self) -> None:
        ping = getattr(self.storage, "ping")
        while True:
            try:
                ok = ping()
                if ok and not self._db_ok:
                    self._db_ok = True
                    await self._on_db_restored()
                elif not ok and self._db_ok:
                    self._db_ok = False
                    await self._on_db_lost()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Database health probe failed")
            await asyncio.sleep(_DB_PROBE_INTERVAL)

    async def _on_db_lost(self) -> None:
        log.warning("Database connection lost")
        for net in self.networks.values():
            await self._emit_db_meta(net.name, _DB_LOST_TEXT, persist=False)

    async def _on_db_restored(self) -> None:
        log.info("Database connection restored")
        for network_name, old_msg in self._pending_db_meta:
            msg: Message = {
                "id": self.storage.next_message_id(),
                "time": old_msg["time"],
                "from": "",
                "type": "meta",
                "text": old_msg["text"],
            }
            self.storage.append_meta_message(network_name, msg)
        self._pending_db_meta.clear()
        for net in self.networks.values():
            await self._emit_db_meta(net.name, _DB_RESTORED_TEXT, persist=True)

    async def _emit_db_meta(
        self, network_name: str, text: str, *, persist: bool,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        if persist:
            msg: Message = {
                "id": self.storage.next_message_id(),
                "time": now,
                "from": "",
                "type": "meta",
                "text": text,
            }
            self.storage.append_meta_message(network_name, msg)
        else:
            self._tmp_id_counter += 1
            msg = {
                "id": f"tmp_{self._tmp_id_counter:06d}",
                "time": now,
                "from": "",
                "type": "meta",
                "text": text,
            }
            self._pending_db_meta.append((network_name, msg))
        await self.event_bus.publish("message", {
            "network": network_name, **msg,
        })

    def _persist_network(self, net: NetworkState) -> None:
        from lipservice.models import NetworkConfig
        self.storage.save_network(NetworkConfig(
            name=net.name, host=net.host, port=net.port, tls=net.tls,
            nick=net.nick, server_password=net.server_password,
            nickserv_password=net.nickserv_password,
            auto_connect=net.state in ("connected", "connecting"),
            channels=[
                name for name, ch in net.channels.items() if ch.joined
            ],
        ))

    async def _inject_channel_meta(
        self, network_name: str, channel: str, text: str,
    ) -> None:
        msg: Message = {
            "id": self.storage.next_message_id(),
            "time": datetime.now(timezone.utc).isoformat(),
            "from": "",
            "type": "meta",
            "text": text,
        }
        try:
            self.storage.append_channel_message(network_name, channel, msg)
        except Exception:
            log.exception(
                "Failed to persist channel meta for %s %s",
                network_name, channel,
            )
            self._tmp_id_counter += 1
            msg["id"] = f"tmp_{self._tmp_id_counter:06d}"
        await self.event_bus.publish("message", {
            "network": network_name, "channel": channel, **msg,
        })

    async def handle_irc_event(
        self, network_name: str, event_type: str, data: dict[str, Any],
    ) -> None:
        net = self.networks.get(network_name)
        if not net:
            return

        now: str = datetime.now(timezone.utc).isoformat()

        if event_type == "network_state":
            prev_state = net.state
            net.state = data["state"]
            if data["state"] == "connected":
                net.reconnect_delay = 1.0
                if net.nickserv_password and net.client:
                    try:
                        await net.client.privmsg(
                            "NickServ", f"IDENTIFY {net.nickserv_password}",
                        )
                    except Exception:
                        log.warning("NickServ IDENTIFY failed for %s",
                                    network_name)
                channels_to_rejoin = [
                    name for name, ch in net.channels.items() if ch.joined
                ]
                if channels_to_rejoin and net.client:
                    for ch_name in channels_to_rejoin:
                        try:
                            await net.client.join(ch_name)
                        except Exception:
                            pass
            elif data["state"] == "disconnected":
                for ch in net.channels.values():
                    ch.members.clear()
                if net.auto_reconnect:
                    self._start_reconnect(network_name)
            await self.event_bus.publish("network_state", {
                "network": network_name,
                "state": data["state"],
            })
            if data["state"] == "connected":
                if prev_state == "connecting":
                    self._try_inject_meta(net, f"Connected to {net.host}")
            elif data["state"] == "disconnected":
                if prev_state in ("connected", "connecting"):
                    self._try_inject_meta(
                        net, f"Disconnected from {net.host}",
                    )

        elif event_type == "message":
            msg: Message = {
                "id": "",
                "time": now,
                "from": data["from"],
                "type": data["type"],
                "text": data["text"],
            }
            try:
                msg["id"] = self.storage.next_message_id()
                if "channel" in data:
                    channel = data["channel"]
                    if channel not in net.channels:
                        net.channels[channel] = ChannelState(name=channel)
                    self.storage.append_channel_message(
                        network_name, channel, msg,
                    )
                else:
                    nick = data.get("nick", data["from"])
                    self.storage.append_private_message(
                        network_name, nick, msg,
                    )
            except Exception:
                log.exception(
                    "Failed to persist IRC message on %s", network_name,
                )
                self._tmp_id_counter += 1
                msg["id"] = f"tmp_{self._tmp_id_counter:06d}"
                if "channel" in data:
                    channel = data["channel"]
                    if channel not in net.channels:
                        net.channels[channel] = ChannelState(name=channel)
                else:
                    nick = data.get("nick", data["from"])
            if "channel" in data:
                channel = data["channel"]
                await self.event_bus.publish("message", {
                    "network": network_name, "channel": channel, **msg,
                })
            else:
                nick = data.get("nick", data["from"])
                await self.event_bus.publish("message", {
                    "network": network_name, "nick": nick, **msg,
                })

        elif event_type == "join":
            channel = data["channel"]
            if channel not in net.channels:
                net.channels[channel] = ChannelState(name=channel)
            if data["nick"] == net.nick:
                net.channels[channel].joined = True
                net.irc_user = data.get("user", "") or net.irc_user
                net.irc_host = data.get("host", "") or net.irc_host
            net.channels[channel].members[data["nick"]] = MemberInfo(
                nick=data["nick"],
                user=data.get("user", ""),
                host=data.get("host", ""),
            )
            if data["nick"] == net.nick:
                self._resolve_join(network_name, channel)
                self._try_persist_network(net)
            await self._inject_channel_meta(
                network_name, channel,
                f"{data['nick']} has joined",
            )
            await self.event_bus.publish("join", {
                "network": network_name, **data,
            })

        elif event_type == "join_error":
            channel = data["channel"]
            self._resolve_join(
                network_name, channel, data.get("reason", "Cannot join"),
            )

        elif event_type == "part":
            channel = data["channel"]
            part_text = f"{data['nick']} has left"
            if data.get("message"):
                part_text += f" ({data['message']})"
            await self._inject_channel_meta(
                network_name, channel, part_text,
            )
            if channel in net.channels:
                ch = net.channels[channel]
                ch.members.pop(data["nick"], None)
                if data["nick"] == net.nick:
                    ch.joined = False
                    ch.members.clear()
                    self._try_persist_network(net)
            await self.event_bus.publish("part", {
                "network": network_name, **data,
            })

        elif event_type == "quit":
            quit_text = f"{data['nick']} has quit"
            if data.get("message"):
                quit_text += f" ({data['message']})"
            for ch in net.channels.values():
                if data["nick"] in ch.members:
                    ch.members.pop(data["nick"])
                    await self._inject_channel_meta(
                        network_name, ch.name, quit_text,
                    )
            await self.event_bus.publish("quit", {
                "network": network_name, **data,
            })

        elif event_type == "kick":
            channel = data["channel"]
            kick_text = f"{data['nick']} was kicked by {data.get('by', '?')}"
            if data.get("message"):
                kick_text += f" ({data['message']})"
            await self._inject_channel_meta(
                network_name, channel, kick_text,
            )
            if channel in net.channels:
                net.channels[channel].members.pop(data["nick"], None)
                if data["nick"] == net.nick:
                    del net.channels[channel]
                    self._try_persist_network(net)
            await self.event_bus.publish("kick", {
                "network": network_name, **data,
            })

        elif event_type == "topic":
            channel = data["channel"]
            if channel in net.channels:
                net.channels[channel].topic = data.get("text", "")
                net.channels[channel].topic_set_by = data.get("set_by", "")
            await self.event_bus.publish("topic", {
                "network": network_name, **data,
            })

        elif event_type == "nick":
            if data["old_nick"] == net.nick:
                net.nick = data["new_nick"]
            for ch in net.channels.values():
                if data["old_nick"] in ch.members:
                    member = ch.members.pop(data["old_nick"])
                    member.nick = data["new_nick"]
                    ch.members[data["new_nick"]] = member
            await self.event_bus.publish("nick", {
                "network": network_name, **data,
            })

        elif event_type == "_names":
            channel = data["channel"]
            if channel not in net.channels:
                net.channels[channel] = ChannelState(name=channel)
            net.channels[channel].members[data["nick"]] = MemberInfo(
                nick=data["nick"], prefix=data.get("prefix", ""),
            )

        elif event_type == "_names_end":
            channel = data["channel"]
            if channel in net.channels:
                members = net.channels[channel].members
                nicks = sorted(
                    (m.prefix or "") + m.nick for m in members.values()
                )
                await self._inject_channel_meta(
                    network_name, channel,
                    f"Users ({len(nicks)}): {', '.join(nicks)}",
                )

        elif event_type == "mode":
            await self.event_bus.publish("mode", {
                "network": network_name, **data,
            })

        elif event_type == "error":
            await self.event_bus.publish("error", {
                "network": network_name, **data,
            })

        elif event_type == "raw":
            await self.event_bus.publish("raw", {
                "network": network_name, **data,
            })

    # -- auto-reconnect ------------------------------------------------------

    def _start_reconnect(self, network_name: str) -> None:
        net = self.networks.get(network_name)
        if not net:
            return
        if net.reconnect_task and not net.reconnect_task.done():
            net.reconnect_task.cancel()
        net.reconnect_task = asyncio.create_task(
            self._reconnect_loop(network_name),
        )

    async def _reconnect_loop(self, network_name: str) -> None:
        from lipservice.irc import IRCClient

        while True:
            net = self.networks.get(network_name)
            if not net or not net.auto_reconnect:
                return

            delay = net.reconnect_delay
            log.info(
                "Reconnecting to %s in %.0f s", network_name, delay,
            )
            await asyncio.sleep(delay)

            net = self.networks.get(network_name)
            if not net or not net.auto_reconnect:
                return

            self._try_inject_meta(
                net, f"Reconnecting to {net.host} (attempt after {delay:.0f} s)",
            )
            client = IRCClient(
                network_name=net.name,
                host=net.host,
                port=net.port,
                tls=net.tls,
                nick=net.nick,
                user=net.nick,
                password=net.server_password,
                on_event=self.handle_irc_event,
            )
            net.client = client
            net.state = "connecting"
            try:
                await client.connect()
                log.info("Reconnected to %s (TCP up)", network_name)
                return
            except Exception:
                log.warning(
                    "Reconnect to %s failed, backing off", network_name,
                )
                net.state = "disconnected"
                net.client = None
                net.reconnect_delay = min(
                    net.reconnect_delay * 2, _RECONNECT_DELAY_MAX,
                )

    def cancel_reconnect(self, net: NetworkState) -> None:
        net.auto_reconnect = False
        if net.reconnect_task and not net.reconnect_task.done():
            net.reconnect_task.cancel()
            net.reconnect_task = None

    async def restore_networks(self) -> None:
        from lipservice.irc import IRCClient

        configs = self.storage.list_networks()
        for cfg in configs:
            net = NetworkState(
                name=cfg.name, host=cfg.host, port=cfg.port,
                tls=cfg.tls, nick=cfg.nick,
                server_password=cfg.server_password,
                nickserv_password=cfg.nickserv_password,
            )
            self.networks[cfg.name] = net
            for ch_name in cfg.channels:
                net.channels[ch_name] = ChannelState(
                    name=ch_name, joined=True,
                )
            self._inject_meta(net, "lipservice started")
            if cfg.auto_connect:
                client = IRCClient(
                    network_name=net.name, host=net.host, port=net.port,
                    tls=net.tls, nick=net.nick, user=net.nick,
                    password=net.server_password,
                    on_event=self.handle_irc_event,
                )
                net.client = client
                net.state = "connecting"
                net.auto_reconnect = True
                try:
                    await client.connect()
                    log.info("Restored connection to %s", cfg.name)
                except Exception:
                    log.warning("Failed to restore %s, will reconnect",
                                cfg.name)
                    net.state = "disconnected"
                    net.client = None
                    self._start_reconnect(cfg.name)

    async def shutdown(self) -> None:
        for net in self.networks.values():
            self._inject_meta(net, "lipservice stopping")
            self.cancel_reconnect(net)
            if net.client:
                await net.client.disconnect()
                net.client = None
