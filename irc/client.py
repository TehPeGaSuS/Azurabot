"""
irc/client.py — Pure asyncio IRC client. No external IRC library.

Handles:
  - TLS and plain connections
  - SASL PLAIN, NickServ IDENTIFY, on-connect commands, nick recovery
  - PING/PONG keepalive
  - Automatic reconnect with exponential backoff
  - Incoming PM routing to the command handler
  - QUIT detection for session clearing
"""

from __future__ import annotations

import asyncio
import base64
import logging
import socket
import ssl
import time
from typing import Callable

log = logging.getLogger(__name__)

_BACKOFF_START = 10
_BACKOFF_MAX = 300
_ENCODING = "utf-8"
_TIMEOUT = 300        # seconds — drop connection if no data received
_PING_INTERVAL = 90   # send client PING every N seconds to keep connection alive
_SEND_BURST = 10      # PRIVMSGs sent at once before pacing starts
_SEND_INTERVAL = 0.5  # then one every N seconds, to avoid Excess Flood
_MAX_PENDING = 50      # messages waiting to be handled; more are dropped
_MAX_TEXT_BYTES = 400  # per PRIVMSG, leaves room for our prefix in the 512-byte limit
_NICK_MAX_ATTEMPTS = 3  # max alternative nicks to try before reconnecting


