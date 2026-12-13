import importlib.util
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

spec = importlib.util.spec_from_file_location(
    "factory_quota_observer", HERE / "factory-quota-observer.py"
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

GITHUB = {"resources": {
    "core": {"limit": 5000, "remaining": 4000, "used": 1000, "reset": 1791643115},
    "graphql": {"limit": 5000, "remaining": 4500, "used": 500, "reset": 1791643115},
    "search": {"limit": 30, "remaining": 27, "used": 3, "reset": 1791643115},
}}
OBSERVED = "2026-12-13T17:00:00Z"


class FakeBudget:
    def __init__(self, section):
        self.section = section
        self.calls = 0

    def usage(self):
        self.calls += 1
        if isinstance(self.section, Exception):
            raise self.section
        return self.section


class ExplodingBudget:
    def usage(self):
        raise RuntimeError("provider read exploded")


def section(status, values=None, detail=None):
    return {
        "status": status,
        "detail": detail if detail is not None else (None if status == "ok" else status),
        "observed_at": OBSERVED,
        "values": {} if values is None else values,
    }


def meters(status="ok", percent=30):
    return {
        "rolling": {"status": status, "percent": percent, "resets_at": "2026-12-13T18:00:00Z"},
        "weekly": {"status": "ok", "percent": 50, "resets_at": "2026-12-15T00:00:00Z"},
        "monthly": {"status": "ok", "percent": 40, "resets_at": "2027-01-01T00:00:00Z"},
    }


def local(value):
    return module._local_time(value)


class FactoryQuotaObserverTests(unittest.TestCase):
    def test_sanitizes_response_and_converts_reset(self):
        raw = {"secret": "do-not-copy", "resources": {
            "core": {
                "limit": 5000, "remaining": 0, "used": 5000, "reset": 1791643115,
                "unknown": "secret",
            },
            "graphql": {"limit": 5000, "remaining": 4000, "used": 1000, "reset": 1791643115},
            "search": {"limit": 30, "remaining": 27, "used": 3, "reset": 1791643115},
        }}
        result = module.snapshot(raw, "2026-10-10T14:00:00Z")
        self.assertNotIn("secret", str(result))
        self.assertEqual(result["resources"]["core"]["remaining"], 0)
        self.assertTrue(result["resources"]["core"]["reset_at"].endswith("Z"))
        self.assertEqual(set(result["resources"]), {"core", "graphql", "search"})

    def test_missing_bucket_is_not_reported_healthy(self):
        result = module.snapshot(
            {"resources": {"core": {"remaining": 5000}}}, "2026-10-10T14:00:00Z"
        )
        self.assertEqual(result["resources"], {})

    def test_provider_section_reports_each_meter(self):
        artifact, summary = module.observe(
            GITHUB, module.provider_usage(FakeBudget(section("ok", meters()))), OBSERVED, local
        )
        provider = artifact["provider_go_usage"]
        self.assertEqual(provider["provider"], "opencode-go")
        self.assertEqual(provider["status"], "ok")
        self.assertEqual(set(provider["meters"]), {"rolling", "weekly", "monthly"})
        self.assertEqual(provider["meters"]["rolling"]["percent"], 30)
        self.assertTrue(provider["meters"]["rolling"]["resets_at"].endswith("Z"))
        for line in (
            "### OpenCode Go usage budget",
            "| Meter | Status | Percent | Resets (local) |",
            "| rolling | ok | 30% |",
        ):
            self.assertIn(line, summary)
        # Reset times are rendered in local time, not raw UTC ISO strings.
        self.assertIn(local("2026-12-13T18:00:00Z"), summary)
        self.assertNotIn("2026-12-13T18:00:00Z", summary)

    def test_rate_limited_is_visible_without_failing_the_observation(self):
        artifact, summary = module.observe(
            GITHUB,
            module.provider_usage(FakeBudget(section("rate-limited", meters("rate-limited", 100)))),
            OBSERVED,
            local,
        )
        self.assertEqual(artifact["provider_go_usage"]["status"], "rate-limited")
        self.assertEqual(artifact["provider_go_usage"]["meters"]["rolling"]["percent"], 100)
        self.assertIn("rate-limited", summary)
        self.assertEqual(set(artifact["resources"]), {"core", "graphql", "search"})

    def test_missing_expired_and_error_statuses_are_explicit(self):
        for status, detail in (
            ("missing", "OPENCODE_API_KEY is not configured"),
            ("expired", "provider reports api_key_expired"),
            ("error", "request timed out"),
        ):
            artifact, summary = module.observe(
                GITHUB,
                module.provider_usage(FakeBudget(section(status, {}, detail))),
                OBSERVED,
                local,
            )
            provider = artifact["provider_go_usage"]
            self.assertEqual(provider["status"], status)
            self.assertEqual(provider["detail"], detail)
            self.assertEqual(provider["meters"], {})
            self.assertIn(f"Status: `{status}`", summary)
            self.assertIn(detail, summary)
            # The GitHub quota part is byte-compatible and unaffected.
            self.assertEqual(artifact["resources"], module.snapshot(GITHUB, OBSERVED)["resources"])
            self.assertEqual(artifact["public_alias"], "factory-actions")

    def test_provider_failure_never_raises(self):
        artifact, summary = module.observe(
            GITHUB, module.provider_usage(ExplodingBudget()), OBSERVED, local
        )
        provider = artifact["provider_go_usage"]
        self.assertEqual(provider["status"], "error")
        self.assertIn("provider budget read failed", provider["detail"])
        self.assertIn("RuntimeError", provider["detail"])
        self.assertIn("Status: `error`", summary)
        self.assertEqual(set(artifact["resources"]), {"core", "graphql", "search"})

    def test_artifact_shape_keeps_the_github_sections(self):
        artifact, _ = module.observe(
            GITHUB, module.provider_usage(FakeBudget(section("ok", meters()))), OBSERVED, local
        )
        self.assertEqual(
            set(artifact),
            {"observed_at", "credential_kind", "public_alias", "resources", "provider_go_usage"},
        )
        self.assertEqual(artifact["observed_at"], OBSERVED)
        self.assertEqual(artifact["credential_kind"], "github-actions-installation")

    def test_free_model_note_is_published_with_the_meters(self):
        artifact, summary = module.observe(
            GITHUB, module.provider_usage(FakeBudget(section("ok", meters()))), OBSERVED, local
        )
        note = artifact["provider_go_usage"]["notes"][0]
        self.assertIn("free-promo", note.lower())
        self.assertIn("never describe", note)
        self.assertIn("never the model name", note)
        self.assertIn(note, summary)

    def test_provider_usage_does_not_leak_a_credential(self):
        budget = FakeBudget(section("expired", {}, "provider rejected the credential (http 401)"))
        artifact, summary = module.observe(GITHUB, module.provider_usage(budget), OBSERVED, local)
        self.assertEqual(budget.calls, 1)
        self.assertNotIn("Bearer", str(artifact))
        self.assertNotIn("Bearer", summary)


if __name__ == "__main__":
    unittest.main()
