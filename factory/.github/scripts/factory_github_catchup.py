"""Keep the recorded GitHub deliveries complete and check them against GitHub.

``catch-up`` records all open issues and PRs in one paginated pass. With
``--hook``, also request replay of unsuccessful deliveries. Delivery history
is read in bounded pages, with a durable resumable cursor in the store so an
interrupted scan replays nothing early and loses no failure.
``compare`` prints each open item whose newest recorded state differs from
GitHub, and exits 1 when there is any difference.
"""

import argparse
import json
import re
import subprocess
import time
from collections.abc import Callable, Iterable, Iterator
from datetime import UTC, datetime
from typing import Any, TypedDict
from urllib.parse import parse_qs, urlencode, urlsplit

import factory_libsql as libsql
from factory_github_webhook import valid_repo

PAGE = 50  # payloads are large and the store caps one response
DELIVERY_PAGE = 100  # maximum allowed by GitHub webhook deliveries API
MAX_DELIVERY_PAGES = 25  # bounded per invocation; the durable cursor resumes
MAX_REPLAYS = 20  # bounded per invocation; pending requests persist
REPLAYED_LIMIT = 20_000  # keep dedupe evidence bounded
CURSOR_NAME = "github-hook-catchup"
_LINK_NEXT = re.compile(r'<([^>]+)>\s*;\s*rel="next"')
_LINK_HEADER = re.compile(r"^link:\s*(.+)$", re.I | re.M)
_GONE = re.compile(r"HTTP (?:404|410)\b|Not Found", re.I)


class Delivery(TypedDict):
    id: int
    guid: str
    status_code: int


class State(TypedDict):
    state: str
    labels: list[str]


Api = Callable[[list[str]], str]


def gh(args: list[str]) -> str:
    return subprocess.run(
        ["gh", "api", *args], check=True, capture_output=True, text=True, timeout=120
    ).stdout


def _gone(error: subprocess.CalledProcessError) -> bool:
    detail = f"{error.stderr or ''}\n{error.stdout or ''}"
    return bool(_GONE.search(detail))


def missed(deliveries: Iterable[Delivery]) -> list[int]:
    """One delivery id for each message that no attempt ever delivered."""
    delivered: set[str] = set()
    latest: dict[str, int] = {}
    for delivery in deliveries:
        if 200 <= delivery["status_code"] < 300:
            delivered.add(delivery["guid"])
        latest[delivery["guid"]] = max(delivery["id"], latest.get(delivery["guid"], 0))
    return sorted(number for guid, number in latest.items() if guid not in delivered)


def pages(listed: str) -> Iterator[Delivery]:
    """Every item of gh's concatenated JSON arrays."""
    decoder, at = json.JSONDecoder(), 0
    while at < len(listed.rstrip()):
        page, at = decoder.raw_decode(listed, at)
        yield from page
        while at < len(listed) and listed[at].isspace():
            at += 1


def _next_cursor(link: str) -> str | None:
    """Extract only the opaque cursor for the next page, never a full URL."""
    match = _LINK_NEXT.search(link)
    if not match:
        return None
    values = parse_qs(urlsplit(match.group(1)).query).get("cursor", [])
    return values[0] if values and values[0] else None


def _page(response: str) -> tuple[list[Delivery], str | None]:
    """Decode one ``gh api --include`` response into its page and next cursor."""
    if response.startswith("HTTP/"):
        parts = re.split(r"\r?\n\r?\n", response, maxsplit=1)
        head = parts[0]
        body = parts[1] if len(parts) > 1 else ""
        links = _LINK_HEADER.findall(head)
        next_cursor = _next_cursor(links[-1]) if links else None
    else:
        body, next_cursor = response, None
    decoded = json.loads(body or "[]")
    if not isinstance(decoded, list):
        raise ValueError("webhook delivery page is not a JSON array")
    return decoded, next_cursor


def _load_cursor(store: libsql.Store, repo: str, name: str) -> dict[str, Any]:
    rows = store.read(
        "SELECT detail FROM factory_cursor WHERE repo = :repo AND name = :name",
        {"repo": repo, "name": name},
    )
    if not rows:
        return {}
    detail = json.loads(str(rows[0]["detail"] or "{}"))
    return detail if isinstance(detail, dict) else {}


