"""
config.py — Load and validate config.toml into dataclasses.
config.toml is the single source of truth for networks, channels and all
settings. The database only holds runtime state (see db.py).
"""

from __future__ import annotations

import ipaddress
import re
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Literal


AuthMethod = Literal["sasl", "nickserv", "none"]
AUTH_METHODS = ("sasl", "nickserv", "none")

_INTERVAL_RE = re.compile(r"^(\d+)([mh])$")


def parse_mode(mode: str) -> int:
    """
    Minimum number of seconds between announcements for an announce mode.
    'live' is 0, 'hourly' is an alias for '1h'. Raises ValueError if invalid.
    """
    if mode == "live":
        return 0
    if mode == "hourly":
        return 3600
    m = _INTERVAL_RE.match(mode)
    if not m:
        raise ValueError(f"invalid mode '{mode}' (use live, hourly, Xm or Xh)")
    return int(m.group(1)) * (60 if m.group(2) == "m" else 3600)


@dataclass
class WebhookConfig:
    host: str = "0.0.0.0"
    port: int = 8080
    secret: str = ""


@dataclass
class DatabaseConfig:
    path: str = "bot.db"


@dataclass
class OwnerConfig:
    nickname: str = ""
    password: str = ""


@dataclass
class AnnounceFallbacks:
    dj_name: str = "Auto DJ"
    artist: str = "Unknown Artist"
    title: str = "Unknown Title"


@dataclass
class AnnounceConfig:
    format: str = "\x02[{radio_name}]\x02 Now Playing: \x02{artist} - {title}\x02 | {listeners} listeners | DJ: {dj_name}"
    dedup_window_sec: int = 60
    prune_interval_sec: int = 3600
    prune_older_than_sec: int = 300
    fallbacks: AnnounceFallbacks = field(default_factory=AnnounceFallbacks)


@dataclass
class AzuracastConfig:
    nowplaying_url: str = ""


@dataclass
class CommandsConfig:
    trigger: str = "!"
    np_format: str = ""   # defaults to announce format if empty
    next_format: str = "Next up: \x02{artist} - {title}\x02"



@dataclass
class ChannelConfig:
    name: str
    mode: str = "live"
    listeners: bool = True
    dj: bool = True
    enabled: bool = True   # announcements on/off; the channel is joined either way


@dataclass
class NetworkConfig:
    name: str
    host: str
    nick: str
    port: int = 6667
    tls: bool = False
    bind: str = ""   # local IPv4/IPv6 address to connect from
    auth_method: AuthMethod = "none"

    # SASL
    sasl_user: str = ""
    sasl_pass: str = ""

    # NickServ
    nickserv_pass: str = ""

    # Raw commands sent after registration, with any auth_method, before joins
    on_connect_commands: list[str] = field(default_factory=list)
    on_connect_delay_sec: float = 2.0

    # Wait before joining channels, so that services can log us in first.
    # None means the default: no wait with SASL, 5 seconds otherwise
    join_delay_sec: float | None = None

    # Raw commands sent once connected, if we had to settle for a fallback nick
    nick_taken_commands: list[str] = field(default_factory=list)

    channels: list[ChannelConfig] = field(default_factory=list)

    @property
    def join_delay(self) -> float:
        if self.join_delay_sec is not None:
            return self.join_delay_sec
        return 0 if self.auth_method == "sasl" else 5

    def get_channel(self, name: str) -> ChannelConfig | None:
        for chan in self.channels:
            if chan.name.lower() == name.lower():
                return chan
        return None


@dataclass
class Config:
    webhook: WebhookConfig
    database: DatabaseConfig
    owner: OwnerConfig
    announce: AnnounceConfig
    commands: CommandsConfig
    azuracast: AzuracastConfig
    networks: list[NetworkConfig]

    def get_network(self, name: str) -> NetworkConfig | None:
        for net in self.networks:
            if net.name.lower() == name.lower():
                return net
        return None

    def get_channel(self, network_name: str, channel: str) -> ChannelConfig | None:
        net = self.get_network(network_name)
        return net.get_channel(channel) if net else None


def _unescape(s: str) -> str:
    """
    Decode \\xNN escape sequences in a string the way Python would.
    This lets config.toml use \\x02, \\x03, etc. for mIRC formatting codes
    without TOML choking on them (TOML doesn't support \\x escapes natively).
    Use TOML literal strings (single quotes) in config so TOML passes the
    backslashes through verbatim, then this function resolves them.
    """
    return s.encode("raw_unicode_escape").decode("unicode_escape")


_ANNOUNCE_VARS = (
    "radio_name", "artist", "title", "text", "listeners", "dj_name", "song_id", "station_url",
)
_NEXT_VARS = ("artist", "title", "text", "radio_name")


def _check_format(where: str, fmt: str, variables: tuple[str, ...]) -> None:
    try:
        fmt.format(**dict.fromkeys(variables, ""))
    except KeyError as exc:
        raise ValueError(f"{where}: unknown variable {{{exc.args[0]}}}") from None
    except (IndexError, ValueError, AttributeError) as exc:
        raise ValueError(f"{where}: {exc}") from None


