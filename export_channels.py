"""
export_channels.py — Print the channels stored in an old bot.db as TOML.

Channels used to live in the database; they are now part of config.toml.
Paste each channels list into the matching [networks.<name>] section.

Usage: python export_channels.py [bot.db]
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
from itertools import groupby
from pathlib import Path


def main() -> None:
    path = Path(sys.argv[1] if len(sys.argv) > 1 else "bot.db").resolve()
    if not path.is_file():
        sys.exit(f"No such file: {path}")
    db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        rows = db.execute("SELECT * FROM channels ORDER BY network_name, channel").fetchall()
    except sqlite3.OperationalError as exc:
        sys.exit(f"Could not read channels from {path}: {exc}")
    finally:
        db.close()

    for net, channels in groupby(rows, key=lambda row: row["network_name"]):
        key = net if re.fullmatch(r"[A-Za-z0-9_-]+", net) else json.dumps(net, ensure_ascii=False)
        print(f"[networks.{key}]")
        print("channels = [")
        for row in channels:
            options = [f"name = {json.dumps(row['channel'], ensure_ascii=False)}", f"mode = {json.dumps(row['announce_mode'], ensure_ascii=False)}"]
            for column, option in (("show_listeners", "listeners"), ("show_dj", "dj"), ("enabled", "enabled")):
                if not row[column]:
                    options.append(f"{option} = false")
            print(f"  {{ {', '.join(options)} }},")
        print("]\n")


if __name__ == "__main__":
    main()