def _save_cursor(store: libsql.Store, repo: str, name: str, state: dict[str, Any]) -> None:
    store.batch(
        [
            (
                "INSERT INTO factory_cursor (repo, name, cursor_at, updated_at, detail)"
                " VALUES (:repo, :name, :at, unixepoch(), :detail)"
                " ON CONFLICT (repo, name) DO UPDATE SET cursor_at = excluded.cursor_at,"
                " updated_at = excluded.updated_at, detail = excluded.detail",
                {
                    "repo": repo,
                    "name": name,
                    "at": int(time.time()),
                    "detail": json.dumps(state, separators=(",", ":")),
                },
            )
        ]
    )


def _record(
    seen: dict[str, list[Any]], page: Iterable[Delivery], *, after_watermark: int
) -> int:
    """Fold one page into per-guid newest failure state; return its highest id."""
    highest = after_watermark
    for delivery in page:
        number = int(delivery.get("id", 0) or 0)
        highest = max(highest, number)
        if number <= after_watermark:
            continue
        guid = str(delivery.get("guid") or "")
        if not guid:
            continue
        code = int(delivery.get("status_code", 0) or 0)
        delivered = 200 <= code < 300
        existing = seen.get(guid)
        if existing is None or number > int(existing[0]):
            seen[guid] = [number, delivered or bool(existing and existing[1])]
        elif delivered:
            existing[1] = True
    return highest


def delivered_locally(store: libsql.Store, repo: str, guids: Iterable[str]) -> set[str]:
    """Guids already received by this store; those failures need no replay."""
    wanted = sorted({guid for guid in guids if guid})
    found: set[str] = set()
    for at in range(0, len(wanted), 200):
        chunk = wanted[at : at + 200]
        rows = store.read(
            "SELECT delivery_id FROM factory_github_delivery"
            " WHERE repo = :repo AND delivery_id IN (SELECT value FROM json_each(:ids))",
            {"repo": repo, "ids": json.dumps(chunk)},
        )
        found.update(str(row["delivery_id"]) for row in rows)
    return found


def _finish_scan(
    store: libsql.Store | None,
    repo: str,
    state: dict[str, Any],
    *,
    watermark: int,
) -> None:
    seen = state.pop("seen", {})
    state["cursor"] = None
    state["watermark"] = max(int(state.get("watermark", 0) or 0), watermark)
    present = (
        delivered_locally(store, repo, seen)
        if store is not None
        else set()
    )
    replayed = state.setdefault("replayed", {})
    pending: list[list[Any]] = []
    for guid, (number, delivered) in sorted(seen.items(), key=lambda item: int(item[1][0])):
        if delivered or guid in present:
            continue
        if int(replayed.get(guid, 0) or 0) >= int(number):
            continue
        pending.append([int(number), guid])
    state["pending"] = pending
    if len(replayed) > REPLAYED_LIMIT:
        kept = sorted(replayed.items(), key=lambda item: int(item[1] or 0))[-REPLAYED_LIMIT:]
        state["replayed"] = dict(kept)