def _build(cls, raw, where: str):
    """Build a dataclass from a TOML table, rejecting unknown/missing/mistyped keys."""
    if not isinstance(raw, dict):
        raise ValueError(f"{where} must be a table")
    known = {f.name: f for f in fields(cls)}
    unknown = sorted(set(raw) - set(known))
    if unknown:
        raise ValueError(f"{where}: unknown option(s): {', '.join(unknown)}")
    types = {"str": str, "int": int, "bool": bool, "float": (int, float), "float | None": (int, float)}
    for key, value in raw.items():
        ftype = known[key].type
        expected = types.get(ftype)
        if expected and (not isinstance(value, expected)
                         or (isinstance(value, bool) and ftype != "bool")):
            raise ValueError(f"{where}: {key} must be of type {ftype.removesuffix(' | None')}")
        if ftype == "list[str]" and not (
            isinstance(value, list) and all(isinstance(v, str) for v in value)
        ):
            raise ValueError(f"{where}: {key} must be a list of strings")
    try:
        return cls(**raw)
    except TypeError as exc:
        raise ValueError(f"{where}: {exc}") from None


def _load_network(name: str, raw: dict) -> NetworkConfig:
    where = f"[networks.{name}]"
    if not isinstance(raw, dict):
        raise ValueError(f"{where} must be a table")
    raw = dict(raw)
    if "home_channel" in raw:
        raise ValueError(
            f"{where}: home_channel no longer exists; "
            f"add it to the network's channels list"
        )
    if raw.get("auth_method") == "on_connect":
        raise ValueError(
            f'{where}: auth_method "on_connect" no longer exists; use "none" '
            "(on_connect_commands now run with any auth_method)"
        )
    if "name" in raw:
        raise ValueError(f"{where}: remove 'name', it comes from the section header")

    channels_raw = raw.pop("channels", [])
    if not isinstance(channels_raw, list):
        raise ValueError(f"{where}: channels must be a list: channels = [ {{ name = \"#channel\" }}, ]")

    net = _build(NetworkConfig, {"name": name, **raw}, where)
    if net.auth_method not in AUTH_METHODS:
        raise ValueError(f"{where}: auth_method must be one of: {', '.join(AUTH_METHODS)}")

    if net.bind:
        try:
            ipaddress.ip_address(net.bind)
        except ValueError:
            raise ValueError(f"{where}: bind must be an IPv4 or IPv6 address") from None

    for c in channels_raw:
        chan = _build(ChannelConfig, c, f"{where} channels")
        if not chan.name.startswith(("#", "&", "+", "!")) or re.search(r"[\s,]", chan.name):
            raise ValueError(f"{where}: invalid channel name '{chan.name}'")
        if net.get_channel(chan.name):
            raise ValueError(f"{where}: channel {chan.name} is listed twice")
        try:
            parse_mode(chan.mode)
        except ValueError as exc:
            raise ValueError(f"{where}: {chan.name}: {exc}") from None
        net.channels.append(chan)
    return net


def load(path: str | Path = "config.toml") -> Config:
    with open(path, "rb") as f:
        raw = tomllib.load(f)

    known = {f.name for f in fields(Config)}
    unknown = sorted(set(raw) - known)
    if unknown:
        raise ValueError(f"Unknown section(s) or option(s): {', '.join(unknown)}")

    webhook = _build(WebhookConfig, raw.get("webhook", {}), "[webhook]")
    database = _build(DatabaseConfig, raw.get("database", {}), "[database]")
    owner = _build(OwnerConfig, raw.get("owner", {}), "[owner]")

    announce_raw = raw.get("announce", {})
    fallbacks_raw = announce_raw.pop("fallbacks", {})
    fallbacks = _build(AnnounceFallbacks, fallbacks_raw, "[announce.fallbacks]")

    # Unescape \xNN sequences in the format string so mIRC codes work.
    # config.toml must use single-quoted (literal) strings for the format:
    #   format = '\x02[{radio_name}]\x02 Now Playing: \x02{artist} - {title}\x02'
    if "format" in announce_raw:
        announce_raw["format"] = _unescape(announce_raw["format"])

    announce = _build(AnnounceConfig, announce_raw, "[announce]")
    announce.fallbacks = fallbacks

    commands_raw = raw.get("commands", {})
    if "next_format" in commands_raw:
        commands_raw["next_format"] = _unescape(commands_raw["next_format"])
    if "np_format" in commands_raw:
        commands_raw["np_format"] = _unescape(commands_raw["np_format"])
    commands = _build(CommandsConfig, commands_raw, "[commands]")

    azuracast = _build(AzuracastConfig, raw.get("azuracast", {}), "[azuracast]")

    networks_raw = raw.get("networks", {})
    if isinstance(networks_raw, list):
        raise ValueError(
            "[[networks]] is the old config format. Use one [networks.<name>] section "
            "per network, with a channels = [ { name = \"#channel\" }, ] list in it. "
            "export_channels.py prints the channels stored in your old bot.db."
        )
    networks = [_load_network(name, n) for name, n in networks_raw.items()]
    names = [n.name.lower() for n in networks]
    if len(names) != len(set(names)):
        raise ValueError("Two networks have the same name (names are case-insensitive)")

    _check_format("[announce] format", announce.format, _ANNOUNCE_VARS)
    _check_format("[commands] np_format", commands.np_format, _ANNOUNCE_VARS)
    _check_format("[commands] next_format", commands.next_format, _NEXT_VARS)

    if not networks:
        raise ValueError("No networks defined in config.toml")

    if not owner.nickname or not owner.password:
        raise ValueError("[owner] nickname and password must be set in config.toml")

    return Config(
        webhook=webhook,
        database=database,
        owner=owner,
        announce=announce,
        commands=commands,
        azuracast=azuracast,
        networks=networks,
    )
