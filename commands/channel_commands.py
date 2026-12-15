"""
commands/channel_commands.py — Public channel commands (!np, !next).

Anyone in a channel listed in the config can trigger these. Responses are
suppressed per channel if the song hasn't changed since the last reply,
so the current song acts as the natural cooldown.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import time

from announcer import format_message
from config import ChannelConfig, Config
from webhook import SongEvent, fetch_now_playing

log = logging.getLogger(__name__)

_POLL_CACHE_SEC = 15
_NO_INFO_INTERVAL = 30  # seconds between "no information" replies, per channel


class ChannelCommandHandler:
    def __init__(
        self,
        cfg: Config,
        irc_manager,       # irc.manager.IRCManager
        last_event: list,  # [SongEvent | None]
    ) -> None:
        self._set_cfg(cfg)
        self.irc = irc_manager
        self.last_event = last_event

        # (network_name, channel, command) -> last song_id replied with
        self._last_replied: dict[tuple[str, str, str], str] = {}
        self._poll_lock = asyncio.Lock()
        # Last API poll result and when it was fetched
        self._polled: tuple[SongEvent | None, float] = (None, -_POLL_CACHE_SEC)
        # (network_name, channel) -> when we last said there is no information
        self._last_no_info: dict[tuple[str, str], float] = {}

    def _set_cfg(self, cfg: Config) -> None:
        self.cfg = cfg
        self.cmd_cfg = cfg.commands
        self.ann_cfg = cfg.announce
        self.az_cfg = cfg.azuracast

    def reload(self, new_cfg, removed_networks: list[str] | None = None) -> None:
        """Swap config in-place and prune state for removed networks."""
        self._set_cfg(new_cfg)
        if removed_networks:
            for key in list(self._last_replied):
                if key[0] in removed_networks:
                    del self._last_replied[key]

    async def handle(self, network_name: str, channel: str, mask: str, message: str) -> None:
        """Called for every PRIVMSG in a channel. Checks for trigger prefix."""
        message = message.strip()
        trigger = self.cmd_cfg.trigger

        if not message.startswith(trigger):
            return

        words = message[len(trigger):].split()
        if not words:  # just the trigger on its own
            return
        command = words[0].lower()
        if command not in ("np", "nowplaying", "next"):
            return

        # Only respond in channels that are listed in the config
        chan = self.cfg.get_channel(network_name, channel)
        if chan is None:
            log.debug("Ignoring %s%s in unlisted channel %s/%s", trigger, command, network_name, channel)
            return

        if command in ("np", "nowplaying"):
            await self._cmd_np(network_name, chan)
        elif command == "next":
            await self._cmd_next(network_name, chan)

    async def get_event(self) -> SongEvent | None:
        """Return last_event if available, otherwise fall back to a live API poll."""
        async with self._poll_lock:  # one poll serves everyone waiting
            return await self._get_event()

    async def _get_event(self) -> SongEvent | None:
        if self.last_event[0] is not None:
            return self.last_event[0]
        # Kept apart from last_event and only briefly, so that !np keeps following
        # the station even if webhooks never arrive
        polled, polled_at = self._polled
        if time.monotonic() - polled_at < _POLL_CACHE_SEC:
            return polled
        url = self.az_cfg.nowplaying_url
        if not url:
            return None
        log.debug("No cached event — polling AzuraCast API")
        event = await fetch_now_playing(url)
        self._polled = (event, time.monotonic())
        return event

    async def _no_info(self, network_name: str, channel: str, message: str) -> None:
        now = time.monotonic()
        key = (network_name, channel)
        if now - self._last_no_info.get(key, -_NO_INFO_INTERVAL) >= _NO_INFO_INTERVAL:
            self._last_no_info[key] = now
            await self.irc.send(network_name, channel, message)

    async def _cmd_np(self, network_name: str, chan: ChannelConfig) -> None:
        channel = chan.name
        event = await self.get_event()
        if event is None:
            await self._no_info(network_name, channel, "No song information available yet.")
            return

        key = (network_name, channel, "np")
        if self._last_replied.get(key) == event.song_id:
            log.debug("Suppressing !np in %s/%s — same song_id %s", network_name, channel, event.song_id)
            return
        self._last_replied[key] = event.song_id

        # Use np_format if set, otherwise fall back to the announce format
        fmt = self.cmd_cfg.np_format or self.ann_cfg.format
        tmp_cfg = dataclasses.replace(self.ann_cfg, format=fmt)
        message = format_message(event, tmp_cfg, chan)
        await self.irc.send(network_name, channel, message)

    async def _cmd_next(self, network_name: str, chan: ChannelConfig) -> None:
        channel = chan.name
        event = await self.get_event()
        if event is None or event.playing_next is None:
            await self._no_info(network_name, channel, "No upcoming song information available.")
            return

        key = (network_name, channel, "next")
        if self._last_replied.get(key) == event.playing_next.song_id:
            log.debug("Suppressing !next in %s/%s — same song_id %s", network_name, channel, event.playing_next.song_id)
            return
        self._last_replied[key] = event.playing_next.song_id

        nxt = event.playing_next
        fb = self.ann_cfg.fallbacks
        variables = {
            "artist":     nxt.artist or fb.artist,
            "title":      nxt.title  or fb.title,
            "text":       nxt.text   or f"{nxt.artist} - {nxt.title}",
            "radio_name": event.radio_name,
        }
        try:
            message = self.cmd_cfg.next_format.format(**variables)
        except (KeyError, IndexError, ValueError, AttributeError) as exc:
            log.error("Invalid next_format: %r", exc)
            message = f"Next up: {variables['artist']} - {variables['title']}"
        await self.irc.send(network_name, channel, message)