def catch_up(
    repo: str,
    hook: int,
    api: Api = gh,
    *,
    store: libsql.Store | None = None,
    max_pages: int = MAX_DELIVERY_PAGES,
    max_replays: int = MAX_REPLAYS,
) -> int:
    """Scan failed deliveries in bounded resumable pages, then ask for replays."""
    base = f"repos/{repo}/hooks/{hook}/deliveries"
    name = f"{CURSOR_NAME}:{hook}"
    state = _load_cursor(store, repo, name) if store is not None else {}
    state.setdefault("cursor", None)
    state.setdefault("seen", {})
    state.setdefault("replayed", {})
    state.setdefault("watermark", 0)
    state.setdefault("pending", [])
    watermark = int(state["watermark"] or 0)

    if not state["pending"]:
        for _ in range(max(0, max_pages)):
            cursor = state["cursor"]
            query = {"per_page": DELIVERY_PAGE, "status": "failure"}
            if cursor:
                query["cursor"] = str(cursor)
            response = api(["--include", f"{base}?{urlencode(query)}"])
            page, next_cursor = _page(response)
            # No `-q`: gh's filter rounds these 64-bit ids.
            high = _record(state["seen"], page, after_watermark=watermark)
            if not page or high <= watermark or next_cursor is None:
                _finish_scan(store, repo, state, watermark=high)
            else:
                state["cursor"] = next_cursor
            if store is not None:
                _save_cursor(store, repo, name, state)
            else:
                pass
            if state["cursor"] is None:
                break
        else:
            if state["cursor"] is not None:
                if store is None:
                    raise RuntimeError("catch-up scan needs the store to resume later")
                _save_cursor(store, repo, name, state)
                return 0
        if store is not None and state["cursor"] is not None:
            _save_cursor(store, repo, name, state)
            return 0

    pending: list[list[Any]] = state["pending"]
    sent = 0
    while pending and sent < max_replays:
        number, guid = int(pending[0][0]), str(pending[0][1])
        try:
            api(["--method", "POST", f"{base}/{number}/attempts"])
        except subprocess.CalledProcessError as error:
            if not _gone(error):
                raise
            # GitHub pruned the failed delivery before it could be replayed.
            # Remember it so one forgotten attempt cannot block the queue forever.
            pending.pop(0)
            state["replayed"][guid] = number
            if store is not None:
                _save_cursor(store, repo, name, state)
            continue
        pending.pop(0)
        state["replayed"][guid] = number
        if store is not None:
            _save_cursor(store, repo, name, state)
        sent += 1
    if store is not None and not pending:
        _save_cursor(store, repo, name, state)
    return sent


def open_items(repo: str, api: Api) -> tuple[dict[int, State], dict[int, str]]:
    listed = api(
        [
            "--paginate",
            f"repos/{repo}/issues?state=open&per_page=100",
            "-q",
            ".[]|{number,state,updated_at,labels:[.labels[].name]}",
        ]
    )
    items: dict[int, State] = {}
    updates: dict[int, str] = {}
    for item in map(json.loads, filter(None, listed.splitlines())):
        items[item["number"]] = {"state": item["state"], "labels": sorted(item["labels"])}
        updates[item["number"]] = item.get("updated_at") or ""
    return items, updates


