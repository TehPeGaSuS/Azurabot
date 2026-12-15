"""
irc/manager.py — Manages all IRCClient instances (one per network).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from typing import Callable

from config import Config
from irc.client import IRCClient

log = logging.getLogger(__name__)


class IRCManager:
    def __init__(self, cfg: Config, pm_handler: Callable, session_clear_handler: Callable, channel_handler: Callable | None = None) -> None:
        self._clients: dict[str, IRCClient] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._cfg = cfg
        self._lock = asyncio.Lock()  # one reconnect or reload at a time
        self._pm_handler = pm_handler
        self._session_clear_handler = session_clear_handler
        self._channel_handler = channel_handler
        self._joined_handler: Callable | None = None  # set by main

    async def start(self) -> None:
        for net in self._cfg.networks:
            if net.name not in self._clients:
                await self._start_network(net)
                log.info("Started IRC client for network: %s", net.name)

    async def stop(self) -> None:
        for name in list(self._clients.keys()):
            await self._stop_network(name)

    async def send(self, network_name: str, channel: str, message: str) -> bool:
        client = self._clients.get(network_name)
        if not client:
            log.warning("No client for network '%s'", network_name)
            return False
        return await client.send(channel, message)

    async def reconnect(self, network_name: str) -> bool:
        async with self._lock:
            return await self._reconnect(network_name)

    async def _reconnect(self, network_name: str) -> bool:
        net = self._cfg.get_network(network_name)
        if not net or net.name not in self._clients:
            return False
        await self._stop_network(net.name)
        await asyncio.sleep(1)
        await self._start_network(net)
        return True

    async def reload(self, new_cfg: Config) -> dict:
        """
        Diff the running networks against new_cfg and apply the changes live.

        Any change to a network's own settings reconnects it. If only its channel
        list changed, channels are joined/parted on the existing connection.
        Returns a summary dict with keys 'added', 'removed', 'restarted',
        'unchanged' (networks), 'joined' and 'parted' ("#channel/network").
        """
        async with self._lock:
            return await self._reload(new_cfg)

    async def _reload(self, new_cfg: Config) -> dict:
        new_map = {n.name: n for n in new_cfg.networks}
        summary: dict[str, list[str]] = {
            k: [] for k in ("added", "removed", "restarted", "unchanged", "joined", "parted")
        }
        self._cfg = new_cfg

        for name in [n for n in self._clients if n not in new_map]:
            await self._stop_network(name)
            summary["removed"].append(name)
            log.info("Removed network: %s", name)

        for name, net in new_map.items():
            client = self._clients.get(name)
            if client is None:
                await self._start_network(net)
                summary["added"].append(name)
                log.info("Started new network: %s", name)
                continue

            old = client.cfg
            if replace(old, channels=[]) != replace(net, channels=[]):
                await self._stop_network(name)
                await self._start_network(net)
                summary["restarted"].append(name)
                log.info("Restarted network (config changed): %s", name)
                continue

            client.cfg = net
            parted = [c.name for c in old.channels if not net.get_channel(c.name)]
            joined = [c.name for c in net.channels if not old.get_channel(c.name)]
            for channel in parted:
                await client.part(channel)
                summary["parted"].append(f"{channel}/{name}")
            for channel in joined:
                await client.join(channel)
                summary["joined"].append(f"{channel}/{name}")
            if not parted and not joined:
                summary["unchanged"].append(name)

        return summary

    async def _start_network(self, net_cfg) -> None:
        client = IRCClient(
            net_cfg,
            self._pm_handler,
            self._session_clear_handler,
            channel_handler=self._channel_handler,
            joined_handler=self._joined_handler,
        )
        self._clients[net_cfg.name] = client
        task = asyncio.create_task(client.start(), name=f"irc-{net_cfg.name}")
        self._tasks[net_cfg.name] = task

    async def _stop_network(self, name: str) -> None:
        client = self._clients.pop(name, None)
        task = self._tasks.pop(name, None)
        if client:
            await client.stop()
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    def status(self) -> dict[str, bool]:
        return {name: c.connected for name, c in self._clients.items()}

    def get_client(self, network_name: str) -> IRCClient | None:
        return self._clients.get(network_name)
