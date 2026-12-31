#!/usr/bin/env python3
"""Hourly verified snapshot of the local factory store. Keeps the newest 24."""

import gzip
import os
import shutil
import sqlite3
import time
from pathlib import Path

SOURCE = Path(os.environ.get("STORE_LIVE", "/mnt/bigdata/factory-store/sqld/data.sqld/dbs/default/data"))
OUT = Path(os.environ.get("STORE_BACKUP_DIR", "/mnt/extra/josh/local-factory/store-backups"))
KEEP = int(os.environ.get("STORE_BACKUP_KEEP", "24"))

OUT.mkdir(parents=True, exist_ok=True)
partial = OUT / "partial.sqlite"
partial.unlink(missing_ok=True)
source = sqlite3.connect(f"file:{SOURCE}?mode=ro", uri=True)
target = sqlite3.connect(partial)
source.backup(target)
source.close()
if target.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
    raise SystemExit("snapshot failed its integrity check")
rows = target.execute("SELECT count(*) FROM factory_state_events").fetchone()[0]
target.close()
final = OUT / f"store-{time.strftime('%Y%m%d%H%M')}.sqlite.gz"
with partial.open("rb") as raw, gzip.open(f"{final}.tmp", "wb") as packed:
    shutil.copyfileobj(raw, packed)
Path(f"{final}.tmp").chmod(0o600)
Path(f"{final}.tmp").rename(final)
partial.unlink()
for old in sorted(OUT.glob("store-*.sqlite.gz"))[:-KEEP]:
    old.unlink()
print(f"{final.name}: {final.stat().st_size} bytes, {rows} state events")
