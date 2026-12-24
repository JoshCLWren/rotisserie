"""Side-effect-free epic plans must render exactly the factory dependency grammar."""

import pytest

from rotisserie.factory_console.service import plan_manifest as plan


def manifest(*children: plan.Child) -> plan.Manifest:
    return plan.Manifest(
        epic_title="Roll redesign",
        epic_body="The plan.",
        epic_labels=("epic",),
        defaults=plan.Defaults(("ralph-priority:medium", "frontend"), "Verify acceptance."),
        children=children,
    )


def test_order_and_rendered_identity() -> None:
    value = manifest(
        plan.Child("PREDRAW", "Pre-draw ({ETAG})", "Build on {ETAG}.", ("ETAG", "#7496")),
        plan.Child(
            "ETAG", "Cache validation", "Prove the validator.", labels=("ralph-priority:high",)
        ),
    )
    prepared = plan.prepare(value)
    assert [child.key for child in prepared.children] == ["ETAG", "PREDRAW"]
    rendered = plan.render(prepared, epic_number=100, numbers={"ETAG": 101, "PREDRAW": 102})
    assert rendered.epic.body == "The plan.\n\n## Tasks\n- [ ] #101\n- [ ] #102"
    assert rendered.children[1].title == "Pre-draw (#101)"
    assert rendered.children[1].body == (
        "Part of #100.\nDepends on #101\nDepends on #7496\n\n"
        "Build on #101.\n\nVerify acceptance.\n\n<!-- baste-plan-key: PREDRAW -->"
    )
    assert rendered.children[1].dependencies == (101, 7496)
    assert rendered.children[0].labels == (
        "factory",
        "factory:unowned",
        "frontend",
        "ralph-priority:high",
        "ralph-status:pending",
        "ralph-task",
    )
    assert plan.render(prepared, epic_number=100, numbers={"PREDRAW": 102, "ETAG": 101}) == rendered


@pytest.mark.parametrize(
    ("children", "message"),
    [
        ((plan.Child("A", "a", "", ("MISSING",)),), "unknown dependency"),
        ((plan.Child("A", "a", "", ("A",)),), "A -> A"),
        ((plan.Child("A", "a", "", ("B",)), plan.Child("B", "b", "", ("A",))), "A.*B"),
        ((plan.Child("A", "a", ""), plan.Child("A", "again", "")), "duplicate key"),
        ((plan.Child("A", "a", "{MISSING}"),), "unknown placeholder"),
        ((plan.Child("A", "a", "", ("#0",)),), "unknown dependency"),
        ((plan.Child("A", "a", "Depends on #9"),), "undeclared dependency"),
        ((plan.Child("A", "a", "<!-- baste-plan-key: B -->"),), "reserved marker"),
        ((plan.Child("A", "a", "", labels=("factory:local",)),), "ownership"),
    ],
)
def test_invalid_manifest_is_rejected_before_render(
    children: tuple[plan.Child, ...], message: str
) -> None:
    with pytest.raises(plan.PlanError, match=message):
        plan.prepare(manifest(*children))


@pytest.mark.parametrize(
    "numbers", [{"A": 1}, {"A": 2, "B": 2}, {"A": 2, "B": 100}, {"A": True, "B": 3}]
)
def test_assigned_numbers_must_be_distinct_positive_and_complete(
    numbers: dict[str, int],
) -> None:
    prepared = plan.prepare(manifest(plan.Child("A", "a", ""), plan.Child("B", "b", "")))
    with pytest.raises(plan.PlanError, match="numbers"):
        plan.render(prepared, epic_number=100, numbers=numbers)


def test_external_numeric_dependency_cannot_become_a_hidden_internal_cycle() -> None:
    prepared = plan.prepare(manifest(plan.Child("A", "a", "", ("#200",))))
    with pytest.raises(plan.PlanError, match="external dependency"):
        plan.render(prepared, epic_number=100, numbers={"A": 200})


def test_preview_number_cannot_hide_an_unstructured_dependency() -> None:
    with pytest.raises(plan.PlanError, match="undeclared dependency"):
        plan.prepare(
            manifest(
                plan.Child("A", "a", ""),
                plan.Child("B", "b", "Depends on #2", ("A",)),
            )
        )


@pytest.mark.parametrize("location", ["epic", "footer", "child"])
@pytest.mark.parametrize(
    "text",
    [
        "This is blocked by #9 for now.",
        "Ship it after #9 lands.",
        "Depends on acme/widgets#9",
        "Depends on https://github.com/acme/widgets/issues/9",
        "## Dependencies\n\n- #9",
    ],
)
def test_authored_dependency_wording_is_refused(location: str, text: str) -> None:
    value = plan.Manifest(
        "epic",
        text if location == "epic" else "body",
        (plan.Child("A", "a", text if location == "child" else ""),),
        defaults=plan.Defaults(footer=text if location == "footer" else ""),
    )
    with pytest.raises(plan.PlanError, match="undeclared dependency"):
        plan.prepare(value)


def test_dependency_split_across_body_and_footer_is_refused() -> None:
    value = plan.Manifest(
        "epic",
        "body",
        (plan.Child("A", "a", "This is blocked by"),),
        defaults=plan.Defaults(footer="#9 is the reason."),
    )
    with pytest.raises(plan.PlanError, match="undeclared dependency in rendered body"):
        plan.prepare(value)


@pytest.mark.parametrize("location", ["epic", "defaults", "child"])
@pytest.mark.parametrize(
    "label", ["Factory:ready", "Agent:worker", "Factory:1234", "Ralph-Status:done", "Via:local"]
)
def test_mixed_case_managed_labels_rejected(location: str, label: str) -> None:
    child = plan.Child("A", "a", "", labels=(label,) if location == "child" else ())
    value = plan.Manifest(
        "epic",
        "body",
        (child,),
        epic_labels=(label,) if location == "epic" else (),
        defaults=plan.Defaults((label,) if location == "defaults" else ()),
    )
    with pytest.raises(plan.PlanError, match="ownership"):
        plan.prepare(value)


def test_mixed_case_priority_override_and_canonical_required_labels() -> None:
    value = plan.Manifest(
        "epic",
        "body",
        (
            plan.Child(
                "A",
                "a",
                "",
                labels=("Ralph-Priority:HIGH", "ralph-priority:high", "Factory:UNOWNED"),
            ),
        ),
        defaults=plan.Defaults(
            (
                "RALPH-PRIORITY:medium",
                "RALPH-TASK",
                "Needs design",
                "FACTORY",
                "Ralph-Status:Pending",
            )
        ),
    )
    rendered = plan.render(plan.prepare(value), epic_number=100, numbers={"A": 101})
    assert rendered.children[0].labels == (
        "Needs design",
        "factory",
        "factory:unowned",
        "ralph-priority:high",
        "ralph-status:pending",
        "ralph-task",
    )


@pytest.mark.parametrize("location", ["epic", "defaults", "child"])
def test_mixed_case_conflicting_priorities_rejected(location: str) -> None:
    priorities = ("ralph-priority:high", "Ralph-Priority:MEDIUM")
    child = plan.Child("A", "a", "", labels=priorities if location == "child" else ())
    value = plan.Manifest(
        "epic",
        "body",
        (child,),
        epic_labels=priorities if location == "epic" else (),
        defaults=plan.Defaults(priorities if location == "defaults" else ()),
    )
    with pytest.raises(plan.PlanError, match="multiple priority"):
        plan.prepare(value)
