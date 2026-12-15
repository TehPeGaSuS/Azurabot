# azurabot

An IRC bot that announces now-playing information from an [AzuraCast](https://www.azuracast.com/) radio station via webhooks. Supports multiple IRC networks simultaneously, per-channel announce modes, and live control via IRC private messages.

---

## Requirements

- Python **3.11+**
- An AzuraCast instance with webhook support enabled
- A publicly reachable HTTP endpoint for the webhook receiver (or a local tunnel like ngrok during development)

---

## Installation

### 1. Clone the repository

```bash
git clone https://github.com/youruser/azurabot.git
cd azurabot
```

### 2. Create and activate a virtual environment

```bash
python3 -m venv .venv
source .venv/bin/activate      # Linux / macOS
# .venv\Scripts\activate       # Windows
```

### 3. Install dependencies

```bash
pip install -r requirements.txt
```

---

## Configuration

Copy the example config and edit it:

```bash
cp config.example.toml config.toml
chmod 600 config.toml
$EDITOR config.toml
```

### config.toml reference

```toml
[azuracast]
# Now Playing API URL used as a fallback for !np/!next when the bot has
# just started and no webhook event has been received yet.
# Leave empty to disable the fallback.
nowplaying_url = "https://your-azuracast.example.com/api/nowplaying/your_shortcode"

[webhook]
host   = "0.0.0.0"   # Interface to bind the HTTP receiver
port   = 8080         # Port AzuraCast will POST to
secret = "changeme"   # Must match the secret set in AzuraCast

[database]
path = "bot.db"       # SQLite file for runtime state (created automatically)

[owner]
nickname = "YourNick"     # Your bot-local owner nickname
password = "yourpassword" # Password for /msg bot identify <nick> <pass>

[announce]
# Available variables: {radio_name} {artist} {title} {listeners} {dj_name} {song_id}
# mIRC color codes are supported using \xNN notation — use SINGLE quotes here
# so TOML passes the backslashes through. Double quotes would cause a parse error.
format = '\x02[{radio_name}]\x02 Now Playing: \x02{artist} - {title}\x02 | \x0312{listeners} listeners\x03 | DJ: {dj_name}'

dedup_window_sec    = 60    # Ignore duplicate song_id within this window
prune_interval_sec  = 3600  # How often to prune old announce log entries
prune_older_than_sec = 300  # Delete log entries older than this

[announce.fallbacks]
dj_name = "Auto DJ"
artist  = "Unknown Artist"
title   = "Unknown Title"

[commands]
trigger      = "!"
# np_format defaults to the announce format above if not set
# next_format supports: {artist}, {title}, {text}, {radio_name}
next_format = 'Next up: \x02{artist} - {title}\x02'
```

#### Networks and channels

The config file is the only place where networks and channels are defined. The database just remembers when each channel last got an announcement.

Add one `[networks.<name>]` section per IRC server, with its channels in a `channels` list. Each `{ ... }` entry must stay on one line. Names with dots or spaces need quotes: `[networks."irc.example.net"]`.

```toml
# SASL PLAIN
[networks.Libera]
host        = "irc.libera.chat"
port        = 6697
tls         = true
nick        = "mybot"
auth_method = "sasl"
sasl_user   = "mybot"
sasl_pass   = "secret"
channels = [
  { name = "#radio" },
]

# NickServ IDENTIFY
[networks.SomeNet]
host          = "irc.somenet.org"
port          = 6697
tls           = true
nick          = "mybot"
auth_method   = "nickserv"
nickserv_pass = "secret"
channels = [
  { name = "#radio", mode = "hourly" },
]

# Custom commands
[networks.DALnet]
host = "irc.dal.net"
port = 6697
tls  = true
nick = "mybot"
on_connect_delay_sec = 2
on_connect_commands  = [
  "NICKSERV IDENTIFY secret",
  "MODE mybot +x",
]
nick_taken_commands = [
  "NICKSERV RECOVER mybot secret",
  "NICK mybot",
]
channels = [
  { name = "#chat", mode = "30m", listeners = false, dj = false },
]
```

| Network option | Default | Description |
|---|---|---|
| `host`, `nick` | required | Server address and bot nick. |
| `port` | `6667` | |
| `tls` | `false` | |
| `bind` | none | Local IPv4 or IPv6 address to connect from. The server must have an address of the same type. |
| `auth_method` | `"none"` | `sasl` (with `sasl_user`, `sasl_pass`), `nickserv` (with `nickserv_pass`) or `none`. |
| `on_connect_commands` | `[]` | Raw IRC commands sent once connected, before joining channels. Work with any `auth_method`. |
| `on_connect_delay_sec` | `2.0` | Wait before sending `on_connect_commands`. |
| `join_delay_sec` | `5`, or `0` with `sasl` | Wait before joining channels, after authenticating and sending `on_connect_commands`, so that services can log the bot in first. |
| `nick_taken_commands` | `[]` | Raw IRC commands to get the nick back. If the nick is in use, the bot connects as `mybot_1` (then `_2`, `_3`) and sends these before authenticating. |

| Channel option | Default | Description |
|---|---|---|
| `name` | required | Channel name, including the `#`. |
| `mode` | `"live"` | See [Announce modes](#announce-modes). |
| `listeners` | `true` | Show the listener count. |
| `dj` | `true` | Show the DJ name. |
| `enabled` | `true` | Announce songs. The bot joins the channel and answers `!np`/`!next` either way. |

With `listeners` or `dj` off, the part of the announce format between `|` separators that contains `{listeners}` or `{dj_name}` is left out.

#### Announce modes

| Mode | Behaviour |
|---|---|
| `live` | Announce on every song change immediately. |
| `hourly` | Alias for `1h`. |
| `Xm` | Announce at most once every X minutes, only if the song changed. |
| `Xh` | Announce at most once every X hours, only if the song changed. |

When the bot joins a channel it has never announced to, it posts the current song right away, whatever the mode. This needs `nowplaying_url` unless a webhook has already arrived. The last announce time is kept in the database, so restarts don't reset the interval.

### Upgrading from the old config format

Older versions used `[[networks]]` blocks and kept channels in the database. The bot refuses to start with that format. To convert:

1. Run `python export_channels.py bot.db` to print your existing channels as config entries.
2. Turn each `[[networks]]` block into `[networks.<name>]`, drop its `name` and `home_channel` lines, and paste its `channels` list into it.
3. Replace `auth_method = "on_connect"` with `"none"`.

---

## AzuraCast webhook setup

1. In your AzuraCast admin panel, go to **Station → Webhooks → Add Webhook**.
2. Choose **Generic/Custom (HTTP POST)**.
3. Set the URL to: `http://your-server:8080/webhook?secret=changeme`
4. Enable the **Song Changed** trigger.
5. Save.

---

## Running the bot

```bash
# With the default config.toml
python main.py

# With a custom config path
python main.py /path/to/other.toml
```

The database path in `[database]` is resolved relative to the config file's location, so `bot.db` always lives next to your config regardless of what directory you launch from.

To run as a background service, use `systemd`, `supervisord`, or `screen`/`tmux`.

### Example systemd unit

```ini
[Unit]
Description=azurabot IRC radio announcer
After=network.target

[Service]
Type=simple
User=youruser
WorkingDirectory=/opt/azurabot
ExecStart=/opt/azurabot/.venv/bin/python main.py
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
```

### Reloading config without restarting

Send `SIGHUP` to reload `config.toml` live:

```bash
kill -HUP $(pgrep -f "python main.py")
```

The new config is compared with the running state:

- Networks are connected, disconnected or, if their own settings changed, reconnected.
- If only the channel list changed, channels are joined or left without reconnecting.
- Formats, announce settings, the owner login and the webhook secret are swapped in place.
- The webhook `host`/`port` and `[database]` need a restart.

If the new file has an error, the bot logs it and keeps running with the old config. See also the `reload` PM command below.

---

## Owner authentication

The bot uses its own password system — no dependency on NickServ being present.

From any IRC client, PM the bot:

```
/msg mybot identify YourNick yourpassword
```

Your session is tied to your `nick!user@host` mask and lives until you or the bot disconnect, your user or host changes, or you explicitly log out. It follows you if you only change nick:

```
/msg mybot logout
```

After **3 failed attempts**, your host is locked out for **10 minutes**.

---

## PM commands

All commands are sent as private messages to the bot. You must be authenticated first.

Channels are added, removed and configured in the config file, followed by `reload`.

### Channels

| Command | Description |
|---|---|
| `list` | List all channels across all networks. |
| `info <#channel> [network]` | Show full details for a channel. |
| `enable <#channel> [network]` | Resume announcements until the next reload or restart. |
| `disable <#channel> [network]` | Pause announcements until the next reload or restart. |

### Testing & diagnostics

| Command | Description |
|---|---|
| `test <#channel> [network]` | Send a test announcement using the last received song (or a dummy if none yet). |
| `status` | Webhook server health, queue depth, time of last event. |
| `netstatus` | Connection status of all IRC networks. |
| `reconnect <network>` | Force-disconnect and reconnect a specific network. |
| `reload` | Reload the config file and apply network and channel changes live. |
| `help` | Show the full command list. |

### Notes on `[network]`

It can be left out if `#channel` is configured on only one network. Otherwise the bot asks you to add it, e.g.:

```
info #radio Libera
disable #radio DALnet
```

---

## Channel commands

The following commands can be used by anyone in a configured channel. Each command is suppressed per channel if the song hasn't changed since the last reply — the current song acts as the natural cooldown. The bot only responds in channels listed in the config.

| Command | Description |
|---|---|
| `!np` / `!nowplaying` | Show the currently playing song. Falls back to a live AzuraCast API poll if no webhook event has been received yet (requires `nowplaying_url` to be set). |
| `!next` | Show the next queued song. Same fallback behaviour as `!np`. |

---

## Project structure

```
azurabot/
├── main.py                 Entry point, signal handling, reload orchestration
├── config.py               TOML loader + dataclasses
├── db.py                   SQLite schema + async helpers
├── webhook.py              aiohttp receiver, parses AzuraCast payload, API fallback fetch
├── dispatcher.py           Queue consumer, announce mode logic, dedup
├── announcer.py            Format string renderer (mIRC colors)
├── irc/
│   ├── client.py           Pure asyncio IRC client per network, auth, reconnect
│   └── manager.py          Manages all clients, live network diffing on reload
├── commands/
│   ├── pm_commands.py      Owner PM command parser + handlers
│   └── channel_commands.py Public channel commands (!np, !next)
├── export_channels.py      Prints channels from an old bot.db as config entries
├── requirements.txt
├── config.example.toml     Example config (copy to config.toml and edit)
└── README.md
```

---

## Security notes

- The bot only sees you quit or change nick if you share a channel with it. If you don't, use `logout` when you are done.
- The webhook `secret` prevents unauthorized parties from triggering announcements. Always set it and keep it out of version control.
- The owner `password` is stored in `config.toml` in plaintext — restrict file permissions (`chmod 600 config.toml`).
- Bot sessions are in-memory and reset on restart — you will need to re-identify after a bot restart.
- `config.toml` should **not** be committed to a public repository. It is already in `.gitignore`.

---

## License

MIT
