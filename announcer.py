"""
announcer.py — Formats SongEvents into IRC messages using the config
format string and sends them to channels.
"""

from __future__ import annotations

import logging
import re

from config import AnnounceConfig, ChannelConfig
from webhook import SongEvent

log = logging.getLogger(__name__)


def _drop_segments(fmt: str, variable: str) -> str:
    """
    Remove the '|'-separated segments of fmt that use {variable}.
    If that would leave nothing, only the variable itself is removed.
    """
    # Also matches {variable:>3}, {variable!s} and the like
    placeholder = re.compile(r"\{" + variable + r"(?=[}:!.\[])[^}]*\}")
    segments = fmt.split("|")
    kept = [s for s in segments if not placeholder.search(s)]
    if len(kept) == len(segments):
        return fmt
    if not kept:
        return placeholder.sub("", fmt)
    return "|".join(kept).strip(" ")


def format_message(event: SongEvent, cfg: AnnounceConfig, chan: ChannelConfig) -> str:
    """Render the announce format string for a channel, applying fallbacks for empty fields."""
    fmt = cfg.format
    if not chan.listeners:
        fmt = _drop_segments(fmt, "listeners")
    if not chan.dj:
        fmt = _drop_segments(fmt, "dj_name")

    fb = cfg.fallbacks

    variables = {
        "radio_name":  event.radio_name or fb.__dict__.get("radio_name", "Radio"),
        "artist":      event.artist     or fb.artist,
        "title":       event.title      or fb.title,
        "text":        event.text       or f"{event.artist} - {event.title}",
        "listeners":   str(event.listeners),
        "dj_name":     event.dj_name    or fb.dj_name,
        "song_id":     event.song_id,
        "station_url": event.station_url,
    }

    try:
        return fmt.format(**variables)
    except (KeyError, IndexError, ValueError, AttributeError) as exc:
        log.error("Invalid announce format: %r", exc)
        # Return a safe fallback
        return f"Now Playing: {variables['artist']} - {variables['title']}"
