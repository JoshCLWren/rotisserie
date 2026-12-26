"""Keep the recorded GitHub deliveries complete and check them against GitHub.

``catch-up`` records all open issues and PRs in one paginated pass. With
``--hook``, also request replay of unsuccessful deliveries.
``compare`` prints each open item whose newest recorded state differs from
GitHub, and exits 1 when there is any difference.
"""

import argparse
import json
import subprocess
import time
from collections.abc import Callable, Iterable, Iterator
from datetime import UTC, datetime
from typing import TypedDict

import factory_libsql as libsql
from factory_github_webhook import valid_repo

PAGE = 50  # payloads are large and the store caps one response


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


def catch_up(repo: str, hook: int, api: Api = gh) -> int:
    base = f"repos/{repo}/hooks/{hook}/deliveries"
    # No `-q`: gh's filter rounds these 64-bit ids.
    listed = api(["--paginate", f"{base}?per_page=100"])
    again = missed(pages(listed))
    for number in again:
        api(["--method", "POST", f"{base}/{number}/attempts"])
    return len(again)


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
            print(f"asked GitHub to send {catch_up(args.repo, args.hook)} deliveries again")
        return 0
    found = differences(store, args.repo)
    print("\n".join(found) or "no differences")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
