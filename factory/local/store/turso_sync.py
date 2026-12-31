#!/usr/bin/env python3
"""Hourly sync of the local factory store to Turso (rotisserie#762).

Only rows that differ from the last successful push are sent. If cloud jobs
fell back to Turso (they leave a `factory_fallback` row there), their changes
are first copied back into the local store. To
restore, load `turso db shell rotisserie-factory .dump` into a new SQLite file.
"""

import base64
import fcntl
import json
import os
import sqlite3
import sys
import tempfile
import urllib.request
from pathlib import Path

LIVE = os.environ.get("STORE_LIVE", "/mnt/bigdata/factory-store/sqld/data.sqld/dbs/default/data")
MIRROR = Path(os.environ.get("STORE_MIRROR", "/mnt/extra/josh/local-factory/store-backups/turso-mirror.sqlite"))
LOCAL_URL = os.environ.get("STORE_LOCAL_URL", "http://127.0.0.1:18090/v2/pipeline")
EVENTS = "factory_state_events"
PAGE = 2000
# Rebuildable from GitHub and large: the table is created on Turso, its rows stay here.
LOCAL_ONLY = {"factory_github_delivery"}
URL = os.environ.get("STORE_TURSO_URL", "https://rotisserie-factory-joshclwren.aws-us-east-1.turso.io/v2/pipeline")
TOKEN = Path(os.environ.get("STORE_TURSO_TOKEN_FILE", Path.home() / ".config/factory-store-turso.token"))  # this database only, no expiry
BATCH_BYTES = 200_000


def run(url: str, sql: str, token: str = "") -> list:
    """Run one statement and return its rows."""
    body = {"requests": [{"type": "execute", "stmt": {"sql": sql}}, {"type": "close"}]}
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, json.dumps(body).encode(), headers)
    with urllib.request.urlopen(request, timeout=300) as response:
        result = json.load(response)["results"][0]
    if result["type"] != "ok":
        sys.exit(f"{url.split('/')[2]} failed: {result['error']['message'][:800]}")
    return [tuple(map(decode, row)) for row in result["response"]["result"]["rows"]]


def decode(cell: dict) -> object:
    if cell["type"] == "null":
        return None
    if cell["type"] == "integer":
        return int(cell["value"])
    if cell["type"] == "blob":
        return base64.b64decode(cell["base64"] + "==")
    return cell["value"]


def turso(sql: str) -> list:
    return run(URL, sql, TOKEN.read_text().strip() if TOKEN.exists() else "")


def fell_back() -> bool:
    if not turso("select 1 from sqlite_master where name = 'factory_fallback'"):
        return False
    return bool(turso("select 1 from factory_fallback"))


def columns(db: sqlite3.Connection, table: str) -> tuple[list[str], list[int]]:
    info = db.execute(f'pragma table_info("{table}")').fetchall()
    keys = [c[0] for c in sorted(info, key=lambda c: c[5]) if c[5]]
    if not keys:
        sys.exit(f"{table} has no primary key")
    return [f'"{c[1]}"' for c in info], keys


def turso_rows(table: str, names: list[str], where: str = "") -> list[tuple]:
    found: list[tuple] = []
    while True:
        page = turso(f'select {",".join(names)} from "{table}" {where} order by rowid limit {PAGE} offset {len(found)}')
        found += page
        if len(page) < PAGE:
            return found


def copy_back(mirror: sqlite3.Connection) -> None:
    """Apply to the local store what cloud jobs changed on Turso since the last push."""
    applied = removed = 0
    for table in (n for n, (kind, _) in schema(mirror).items() if kind == "table" and n not in LOCAL_ONLY):
        names, keys = columns(mirror, table)
        listed = ",".join(names)
        if table == EVENTS:
            # Both sides number events themselves, so let the local store renumber.
            top = mirror.execute(f"select coalesce(max(id), 0) from {EVENTS}").fetchone()[0]
            skip = names.index('"id"')
            fields = ",".join(n for n in names if n != '"id"')
            for row in turso_rows(table, names, f"where id > {int(top)}"):
                values = ",".join(literal(v) for i, v in enumerate(row) if i != skip)
                run(LOCAL_URL, f"INSERT OR IGNORE INTO {EVENTS} ({fields}) VALUES ({values})")
                applied += 1
            continue
        before = rows(mirror, table, keys)
        now = {tuple(row[i] for i in keys): row for row in turso_rows(table, names)}
        values = [f"({','.join(map(literal, row))})" for key, row in now.items() if before.get(key) != row]
        gone = [f"({','.join(map(literal, key))})" for key in before if key not in now]
        where = ",".join(names[i] for i in keys)
        statements = list(batches(f'DELETE FROM "{table}" WHERE ({where}) IN (VALUES ', gone, ")"))
        statements += batches(f'INSERT OR REPLACE INTO "{table}" ({listed}) VALUES ', values)
        for statement in statements:
            run(LOCAL_URL, statement)
        applied += len(values)
        removed += len(gone)
    # Cleared last, so a failed copy is tried again next run.
    turso("DELETE FROM factory_fallback")
    print(f"copied back from Turso: {applied} rows applied, {removed} removed")