class IRCClient:
    def __init__(
        self,
        network_cfg,
        pm_handler: Callable,             # async (network_name, mask, message)
        session_clear_handler: Callable,  # async (network_name, mask, new_nick=None); mask None = all
        channel_handler: Callable | None = None,  # async (network_name, channel, mask, message)
        joined_handler: Callable | None = None,   # async (network_name, channel), when we join
    ) -> None:
        self.cfg = network_cfg
        self.pm_handler = pm_handler
        self.session_clear_handler = session_clear_handler
        self.channel_handler = channel_handler
        self.joined_handler = joined_handler

        self.nick = network_cfg.nick
        self._running = False
        self._connected = False
        self._writer: asyncio.StreamWriter | None = None
        self._backoff = _BACKOFF_START
        self._sasl_requested = False
        self._registered = False
        # Messages and session changes, handled in order outside the read loop
        self._events: asyncio.Queue = asyncio.Queue()
        self._send_lock = asyncio.Lock()
        self._send_next = 0.0             # when the send allowance is full again
        self._post_connect_task: asyncio.Task | None = None
        self._nick_attempt = 0            # fallback counter for OneFM_1, OneFM_2, etc

    @property
    def name(self) -> str:
        return self.cfg.name

    @property
    def connected(self) -> bool:
        return self._connected

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #

    async def start(self) -> None:
        self._running = True
        await self._connect_loop()

    async def stop(self) -> None:
        self._running = False
        await self._raw("QUIT :Shutting down")
        if self._writer:
            self._writer.close()
            try:
                await self._writer.wait_closed()
            except Exception:
                pass

    async def send(self, target: str, message: str) -> bool:
        if not self._connected:
            return False
        writer = self._writer
        data = message.encode(_ENCODING)
        while data:
            # Limits are in bytes; errors="ignore" drops a character cut in half,
            # which then starts the next line
            chunk = data[:_MAX_TEXT_BYTES].decode(_ENCODING, errors="ignore")
            data = data[len(chunk.encode(_ENCODING)):]
            async with self._send_lock:
                now = time.monotonic()
                self._send_next = max(self._send_next, now) + _SEND_INTERVAL
                await asyncio.sleep(max(0, self._send_next - now - _SEND_BURST * _SEND_INTERVAL))
                # The connection may have gone, or been replaced, while we waited
                if self._writer is not writer or not self._connected:
                    return False
                if not await self._raw(f"PRIVMSG {target} :{chunk}"):
                    return False
        return True

    async def join(self, channel: str) -> None:
        if self._connected:
            await self._raw(f"JOIN {channel}")

    async def part(self, channel: str) -> None:
        if self._connected:
            await self._raw(f"PART {channel}")

    # ------------------------------------------------------------------ #
    # Connection loop
    # ------------------------------------------------------------------ #

    async def _connect_loop(self) -> None:
        while self._running:
            try:
                await self._connect()
            except Exception as exc:
                log.error("[%s] Connection error: %s", self.name, exc)
            finally:
                self._connected = False
                if self._writer:
                    self._writer.close()
                    self._writer = None

            if not self._running:
                break

            log.info("[%s] Reconnecting in %ds", self.name, self._backoff)
            await asyncio.sleep(self._backoff)
            self._backoff = min(self._backoff * 2, _BACKOFF_MAX)

    async def _connect(self) -> None:
        cfg = self.cfg
        log.info("[%s] Connecting to %s:%d (tls=%s)", self.name, cfg.host, cfg.port, cfg.tls)

        ssl_ctx: ssl.SSLContext | bool = False
        if cfg.tls:
            ssl_ctx = ssl.create_default_context()

        bind_args = {}
        if cfg.bind:
            # Only resolve the host to addresses of the same family as bind
            bind_args = {
                "local_addr": (cfg.bind, 0),
                "family": socket.AF_INET6 if ":" in cfg.bind else socket.AF_INET,
            }

        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(cfg.host, cfg.port, ssl=ssl_ctx, **bind_args),
            timeout=30,
        )
        self._writer = writer
        self._registered = False
        self._sasl_requested = False
        self._nick_attempt = 0
        self.nick = cfg.nick

        # Enable TCP keepalives so NAT/firewall middleboxes don't silently
        # drop idle connections (common with ircd-hybrid networks).
        sock = writer.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)

        log.info("[%s] TCP connected", self.name)

        await self._begin_registration()
        ping_task = asyncio.create_task(self._ping_loop(cfg.host), name=f"ping-{self.name}")
        self._events = asyncio.Queue()
        event_task = asyncio.create_task(self._event_loop(), name=f"events-{self.name}")
        try:
            await self._read_loop(reader)
        finally:
            for task in (ping_task, event_task, self._post_connect_task):
                if task:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            self._post_connect_task = None
            # We can't see QUITs while disconnected, so don't keep sessions
            await self.session_clear_handler(self.name, None)

    async def _begin_registration(self) -> None:
        cfg = self.cfg
        if cfg.auth_method == "sasl":
            await self._raw("CAP REQ :sasl")
        else:
            await self._send_nick_user()

    async def _send_nick_user(self) -> None:
        await self._raw(f"NICK {self.cfg.nick}")
        await self._raw(f"USER {self.cfg.nick} 0 * :{self.cfg.nick}")

    # ------------------------------------------------------------------ #
    # Read loop & line dispatch
    # ------------------------------------------------------------------ #

    async def _ping_loop(self, host: str) -> None:
        """Send a PING to the server every _PING_INTERVAL seconds.
        Keeps ircd-hybrid (and other IRCds) from timing out idle connections.
        We don't track PONG replies — the read loop's _TIMEOUT handles dead connections.
        """
        await asyncio.sleep(_PING_INTERVAL)
        while True:
            try:
                await self._raw(f"PING :{host}")
            except Exception:
                return
            await asyncio.sleep(_PING_INTERVAL)

    async def _event_loop(self) -> None:
        """
        Run the message and session handlers. They may wait on paced replies, so
        they run here and the read loop stays free to answer PINGs.
        """
        while True:
            handler, args = await self._events.get()
            try:
                await handler(*args)
            except Exception:
                log.exception("[%s] Error in %s", self.name, handler.__name__)

    async def _read_loop(self, reader: asyncio.StreamReader) -> None:
        while True:
            try:
                data = await asyncio.wait_for(reader.readline(), timeout=_TIMEOUT)
            except asyncio.TimeoutError:
                log.warning("[%s] Read timeout — dropping connection", self.name)
                return
            if not data:
                log.warning("[%s] Connection closed by server", self.name)
                return
            line = data.decode(_ENCODING, errors="replace").rstrip("\r\n")
            if line:
                await self._handle_line(line)

    async def _handle_line(self, line: str) -> None:
        log.debug("[%s] << %s", self.name, line)

        if line.startswith("PING"):
            # Mirror the server's format: "PING :token" → "PONG :token"
            # but "PING token" (ircd-hybrid style) → "PONG token" (no colon)
            rest = line[5:]  # everything after "PING "
            await self._raw(f"PONG {rest}")
            return

        parts = line.split()
        if len(parts) < 2:
            return

        if parts[0].startswith(":"):
            prefix = parts[0][1:]
            command = parts[1].upper()
            params = parts[2:]
        else:
            prefix = ""
            command = parts[0].upper()
            params = parts[1:]

        if command == "CAP":
            await self._handle_cap(params)

        elif command == "AUTHENTICATE":
            await self._handle_authenticate(params)

        elif command == "903":
            log.info("[%s] SASL authentication successful", self.name)
            await self._raw("CAP END")
            await self._send_nick_user()

        elif command in ("904", "905"):
            log.error("[%s] SASL authentication failed (%s) — continuing without it", self.name, command)
            await self._raw("CAP END")
            if not self._registered:
                await self._send_nick_user()

        elif command == "001":
            self._connected = True
            self._registered = True
            self._backoff = _BACKOFF_START
            if params:
                self.nick = params[0]  # the server has the last word on our nick
            log.info("[%s] Registered as %s", self.name, self.nick)
            # Runs as a task so PINGs are still answered while it waits
            self._post_connect_task = asyncio.create_task(
                self._post_connect(), name=f"post-connect-{self.name}"
            )

        elif command == "NICK" and prefix and params:
            if prefix.split("!")[0].lower() == self.nick.lower():
                self.nick = params[0].lstrip(":")
                log.info("[%s] Nick is now %s", self.name, self.nick)
            else:
                # Same user@host, so a session follows the new nick
                self._events.put_nowait(
                    (self.session_clear_handler, (self.name, prefix, params[0].lstrip(":")))
                )

        elif command == "421" and len(params) > 1 and params[1].upper() == "NS":
            if self.cfg.auth_method == "nickserv":
                await self._raw(f"NICKSERV IDENTIFY {self.cfg.nickserv_pass}")

        elif command in ("433", "437"):
            reason = "Nick in use" if command == "433" else "Nick unavailable"
            if self._registered:
                # We already have a nick; a later NICK command was refused
                log.warning("[%s] %s, staying as %s", self.name, reason, self.nick)
                return
            # Services can't be reached before registration, so take a fallback
            # nick now; nick_taken_commands run once connected.
            self._nick_attempt += 1
            if self._nick_attempt > _NICK_MAX_ATTEMPTS:
                log.warning("[%s] %s — exhausted nick alternatives, reconnecting", self.name, reason)
                if self._writer:
                    self._writer.close()
                return
            self.nick = f"{self.cfg.nick}_{self._nick_attempt}"
            log.warning("[%s] %s, trying %s", self.name, reason, self.nick)
            await self._raw(f"NICK {self.nick}")

        elif command == "JOIN" and prefix and params:
            if prefix.split("!")[0].lower() == self.nick.lower() and self.joined_handler:
                self._events.put_nowait((self.joined_handler, (self.name, params[0].lstrip(":"))))

        elif command == "PRIVMSG" and prefix:
            self._handle_privmsg(prefix, params)

        elif command == "QUIT" and prefix:
            mask = prefix
            if "!" in mask:
                self._events.put_nowait((self.session_clear_handler, (self.name, mask)))

    # ------------------------------------------------------------------ #
    # CAP / SASL
    # ------------------------------------------------------------------ #

    async def _handle_cap(self, params: list[str]) -> None:
        if len(params) < 2:
            return
        subcommand = params[1].upper()
        caps = " ".join(params[2:]).lstrip(":")

        if subcommand == "ACK" and "sasl" in caps:
            log.debug("[%s] CAP ACK sasl", self.name)
            await self._raw("AUTHENTICATE PLAIN")
            self._sasl_requested = True
        elif subcommand == "NAK":
            log.warning("[%s] CAP NAK: %s — continuing without SASL", self.name, caps)
            await self._raw("CAP END")
            await self._send_nick_user()

    async def _handle_authenticate(self, params: list[str]) -> None:
        if params and params[0] == "+":
            cfg = self.cfg
            payload = f"\0{cfg.sasl_user}\0{cfg.sasl_pass}"
            encoded = base64.b64encode(payload.encode(_ENCODING)).decode(_ENCODING)
            await self._raw(f"AUTHENTICATE {encoded}")

    # ------------------------------------------------------------------ #
    # Post-connect: nick recovery, auth, on-connect commands, joins
    # ------------------------------------------------------------------ #

    async def _post_connect(self) -> None:
        cfg = self.cfg

        # Recover the nick first, so that we identify under the right one
        if self.nick.lower() != cfg.nick.lower() and cfg.nick_taken_commands:
            log.info("[%s] Connected as %s — running nick_taken_commands", self.name, self.nick)
            await self._run_commands(cfg.nick_taken_commands)

        if cfg.auth_method == "nickserv":
            await asyncio.sleep(1)
            # Server-side alias; NICKSERV is tried if the server answers 421
            await self._raw(f"NS IDENTIFY {cfg.nickserv_pass}")

        if cfg.on_connect_commands:
            await asyncio.sleep(cfg.on_connect_delay_sec)
            await self._run_commands(cfg.on_connect_commands)

        await asyncio.sleep(cfg.join_delay)

        # self.cfg, not cfg: a reload may have changed the channel list meanwhile
        for chan in self.cfg.channels:
            await self.join(chan.name)
            log.info("[%s] Joining %s", self.name, chan.name)

    async def _run_commands(self, commands: list[str]) -> None:
        for cmd in commands:
            await self._raw(cmd)
            await asyncio.sleep(0.5)

    # ------------------------------------------------------------------ #
    # PRIVMSG handler
    # ------------------------------------------------------------------ #

    def _handle_privmsg(self, mask: str, params: list[str]) -> None:
        if not params:
            return
        target = params[0]
        text = " ".join(params[1:]).lstrip(":")
        if text.startswith("\x01"):  # CTCP, ACTION
            return
        if self._events.qsize() >= _MAX_PENDING:
            log.warning("[%s] Too many messages, ignoring one from %s", self.name, mask)
            return
        if target.lower() == self.nick.lower():
            # Private message to the bot
            self._events.put_nowait((self.pm_handler, (self.name, mask, text)))
        elif target.startswith(("#", "&", "+", "!")) and self.channel_handler:
            # Channel message
            self._events.put_nowait((self.channel_handler, (self.name, target, mask, text)))

    # ------------------------------------------------------------------ #
    # Raw send
    # ------------------------------------------------------------------ #

    async def _raw(self, line: str) -> bool:
        if self._writer is None:
            return False
        # Song titles etc. come from outside: never let them start a new command
        line = line.replace("\r", " ").replace("\n", " ").replace("\0", "")
        log.debug("[%s] >> %s", self.name, line)
        try:
            self._writer.write((line + "\r\n").encode(_ENCODING))
            await self._writer.drain()
        except Exception as exc:
            log.error("[%s] Send error: %s", self.name, exc)
            return False
        return True
