"""
main.py — Entry point. Wires together the webhook server, IRC manager,
dispatcher, and PM command handler, then runs the asyncio event loop.
"""

from __future__ import annotations

import asyncio
import logging
import signal
import sys
from pathlib import Path

import config as cfg_module
from db import Database
from dispatcher import Dispatcher
from irc.manager import IRCManager
from commands.pm_commands import PMCommandHandler
from commands.channel_commands import ChannelCommandHandler
from webhook import WebhookServer, SongEvent

logging.basicConfig(
    stream=sys.stdout,
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)


def _log_config_hints(cfg: cfg_module.Config) -> None:
    """Point out settings that are valid but probably not what the owner wants."""
    if not cfg.webhook.secret:
        log.warning("[webhook] secret is empty: anyone who can reach the webhook can post songs")
    if not cfg.azuracast.nowplaying_url:
        log.warning(
            "The nowplaying_url setting is not set. "
            "The bot will announce songs only when the next webhook triggers it."
        )


async def main() -> None:
    config_path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("config.toml")
    config_path = config_path.resolve()
    log.info("Loading config from %s", config_path)
    try:
        cfg = cfg_module.load(config_path)
    except FileNotFoundError:
        log.error("%s not found. Copy config.example.toml to config.toml and edit it.", config_path)
        sys.exit(1)
    except (OSError, ValueError) as exc:
        log.error("Could not load config: %s", exc)
        sys.exit(1)

    # ── Database ──────────────────────────────────────────────────────────
    db_path = Path(cfg.database.path)
    if not db_path.is_absolute():
        db_path = config_path.parent / db_path
    db = Database(str(db_path))
    await db.connect()

    # ── Shared state ──────────────────────────────────────────────────────
    event_queue: asyncio.Queue[SongEvent] = asyncio.Queue()
    last_event: list[SongEvent | None] = [None]

    _log_config_hints(cfg)

    # ── Webhook server ────────────────────────────────────────────────────
    webhook = WebhookServer(
        queue=event_queue,
        secret=cfg.webhook.secret,
        host=cfg.webhook.host,
        port=cfg.webhook.port,
    )

    # ── Forward declarations for circular wiring ──────────────────────────
    pm_commands: PMCommandHandler | None = None

    async def pm_handler(network_name: str, mask: str, message: str) -> None:
        if pm_commands:
            await pm_commands.handle(network_name, mask, message)

    async def session_clear_handler(network_name: str, mask: str | None, new_nick: str | None = None) -> None:
        if pm_commands:
            pm_commands.clear_session(network_name, mask, new_nick)

    # ── IRC manager ───────────────────────────────────────────────────────
    irc_manager = IRCManager(cfg, pm_handler, session_clear_handler)

    # ── PM command handler ────────────────────────────────────────────────
    pm_commands = PMCommandHandler(
        cfg=cfg,
        db=db,
        irc_manager=irc_manager,
        webhook_server=webhook,
        event_queue=event_queue,
        last_event=last_event,
    )

    # ── Channel command handler ───────────────────────────────────────────
    channel_commands = ChannelCommandHandler(
        cfg=cfg,
        irc_manager=irc_manager,
        last_event=last_event,
    )

    async def channel_handler(network_name: str, channel: str, mask: str, message: str) -> None:
        await channel_commands.handle(network_name, channel, mask, message)

    irc_manager._channel_handler = channel_handler

    # ── Dispatcher ────────────────────────────────────────────────────────
    dispatcher = Dispatcher(
        queue=event_queue,
        db=db,
        cfg=cfg,
        irc_manager=irc_manager,
    )

    async def joined_handler(network_name: str, channel: str) -> None:
        await dispatcher.announce_first(network_name, channel, channel_commands.get_event)

    irc_manager._joined_handler = joined_handler

    # Tap the queue to keep last_event updated
    original_put = event_queue.put

    async def tracking_put(item: SongEvent) -> None:
        last_event[0] = item
        await original_put(item)

    event_queue.put = tracking_put  # type: ignore[method-assign]

    # ── Start everything ──────────────────────────────────────────────────
    log.info("Starting webhook server...")
    try:
        await webhook.start()
    except OSError as exc:
        log.error("Could not start the webhook server: %s", exc)
        await webhook.stop()
        await db.close()
        sys.exit(1)

    log.info("Starting IRC clients...")
    await irc_manager.start()  # fires each client as a background task

    log.info("Starting dispatcher...")
    dispatcher.start()

    log.info("Bot running. Press Ctrl+C to stop.")

    # ── Reload ────────────────────────────────────────────────────────────
    reload_lock = asyncio.Lock()

    async def do_reload() -> dict:
        async with reload_lock:
            log.info("Reloading config from %s", config_path)
            try:
                new_cfg = cfg_module.load(config_path)
            except (OSError, ValueError) as exc:
                log.error("Reload failed, keeping the current config: %s", exc)
                raise
            # Before joining anything, so the dispatcher knows the new channels
            dispatcher.reload(new_cfg)
            summary = await irc_manager.reload(new_cfg)
            channel_commands.reload(new_cfg, removed_networks=summary["removed"])
            pm_commands.reload(new_cfg)  # type: ignore[union-attr]
            webhook.secret = new_cfg.webhook.secret
            _log_config_hints(new_cfg)
            if (new_cfg.webhook.host, new_cfg.webhook.port) != (webhook.host, webhook.port):
                log.warning("The new webhook host/port needs a restart to take effect")
            log.info("Reload complete: %s", summary)
            return summary

    pm_commands.reload_callback = do_reload  # type: ignore[union-attr]

    # ── Shutdown handling ─────────────────────────────────────────────────
    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    def _signal_handler() -> None:
        log.info("Shutdown signal received")
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, _signal_handler)

    sighup_tasks: set[asyncio.Task] = set()

    async def _sighup_reload() -> None:
        try:
            await do_reload()
        except (OSError, ValueError):
            pass  # already logged; keep running with the old config

    def _sighup_handler() -> None:
        log.info("SIGHUP received — scheduling reload")
        sighup_tasks.add(task := asyncio.ensure_future(_sighup_reload()))
        task.add_done_callback(sighup_tasks.discard)

    loop.add_signal_handler(signal.SIGHUP, _sighup_handler)

    await stop_event.wait()

    log.info("Shutting down...")
    await dispatcher.stop()
    await irc_manager.stop()
    await webhook.stop()
    await db.close()
    log.info("Goodbye.")


if __name__ == "__main__":
    asyncio.run(main())
