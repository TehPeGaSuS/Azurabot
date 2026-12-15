"""
commands/pm_commands.py — Owner PM command handler.

Auth: the owner does `/msg bot identify <nickname> <password>`.
Sessions are stored in memory, keyed by (network_name, nick!user@host).
This means authenticating on DALnet does NOT grant a session on Libera —
each network requires its own identify. However, once authenticated on any
network, the owner can control channels across all networks.

Channels and their settings are defined in the config file only; nothing here
edits them. enable/disable are temporary and last until the next reload.

After 3 failed attempts from a host on a network, that host is locked out
for 10 minutes.

All commands are case-insensitive. Unrecognized commands get a help hint.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import time
from datetime import datetime, timezone

from config import ChannelConfig, Config
from db import Database
from webhook import SongEvent

log = logging.getLogger(__name__)

_LOCKOUT_ATTEMPTS = 3
_LOCKOUT_DURATION = 600  # seconds
_REFUSAL_INTERVAL = 5    # seconds between "not authenticated" replies, per network


def _on_off(value: bool) -> str:
    return "on" if value else "off"


class PMCommandHandler:
    def __init__(
        self,
        cfg: Config,
        db: Database,
        irc_manager,      # irc.manager.IRCManager
        webhook_server,   # webhook.WebhookServer
        event_queue: asyncio.Queue,
        last_event: list,  # mutable container: [SongEvent | None]
    ) -> None:
        self.cfg = cfg
        self.db = db
        self.irc = irc_manager
        self.webhook = webhook_server
        self.queue = event_queue
        self.last_event = last_event  # shared reference from main
        self.reload_callback = None  # set by main after wiring
        self._tasks: set[asyncio.Task] = set()

        # (network_name, mask) -> True (authenticated)
        self._sessions: dict[tuple[str, str], bool] = {}
        # network_name -> when a stranger was last answered
        self._last_refusal: dict[str, float] = {}
        # (network_name, host) -> (fail_count, expires_at)
        self._failed: dict[tuple[str, str], tuple[int, float]] = {}

    def reload(self, new_cfg: Config) -> None:
        """Swap config in-place. New owner credentials end all sessions."""
        if new_cfg.owner != self.cfg.owner:
            self._sessions.clear()
            log.info("Owner credentials changed, all sessions ended")
        self.cfg = new_cfg

    # ------------------------------------------------------------------ #
    # Entry point — called by IRCClient on every PM
    # ------------------------------------------------------------------ #

    async def handle(self, network_name: str, mask: str, message: str) -> None:
        message = message.strip()
        if not message:
            return

        # Same nick with another user@host: the host changed or it's someone else,
        # so whatever session that nick had is over
        nick = mask.split("!")[0].lower()
        for net, old in list(self._sessions):
            if net == network_name and old != mask and old.split("!")[0].lower() == nick:
                self.clear_session(net, old)

        parts = message.split()
        cmd = parts[0].lower()
        args = parts[1:]

        # Always allow identify and logout without session check
        if cmd == "identify":
            await self._cmd_identify(network_name, mask, args)
            return
        if cmd == "logout":
            await self._cmd_logout(network_name, mask)
            return

        if not self._is_authed(network_name, mask):
            await self._refuse(network_name, mask, "Not authenticated. Use: identify <nickname> <password>")
            return

        dispatch = {
            "list":       self._cmd_list,
            "info":       self._cmd_info,
            "enable":     self._cmd_enable,
            "disable":    self._cmd_disable,
            "test":       self._cmd_test,
            "status":     self._cmd_status,
            "netstatus":  self._cmd_netstatus,
            "reconnect":  self._cmd_reconnect,
            "reload":     self._cmd_reload,
            "help":       self._cmd_help,
        }

        handler = dispatch.get(cmd)
        if handler:
            await handler(network_name, mask, args)
        elif cmd in ("add", "remove", "set"):
            await self._reply(
                network_name, mask,
                f"'{cmd}' is gone: edit the channels in the config file, then say \x02reload\x02.",
            )
        else:
            await self._reply(network_name, mask, f"Unknown command '{cmd}'. Say 'help' for a list.")

    # ------------------------------------------------------------------ #
    # Auth
    # ------------------------------------------------------------------ #

    def _is_authed(self, network_name: str, mask: str) -> bool:
        return self._sessions.get((network_name, mask), False)

    def _is_locked(self, network_name: str, mask: str) -> bool:
        now = time.monotonic()
        self._failed = {k: v for k, v in self._failed.items() if v[1] > now}
        count, _ = self._failed.get(self._fail_key(network_name, mask), (0, 0))
        return count >= _LOCKOUT_ATTEMPTS

    @staticmethod
    def _fail_key(network_name: str, mask: str) -> tuple[str, str]:
        """Failures count per host, so changing nick or ident doesn't reset them."""
        return (network_name, mask.rsplit("@", 1)[-1].lower())

    async def _resolve_channel(
        self, network_name: str, mask: str, channel: str, explicit_net: str | None
    ) -> tuple[str, ChannelConfig] | None:
        """
        Find a configured channel, as (network name, channel config).
        Without explicit_net, the channel must exist on exactly one network.
        Otherwise replies with the reason and returns None.
        """
        if explicit_net:
            net = self.cfg.get_network(explicit_net)
            chan = net.get_channel(channel) if net else None
            if not chan:
                await self._reply(network_name, mask, f"{channel} on {explicit_net} not found.")
                return None
            return (net.name, chan)
        matches = [(n.name, c) for n in self.cfg.networks if (c := n.get_channel(channel))]
        if not matches:
            await self._reply(network_name, mask, f"{channel} is not in the config on any network.")
            return None
        if len(matches) > 1:
            nets = ", ".join(name for name, _ in matches)
            await self._reply(network_name, mask, f"{channel} exists on multiple networks ({nets}). Specify one: <command> {channel} <network>")
            return None
        return matches[0]

    async def _cmd_identify(self, network_name: str, mask: str, args: list[str]) -> None:
        if self._is_locked(network_name, mask):
            await self._refuse(network_name, mask, "Too many failed attempts. Try again later.")
            return

        if len(args) < 2:
            await self._refuse(network_name, mask, "Usage: identify <nickname> <password>")
            return

        nickname, password = args[0], args[1]
        key = self._fail_key(network_name, mask)
        if nickname == self.cfg.owner.nickname and hmac.compare_digest(
            password.encode(), self.cfg.owner.password.encode()
        ):
            self._sessions[(network_name, mask)] = True
            self._failed.pop(key, None)
            log.info("Owner identified from %s on %s", mask, network_name)
            await self._reply(network_name, mask, "Authenticated. Welcome.")
        else:
            count, _ = self._failed.get(key, (0, 0))
            count += 1
            self._failed[key] = (count, time.monotonic() + _LOCKOUT_DURATION)
            remaining = _LOCKOUT_ATTEMPTS - count
            if remaining > 0:
                await self._reply(network_name, mask, f"Wrong credentials. {remaining} attempt(s) left.")
            else:
                await self._reply(network_name, mask, "Too many failed attempts. Locked out for 10 minutes.")
            log.warning("Failed identify attempt from %s on %s (%d/%d)", mask, network_name, count, _LOCKOUT_ATTEMPTS)

    async def _cmd_logout(self, network_name: str, mask: str) -> None:
        if self._sessions.pop((network_name, mask), False):
            await self._reply(network_name, mask, "Logged out.")
        else:
            await self._refuse(network_name, mask, "You were not logged in.")

    def clear_session(
        self, network_name: str, mask: str | None, new_nick: str | None = None
    ) -> None:
        """
        Called on a QUIT from this mask, or with None when we lose the connection.
        With new_nick (a NICK change), the session moves to the new mask instead.
        """
        if mask is None:
            self._sessions = {k: v for k, v in self._sessions.items() if k[0] != network_name}
            return
        if self._sessions.pop((network_name, mask), False):
            if new_nick:
                new_mask = f"{new_nick}!{mask.partition('!')[2]}"
                self._sessions[(network_name, new_mask)] = True
                log.info("Session moved: %s -> %s on %s", mask, new_mask, network_name)
            else:
                log.info("Session cleared: %s on %s", mask, network_name)

    # ------------------------------------------------------------------ #
    # Channels
    # ------------------------------------------------------------------ #

    async def _cmd_list(self, network_name: str, mask: str, args: list[str]) -> None:
        rows = [(net.name, chan) for net in self.cfg.networks for chan in net.channels]
        if not rows:
            await self._reply(network_name, mask, "No channels configured.")
            return
        await self._reply(network_name, mask, f"{'Network':<12} {'Channel':<20} {'Mode':<10} {'Listeners':<10} {'DJ':<6} {'Enabled'}")
        await self._reply(network_name, mask, "-" * 67)
        for net, chan in rows:
            await self._reply(
                network_name, mask,
                f"{net:<12} {chan.name:<20} {chan.mode:<10} {_on_off(chan.listeners):<10} "
                f"{_on_off(chan.dj):<6} {'yes' if chan.enabled else 'no'}"
            )

    async def _cmd_info(self, network_name: str, mask: str, args: list[str]) -> None:
        """info <#channel> [network]"""
        if not args:
            await self._reply(network_name, mask, "Usage: info <#channel> [network]")
            return
        channel = args[0]
        resolved = await self._resolve_channel(network_name, mask, channel, args[1] if len(args) > 1 else None)
        if not resolved:
            return
        net, chan = resolved
        last = await self.db.get_last_announced(net, chan.name)
        await self._reply(network_name, mask, f"Channel:       {chan.name}")
        await self._reply(network_name, mask, f"Network:       {net}")
        await self._reply(network_name, mask, f"Mode:          {chan.mode}")
        await self._reply(network_name, mask, f"Listeners:     {_on_off(chan.listeners)}")
        await self._reply(network_name, mask, f"DJ name:       {_on_off(chan.dj)}")
        await self._reply(network_name, mask, f"Enabled:       {'yes' if chan.enabled else 'no'}")
        await self._reply(network_name, mask, f"Last announce: {last["last_announced_at"] if last else 'never'}")

    # ------------------------------------------------------------------ #
    # Temporary pause
    # ------------------------------------------------------------------ #

    async def _cmd_enable(self, network_name: str, mask: str, args: list[str]) -> None:
        await self._set_enabled(network_name, mask, args, True)

    async def _cmd_disable(self, network_name: str, mask: str, args: list[str]) -> None:
        await self._set_enabled(network_name, mask, args, False)

    async def _set_enabled(
        self, network_name: str, mask: str, args: list[str], enabled: bool
    ) -> None:
        """enable|disable <#channel> [network] — until the next reload or restart"""
        if not args:
            word = "enable" if enabled else "disable"
            await self._reply(network_name, mask, f"Usage: {word} <#channel> [network]")
            return
        channel = args[0]
        resolved = await self._resolve_channel(network_name, mask, channel, args[1] if len(args) > 1 else None)
        if not resolved:
            return
        net, chan = resolved
        chan.enabled = enabled
        word = "Enabled" if enabled else "Disabled"
        await self._reply(
            network_name, mask,
            f"{word} {chan.name} on {net} until the next reload or restart "
            f"(set 'enabled' in the config to make it permanent).",
        )

    # ------------------------------------------------------------------ #
    # Test
    # ------------------------------------------------------------------ #

    async def _cmd_test(self, network_name: str, mask: str, args: list[str]) -> None:
        """test <#channel> [network]"""
        if not args:
            await self._reply(network_name, mask, "Usage: test <#channel> [network]")
            return

        channel = args[0]
        resolved = await self._resolve_channel(network_name, mask, channel, args[1] if len(args) > 1 else None)
        if not resolved:
            return
        net, chan = resolved

        event = self.last_event[0]
        if event is None:
            from webhook import NextSong
            event = SongEvent(
                song_id="test-000",
                artist="Test Artist",
                title="Test Song",
                text="Test Artist - Test Song",
                listeners=0,
                dj_name="Test DJ",
                radio_name="Test Radio",
                station_url="https://example.com/public/station",
                playing_next=NextSong(song_id="test-001", artist="Next Artist", title="Next Song", text="Next Artist - Next Song"),
                received_at=datetime.now(timezone.utc),
            )

        from announcer import format_message
        message = format_message(event, self.cfg.announce, chan)
        sent = await self.irc.send(net, chan.name, message)
        if sent:
            await self._reply(network_name, mask, f"Test announcement sent to {chan.name} on {net}.")
        else:
            await self._reply(network_name, mask, f"Failed to send — {net} may not be connected.")

    # ------------------------------------------------------------------ #
    # Status / network
    # ------------------------------------------------------------------ #

    async def _cmd_status(self, network_name: str, mask: str, args: list[str]) -> None:
        q_depth = self.queue.qsize()
        last = self.webhook.last_event_at
        last_str = last.strftime("%Y-%m-%d %H:%M:%S UTC") if last else "never"
        await self._reply(network_name, mask, f"Webhook: running | Queue depth: {q_depth} | Last event: {last_str}")

    async def _cmd_netstatus(self, network_name: str, mask: str, args: list[str]) -> None:
        statuses = self.irc.status()
        if not statuses:
            await self._reply(network_name, mask, "No networks configured.")
            return
        for name, connected in statuses.items():
            state = "\x0309connected\x03" if connected else "\x0304disconnected\x03"
            await self._reply(network_name, mask, f"  {name}: {state}")

    async def _cmd_reconnect(self, network_name: str, mask: str, args: list[str]) -> None:
        """reconnect <network>"""
        if not args:
            await self._reply(network_name, mask, "Usage: reconnect <network>")
            return
        net = self.cfg.get_network(args[0])
        if not net:
            await self._reply(network_name, mask, f"Network '{args[0]}' not found.")
            return
        await self._reply(network_name, mask, f"Reconnecting {net.name}...")
        self._spawn(self.irc.reconnect(net.name))

    async def _cmd_reload(self, network_name: str, mask: str, args: list[str]) -> None:
        """reload — Reload the config file and apply network and channel changes live."""
        if not self.reload_callback:
            await self._reply(network_name, mask, "Reload not available (callback not wired).")
            return
        await self._reply(network_name, mask, "Reloading config...")
        self._spawn(self._do_reload(network_name, mask))

    def _spawn(self, coro) -> None:
        """
        Run coro outside the IRC client's own task. Commands are handled inside
        that task, which a reload or reconnect may have to cancel.
        """
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _do_reload(self, network_name: str, mask: str) -> None:
        try:
            summary = await self.reload_callback()
        except Exception as exc:
            await self._reply(network_name, mask, f"Reload failed: {exc}")
            return

        parts = [f"{what}: {', '.join(names)}" for what, names in summary.items() if names]
        await self._reply(network_name, mask, "Done. " + (" | ".join(parts) if parts else "No changes."))

    # ------------------------------------------------------------------ #
    # Help
    # ------------------------------------------------------------------ #

    async def _cmd_help(self, network_name: str, mask: str, args: list[str]) -> None:
        lines = [
            "Available commands:",
            "  identify <nick> <pass>            — Authenticate",
            "  logout                            — End session",
            "  list                              — List all channels",
            "  info <#channel> [network]         — Channel details",
            "  enable <#channel> [network]       — Resume announcements (until reload/restart)",
            "  disable <#channel> [network]      — Pause announcements (until reload/restart)",
            "  test <#channel> [network]         — Send test announcement",
            "  status                            — Webhook + queue status",
            "  netstatus                         — IRC connection status",
            "  reconnect <network>               — Force reconnect a network",
            "  reload                            — Apply network/channel changes from the config",
        ]
        for line in lines:
            await self._reply(network_name, mask, line)

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #

    async def _refuse(self, network_name: str, mask: str, message: str) -> None:
        """Reply to someone not logged in, rarely enough that a PM flood can't hold up the bot."""
        now = time.monotonic()
        if now - self._last_refusal.get(network_name, -_REFUSAL_INTERVAL) >= _REFUSAL_INTERVAL:
            self._last_refusal[network_name] = now
            await self._reply(network_name, mask, message)

    async def _reply(self, network_name: str, mask: str, message: str) -> None:
        nick = mask.split("!")[0]
        await self.irc.send(network_name, nick, message)
