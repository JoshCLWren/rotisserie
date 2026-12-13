"""Capture one GitHub Actions installation rate-limit observation.

Use only the job's GITHUB_TOKEN. Never fall back to gh's personal login.
The output is a private artifact, not a public Pages payload.

The same artifact also carries the OpenCode Go provider allowance
(``provider_go_usage``), read through the shared ``factory_provider_usage``
module so the observation and dispatch filtering share one HTTP implementation.
The provider section is fail-soft: a missing, expired or unreachable credential
is recorded as a status and never fails the observation.
"""
import json
import os
from datetime import UTC, datetime
from urllib.request import Request, urlopen

BUCKETS = ("core", "graphql", "search")

PROVIDER_NOTE = (
    "Free-promo models are the zero-price OpenCode models with no published paid "
    "allowance (for example muse-ember-1.1-free), so these meters never describe "
    "them. Classification uses the published price and allowance, never the "
    "model name; their own caps are not published."
)


def snapshot(payload, observed_at):
    resources = payload.get("resources", {})
    result = {"observed_at": observed_at, "credential_kind": "github-actions-installation",
              "public_alias": "factory-actions", "resources": {}}
    for bucket in BUCKETS:
        raw = resources.get(bucket)
        if not isinstance(raw, dict):
            continue
        values = {key: raw.get(key) for key in ("limit", "remaining", "used", "reset")}
        if any(type(v) is not int or v < 0 for v in values.values()):
            continue
        if (values["limit"] <= 0 or values["remaining"] > values["limit"]
                or values["used"] > values["limit"]):
            continue
        result["resources"][bucket] = {
            "limit": values["limit"], "remaining": values["remaining"], "used": values["used"],
            "reset_at": datetime.fromtimestamp(values["reset"], UTC)
            .isoformat().replace("+00:00", "Z"),
        }
    return result


def provider_usage(budget=None):
    """The provider-budget section of the artifact; never raises."""
    empty = {
        "provider": "opencode-go",
        "status": "error",
        "detail": "provider budget module unavailable",
        "observed_at": None,
        "meters": {},
        "notes": [PROVIDER_NOTE],
    }
    try:
        import factory_provider_usage
    except ImportError:
        return empty
    try:
        section = (budget or factory_provider_usage.Budget()).usage()
    except Exception as error:  # never fail the observation over provider data
        empty["detail"] = f"provider budget read failed: {type(error).__name__}"
        return empty
    values = section.get("values")
    meters = {}
    for name, meter in (values.items() if isinstance(values, dict) else ()):
        if not isinstance(meter, dict):
            continue
        meters[name] = {
            "status": meter.get("status"),
            "percent": meter.get("percent"),
            "resets_at": meter.get("resets_at"),
        }
    return {
        "provider": "opencode-go",
        "status": section.get("status"),
        "detail": section.get("detail"),
        "observed_at": section.get("observed_at"),
        "meters": meters,
        "notes": [PROVIDER_NOTE],
    }


def provider_summary(section, local_time):
    """Compact step-summary block for the provider meters."""
    lines = ["### OpenCode Go usage budget", ""]
    if not section.get("meters"):
        reason = section.get('detail') or 'no meters reported'
        lines.append(f"Status: `{section.get('status')}` — {reason}")
    else:
        lines.append(f"Status: `{section.get('status')}`")
        lines.append("")
        lines.append("| Meter | Status | Percent | Resets (local) |")
        lines.append("| --- | --- | --- | --- |")
        for name in ("rolling", "weekly", "monthly"):
            meter = section["meters"].get(name)
            if meter is None:
                lines.append(f"| {name} | unknown | — | — |")
                continue
            lines.append(
                f"| {name} | {meter['status']} | {meter['percent']}% | "
                f"{local_time(str(meter['resets_at']))} |"
            )
    for note in section.get("notes") or []:
        lines.append("")
        lines.append(f"_{note}_")
    lines.append("")
    return "\n".join(lines)


def observe(github_payload, provider_section, observed_at, local_time):
    output = snapshot(github_payload, observed_at)
    output["provider_go_usage"] = provider_section
    return output, provider_summary(provider_section, local_time)


def main():
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        raise SystemExit("GITHUB_TOKEN is required; do not use personal gh credentials")
    request = Request("https://api.github.com/rate_limit", headers={
        "Authorization": "Bearer " + token,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "rotisserie-factory-quota-observer",
    })
    with urlopen(request, timeout=12) as response:
        payload = json.load(response)
    observed = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    output, summary = observe(payload, provider_usage(), observed, _local_time)
    with open("factory-quota-observation.json", "w", encoding="utf-8") as stream:
        json.dump(output, stream, indent=2)
        stream.write("\n")
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as stream:
            stream.write(summary)
    print("Recorded factory Actions installation quota and Go provider budget observation.")
    print(f"provider_go_usage: {output['provider_go_usage']['status']}")


def _local_time(value):
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return moment.astimezone().strftime("%Y-%m-%d %H:%M %Z").strip()


if __name__ == "__main__":
    with __import__("contextlib").suppress(ImportError):
        __import__("factory_crash").install()
    main()
