"""
dispatcher.py — Consumes SongEvents from the queue and fans out
announcements to all enabled channels in the config, respecting each
channel's mode and dedup rules.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from datetime import datetime, timezone

from announcer import format_message
from config import ChannelConfig, Config, parse_mode
from db import Database
from webhook import SongEvent

log = logging.getLogger(__name__)


class Dispatcher:
    def __init__(
        self,
        queue: asyncio.Queue,
        db: Database,
        cfg: Config,
        irc_manager,  # irc.manager.IRCManager — avoid circular import
    ) -> None:
        self.queue = queue
        self.db = db
        self.cfg = cfg
        self.irc = irc_manager
        self._task: asyncio.Task | None = None
        self._prune_task: asyncio.Task | None = None
        self._announce_tasks: set[asyncio.Task] = set()
        # (network_name, channel) -> lock, so two events can't both pass the dedup check
        self._locks: defaultdict[tuple[str, str], asyncio.Lock] = defaultdict(asyncio.Lock)

    def reload(self, new_cfg) -> None:
        """Swap config in-place."""
        self.cfg = new_cfg

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="dispatcher")
        self._prune_task = asyncio.create_task(self._prune_loop(), name="dispatcher-prune")
        log.info("Dispatcher started")

    async def stop(self) -> None:
        for t in (self._task, self._prune_task):
            if t:
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass

    async def announce_first(self, network_name: str, channel: str, get_event) -> None:
        """
        Called when the bot joins a channel. If nothing was ever announced there,
        announce the current song now instead of waiting for the next one.
        """
        chan = self.cfg.get_channel(network_name, channel)
        if chan is None or not chan.enabled:
            return
        if await self.db.get_last_announced(network_name, channel):
            return
        event = await get_event()
        if event is not None:
            await self._process_channel(network_name, chan, event, first=True)

    async def _run(self) -> None:
        while True:
            event: SongEvent = await self.queue.get()
            log.debug("Dispatcher received: %s - %s", event.artist, event.title)
            for net in self.cfg.networks:
                for chan in net.channels:
                    if chan.enabled:
                        task = asyncio.create_task(
                            self._process_channel(net.name, chan, event),
                            name=f"announce-{net.name}-{chan.name}",
                        )
                        self._announce_tasks.add(task)
                        task.add_done_callback(self._announce_tasks.discard)

    async def _process_channel(
        self, network_name: str, chan: ChannelConfig, event: SongEvent, first: bool = False
    ) -> None:
        async with self._locks[(network_name, chan.name.lower())]:
            try:
                # A webhook may have got there before the first announcement
                if first and await self.db.get_last_announced(network_name, chan.name):
                    return
                await self._announce(network_name, chan, event)
            except Exception:
                log.exception("Announcing to %s/%s failed", network_name, chan.name)

    async def _announce(
        self, network_name: str, chan: ChannelConfig, event: SongEvent
    ) -> None:
        channel = chan.name
        announce = self.cfg.announce
        interval_sec = parse_mode(chan.mode)

        if interval_sec:
            last = await self.db.get_last_announced(network_name, channel)
            if last:
                if last["last_song_id"] == event.song_id:
                    log.debug("Skipping %s/%s — song hasn't changed", network_name, channel)
                    return
                try:
                    last_dt = datetime.fromisoformat(last["last_announced_at"])
                    elapsed = (datetime.now(timezone.utc) - last_dt).total_seconds()
                    if elapsed < interval_sec:
                        log.debug(
                            "Skipping %s/%s — interval not elapsed (%.0fs remaining)",
                            network_name, channel, interval_sec - elapsed,
                        )
                        return
                except ValueError:
                    pass  # Malformed timestamp — proceed

        # Dedup check
        already = await self.db.was_recently_announced(
            network_name, channel, event.song_id, announce.dedup_window_sec
        )
        if already:
            log.debug("Skipping %s/%s — duplicate song_id %s", network_name, channel, event.song_id)
            return

        # Send
        message = format_message(event, announce, chan)
        sent = await self.irc.send(network_name, channel, message)
        if not sent:
            log.warning("Could not send to %s/%s — network not connected", network_name, channel)
            return

        await self.db.log_announce(network_name, channel, event.song_id)
        log.info("Announced to %s/%s: %s - %s", network_name, channel, event.artist, event.title)

    async def _prune_loop(self) -> None:
        while True:
            await asyncio.sleep(self.cfg.announce.prune_interval_sec)
            announce = self.cfg.announce
            # Never prune entries the dedup check still needs
            try:
                count = await self.db.prune_announce_log(
                    max(announce.prune_older_than_sec, announce.dedup_window_sec)
                )
            except Exception:
                log.exception("Pruning the announce log failed")
                continue
            if count:
                log.debug("Pruned %d old announce log entries", count)
