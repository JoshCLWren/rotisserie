import pytest

from rotisserie.domain.job_needs import PathIndex, declared, resolve, rules

CONFIG = {
    "job_needs": {
        "checks": [
            {
                "name": "schema",
                "paths": ["native/migrate/migrations/*.sql"],
                "tools": ["rust", "postgres"],
            },
            {"name": "rust", "paths": ["native/roll-service/*"], "tools": ["rust", "postgres"]},
            {"name": "vitest", "paths": ["frontend/*"], "tools": ["node"]},
            {"name": "rendered", "paths": ["frontend/*.audit.ts"], "tools": ["node", "browser"]},
        ]
    }
}
TREE = {
    "native/migrate/migrations/V1__baseline.sql",
    "native/roll-service/src/releases.rs",
    "frontend/src/test/roll.audit.ts",
    "native/roll-service/src/cbl_catalog.rs",
    "native/roll-service/src/threads/thread_list_pages.rs",
}


def test_real_issue_path_shapes_and_local_postgres() -> None:
    index = PathIndex(TREE)
    for body in (
        "One migration. New migrations are `native/migrate/migrations/U<unix-seconds>__slug.sql`.",
        "`cbl_catalog.rs`, native/roll-service/src/threads/thread_list_pages.rs",
        "`releases.rs` (~1385); native/migrate/migrations/U<unix-seconds>__slug.sql",
    ):
        needs = resolve(index.issue_paths(body), rules(CONFIG))
        assert needs.tools == ("rust", "postgres")
        assert not needs.missing(declared("postgres, rust"))
        assert needs.missing(declared("rust")) == ("postgres",)


def test_rules_are_order_independent_and_recomputed_on_change() -> None:
    files = ["frontend/src/test/roll.audit.ts", "native/roll-service/src/releases.rs"]
    need = resolve(files, rules(CONFIG))
    assert need == resolve(reversed(files), reversed(rules(CONFIG)))
    assert need.tools == ("rust", "postgres", "node", "browser")
    assert resolve(files, rules({})).note == "Not known: no matching check rule"
    with pytest.raises(ValueError):
        declared("postgres,docker")


def test_no_named_files_never_refuses_and_no_tool_keyword_override() -> None:
    index = PathIndex(TREE)
    need = resolve(index.issue_paths("Docker Postgres rust backend. No file names."), rules(CONFIG))
    assert need.note == "Not known: names no files"
    assert not need.missing(frozenset())
    assert index.issue_paths("unknown/absent.sql; newfile.rs") == set()


def test_named_folder_admits_all_checks_for_its_real_contents() -> None:
    index = PathIndex(TREE)
    assert resolve(index.issue_paths("Update `frontend/src/test/`."), rules(CONFIG)).tools == (
        "node",
        "browser",
    )