def refresh(store: libsql.Store, repo: str, api: Api = gh) -> int:
    """Replace the entire baseline, including removal of items closed during a gap."""
    started = time.time_ns()
    # Receipt times have second precision. Remember which deliveries already
    # existed in this second without discarding arrivals during pagination.
    prior = store.read(
        "SELECT delivery_id FROM factory_github_delivery"
        " WHERE repo = :repo AND received_at = :second",
        {"repo": repo, "second": started // 1_000_000_000},
    )
    items, updates = open_items(repo, api)
    finished = time.time_ns() // 1_000_000_000
    snapshot = {
        "finished": finished,
        "items": items,
        "updates": updates,
        "prior": [row["delivery_id"] for row in prior],
    }
    store.batch(
        [
            (
                "INSERT INTO factory_github_snapshot (repo, started_ns, inventory)"
                " VALUES (:repo, :started, :items) ON CONFLICT (repo) DO UPDATE SET"
                " started_ns = excluded.started_ns, inventory = excluded.inventory"
                " WHERE excluded.started_ns > factory_github_snapshot.started_ns",
                {"repo": repo, "started": started, "items": json.dumps(snapshot)},
            )
        ]
    )
    return len(items)


def stored(store: libsql.Store, repo: str, since: int = 0) -> Iterator[libsql.Row]:
    after = ""
    while True:
        rows = store.read(
            "SELECT delivery_id, payload FROM factory_github_delivery"
            " WHERE repo = :repo AND received_at >= :since AND delivery_id > :after"
            " AND (json_type(payload, '$.issue.labels') = 'array'"
            " OR json_type(payload, '$.pull_request.labels') = 'array')"
            " ORDER BY delivery_id LIMIT :page",
            {"repo": repo, "since": since, "after": after, "page": PAGE},
        )
        yield from rows
        if len(rows) < PAGE:
            return
        after = str(rows[-1]["delivery_id"])


def recorded(store: libsql.Store, repo: str) -> dict[int, State | None]:
    """Overlay ordered updates; None means another catch-up is needed for this item."""
    # A read-only comparison can run before the receiver upgrades a v12 store.
    version = store.read("SELECT max(version) AS v FROM _schema_version")[0]["v"]
    rows = []
    if version >= 13:
        rows = store.read(
            "SELECT started_ns, inventory FROM factory_github_snapshot WHERE repo = :repo",
            {"repo": repo},
        )
    inventory: dict[int, State | None] = {}
    since, cutoff = 0, ""
    prior: set[str] = set()
    absent_cutoff = ""
    updates: dict[int, str] = {}
    if rows:
        since = rows[0]["started_ns"] // 1_000_000_000
        cutoff = datetime.fromtimestamp(since, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        snapshot = json.loads(rows[0]["inventory"])
        # Earlier v13 snapshots stored the item map directly.
        inventory = {int(k): v for k, v in snapshot.get("items", snapshot).items()}
        prior = set(snapshot.get("prior", []))
        finished = snapshot.get("finished", since)
        absent_cutoff = datetime.fromtimestamp(finished, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        updates = {int(k): v for k, v in snapshot.get("updates", {}).items()}
    # Delivery IDs are not sequence numbers. Keep only the greatest update
    # time per item, marking ties with conflicting contents as ambiguous.
    newest: dict[int, tuple[str, State | None]] = {}
    for row in stored(store, repo, since):
        if row["delivery_id"] in prior:
            continue
        payload = json.loads(str(row["payload"]))
        item = payload.get("pull_request") or payload["issue"]
        number = item["number"]
        updated = str(item.get("updated_at") or "")
        state: State = {"state": item["state"], "labels": sorted(x["name"] for x in item["labels"])}
        last = newest.get(number)
        if last is None or updated > last[0]:
            newest[number] = (updated, state)
        elif updated == last[0] and state != last[1]:
            newest[number] = (updated, None)

    for number, (updated, candidate) in newest.items():
        if not rows:
            inventory[number] = candidate
        elif number in inventory:
            stamp = updates.get(number) or cutoff
            if updated > stamp:
                inventory[number] = candidate
            elif (not updated or updated == stamp) and candidate != inventory[number]:
                inventory[number] = None
        elif updated > absent_cutoff:
            inventory[number] = candidate
        elif (not updated or updated >= cutoff) and (
            candidate is None or candidate["state"] == "open"
        ):
            # An omitted item could have been passed on any page. A delivery
            # dated within that interval might precede OR follow its page.
            inventory[number] = None
    return inventory


def differences(store: libsql.Store, repo: str, api: Api = gh) -> list[str]:
    inventory = recorded(store, repo)
    live, _ = open_items(repo, api)
    found = []
    for number in sorted(inventory.keys() | live.keys()):
        state = inventory.get(number)
        actual = live.get(number)
        if number in inventory and state is None:
            found.append(f"#{number}: ambiguous recorded state; run catch-up again")
        elif state is None:
            found.append(f"#{number}: open on GitHub, no recorded state")
        elif actual is None:
            if state["state"] == "open":
                found.append(f"#{number}: recorded open, closed on GitHub")
        elif state != actual:
            found.append(f"#{number}: recorded {state}, GitHub {actual}")
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("catch-up", "compare"))
    parser.add_argument("--repo", required=True, help="GitHub OWNER/REPO")
    parser.add_argument("--hook", type=int, help="webhook id, for catch-up")
    args = parser.parse_args()
    if not valid_repo(args.repo):
        parser.error("--repo must be OWNER/REPO")
    store = libsql.connect()
    if args.command == "catch-up":
        libsql.ensure_schema(store, source="github-catchup")
        print(f"observed {refresh(store, args.repo)} open items")
        if args.hook is not None:
            sent = catch_up(args.repo, args.hook, store=store)
            print(f"asked GitHub to send {sent} deliveries again (bounded resumable pass)")
        return 0
    found = differences(store, args.repo)
    print("\n".join(found) or "no differences")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