def literal(value: object) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, str):
        return f"CAST(X'{value.encode().hex()}' AS TEXT)"
    if isinstance(value, bytes):
        return f"X'{value.hex()}'"
    return repr(value)


def schema(db: sqlite3.Connection) -> dict[str, tuple[str, str]]:
    query = "select name, type, sql from sqlite_master where sql is not null and name not like 'sqlite_%'"
    return {name: (kind, sql) for name, kind, sql in db.execute(query)}


def rows(db: sqlite3.Connection, table: str, keys: list[int]) -> dict[tuple, tuple]:
    return {tuple(row[i] for i in keys): row for row in db.execute(f'select * from "{table}"')}


def batches(head: str, items: list[str], tail: str = ""):
    chunk: list[str] = []
    size = 0
    for item in items:
        chunk.append(item)
        size += len(item)
        if size >= BATCH_BYTES:
            yield f"{head}{','.join(chunk)}{tail};\n"
            chunk, size = [], 0
    if chunk:
        yield f"{head}{','.join(chunk)}{tail};\n"


def main() -> None:
    os.umask(0o077)
    if not MIRROR.exists():
        sys.exit("no mirror: load a Turso .dump into it first")
    lock = (MIRROR.parent / "turso-sync.lock").open("w")
    fcntl.flock(lock, fcntl.LOCK_EX)  # the boot recovery and the timer must not overlap
    if fell_back():
        mirror = sqlite3.connect(f"file:{MIRROR}?mode=ro", uri=True)
        copy_back(mirror)
        mirror.close()
    with tempfile.TemporaryDirectory(dir=MIRROR.parent) as work:
        snap_path = Path(work) / "snapshot.sqlite"
        live = sqlite3.connect(f"file:{LIVE}?mode=ro", uri=True, timeout=60)
        snap = sqlite3.connect(snap_path)
        live.backup(snap)
        live.close()
        if snap.execute("pragma quick_check").fetchone()[0] != "ok":
            sys.exit("snapshot failed its integrity check")
        mirror = sqlite3.connect(f"file:{MIRROR}?mode=ro", uri=True)
        new, old = schema(snap), schema(mirror)

        def shape(sql: str) -> str:
            return " ".join(sql.replace('"', "").replace("IF NOT EXISTS", "").split())

        changed = [n for n in new if n in old and shape(new[n][1]) != shape(old[n][1])]
        if changed:
            sys.exit(f"table definitions changed, migrate Turso first: {changed}")
        added = sorted((n for n in new if n not in old), key=lambda n: new[n][0] != "table")
        deletes: list[str] = []
        inserts: list[str] = []
        sent = removed = 0
        for table in (n for n, (kind, _) in new.items() if kind == "table" and n not in LOCAL_ONLY):
            all_names, keys = columns(snap, table)
            names = ",".join(all_names[i] for i in keys)
            now = rows(snap, table, keys)
            before = rows(mirror, table, keys) if table in old else {}
            upsert = [key for key, row in now.items() if before.get(key) != row]
            # Clear changed keys before inserting so a moved unique value cannot collide.
            drop = [key for key in before if before[key] != now.get(key)]
            gone = [f"({','.join(map(literal, key))})" for key in drop]
            deletes += batches(f'DELETE FROM "{table}" WHERE ({names}) IN (VALUES ', gone, ")")
            values = [f"({','.join(map(literal, now[key]))})" for key in upsert]
            inserts += batches(f'INSERT OR REPLACE INTO "{table}" VALUES ', values)
            sent += len(upsert)
            removed += sum(1 for key in before if key not in now)
        for statement in [new[n][1] for n in added] + deletes + inserts:
            turso(statement)
        want = snap.execute("select max(id) from factory_state_events").fetchone()[0]
        got = turso("select max(id) from factory_state_events")[0][0]
        if got != want:
            sys.exit(f"Turso is at event {got}, expected {want}; mirror left unchanged")
        mirror.close()
        snap.close()
        snap_path.replace(MIRROR)
        print(f"synced: {sent} rows written, {removed} removed, latest event {want}")


if __name__ == "__main__":
    main()
