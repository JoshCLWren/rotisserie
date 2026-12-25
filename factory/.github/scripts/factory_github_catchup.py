"""Keep the recorded GitHub deliveries complete and check them against GitHub.

``catch-up`` asks GitHub to send again every delivery that never succeeded, for
example while this computer was off (GitHub keeps them for three days).
``compare`` prints each open item whose newest recorded state differs from
GitHub, and exits 1 when there is any difference.
"""

import argparse
import json
import subprocess
from collections.abc import Callable, Iterable, Iterator
from typing import TypedDict

import factory_libsql as libsql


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


def stored(store: libsql.Store, repo: str) -> Iterator[libsql.Row]:
    after = ""
    while True:
        rows = store.read(
            "SELECT delivery_id, payload FROM factory_github_delivery"
            " WHERE repo = :repo AND delivery_id > :after ORDER BY delivery_id LIMIT :page",
            {"repo": repo, "after": after, "page": PAGE},
        )
        yield from rows
        if len(rows) < PAGE:
            return
        after = str(rows[-1]["delivery_id"])


def recorded(store: libsql.Store, repo: str) -> dict[int, State]:
    """The newest recorded state of each issue and pull request."""
    newest: dict[int, tuple[str, State]] = {}
    for row in stored(store, repo):
        payload = json.loads(str(row["payload"]))
        item = payload.get("pull_request") or payload.get("issue")
        if not item or "labels" not in item:
            continue
        # A re-sent old delivery arrives late, so GitHub's own time decides.
        updated = str(item.get("updated_at") or "")
        if updated >= newest.get(item["number"], ("", None))[0]:
            labels = sorted(label["name"] for label in item["labels"])
            newest[item["number"]] = (updated, {"state": item["state"], "labels": labels})
    return {number: state for number, (_, state) in newest.items()}


def differences(store: libsql.Store, repo: str, api: Api = gh) -> list[str]:
    listed = api(
        [
            "--paginate",
            f"repos/{repo}/issues?state=open&per_page=100",
            "-q",
            ".[]|{number,state,labels:[.labels[].name]}",
        ]
    )
    live = {item["number"]: item for item in map(json.loads, filter(None, listed.splitlines()))}
    inventory = recorded(store, repo)
    found = []
    for number in sorted(inventory.keys() | live.keys()):
        state = inventory.get(number)
        actual = live.get(number)
        if state is None:
            found.append(f"#{number}: open on GitHub, no recorded state")
        elif actual is None:
            if state["state"] == "open":
                found.append(f"#{number}: recorded open, closed on GitHub")
        elif state != {"state": actual["state"], "labels": sorted(actual["labels"])}:
            found.append(f"#{number}: recorded {state}, GitHub {actual}")
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("catch-up", "compare"))
    parser.add_argument("--repo", required=True, help="GitHub OWNER/REPO")
    parser.add_argument("--hook", type=int, help="webhook id, for catch-up")
    args = parser.parse_args()
    if args.command == "catch-up":
        if args.hook is None:
            parser.error("catch-up needs --hook")
        print(f"asked GitHub to send {catch_up(args.repo, args.hook)} deliveries again")
        return 0
    found = differences(libsql.connect(), args.repo)
    print("\n".join(found) or "no differences")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
