"""upstream-sync.yml -> necro handoff contract (kometa-sync.handoff.v1).

The fixtures in tests/fixtures/kometa-sync are copied verbatim from the monorepo
(apps/necronomicode/backend/src/app/kometa-sync/contract), where necro's validator
tests against the same files. necro rejects unknown keys and requires every key,
so the payloads this workflow builds must carry exactly the fixtures' keys, and
only kinds the contract knows.
"""

import json
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES = sorted((REPO_ROOT / "tests" / "fixtures" / "kometa-sync").glob("*.fixture.json"))


def _fixture(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _steps(job: str) -> str:
    from ruamel.yaml import YAML

    jobs = YAML(typ="safe").load((REPO_ROOT / ".github" / "workflows" / "upstream-sync.yml").read_text(encoding="utf-8"))["jobs"]
    return "\n".join(step.get("run", "") for step in jobs[job]["steps"])


def _payload_keys(script: str) -> list[set]:
    """Keys of every jq object literal that builds a v1 handoff in ``script``."""
    bodies = re.findall(r"'\{schema: \"kometa-sync\.handoff\.v1\",(.*?)\}'", script, flags=re.S)
    return [{"schema", *re.findall(r"(\w+):", re.sub(r"\([^()]*\)", "", body))} for body in bodies]


def test_fixtures_are_present_and_share_one_shape():
    assert FIXTURES, "contract fixtures missing from tests/fixtures/kometa-sync"
    shapes = {frozenset(_fixture(path)) for path in FIXTURES}
    assert len(shapes) == 1, f"fixtures disagree on the v1 key set: {shapes}"


@pytest.mark.parametrize("job", ["handoff", "post-land"])
def test_workflow_payloads_carry_exactly_the_contract_keys(job):
    expected = set(_fixture(FIXTURES[0]))
    built = _payload_keys(_steps(job))
    assert built, f"{job} builds no kometa-sync.handoff.v1 payload"
    for keys in built:
        assert keys == expected, f"{job} payload keys differ from the contract: missing {expected - keys}, unknown {keys - expected}"


def test_workflow_only_sends_kinds_the_contract_knows():
    known = {_fixture(path)["kind"] for path in FIXTURES}
    handoff = _steps("handoff")
    sent = set(re.findall(r"kind=([a-z-]+)", handoff)) | set(re.findall(r'event ([a-z-]+) ""', handoff))
    sent |= set(re.findall(r'kind: "([a-z-]+)"', _steps("post-land")))
    assert sent >= {"conflict", "gates-failed", "stale", "post-land-failure"}, sent
    assert sent <= known, f"kinds the contract does not define: {sent - known}"


def test_handoffs_go_to_the_v1_endpoint_with_the_sync_token():
    for job in ("handoff", "post-land"):
        script = _steps(job)
        assert "/api/kometa-sync/v1/events" in script
        assert "x-kometa-sync-token" in script
    sync = (REPO_ROOT / ".github" / "workflows" / "upstream-sync.yml").read_text(encoding="utf-8")
    assert "NECRO_KOMETA_SYNC_TOKEN" in sync
    assert "cicd-medic" not in sync and "NECRONOMICODE_INTERNAL_TOKEN" not in sync, "the old Thesean handoff is retired"


def test_code_failures_never_page_a_person():
    """Rob, 2026-12-05: conflicts and red gates are the agents' to fix, not a Discord ping.
    The webhook is only for the machinery breaking (a failed handoff or a dead job)."""
    from ruamel.yaml import YAML

    jobs = YAML(typ="safe").load((REPO_ROOT / ".github" / "workflows" / "upstream-sync.yml").read_text(encoding="utf-8"))["jobs"]
    alert = "\n".join(step.get("run", "") for step in jobs["alert"]["steps"])
    webhook_at = alert.index("$WEBHOOK")
    handed_exit = alert.index('if [ "$broken" = 0 ]; then\n  echo "::error::The merge did not land')
    assert handed_exit < webhook_at, "a handed-off merge must exit before the Discord webhook"
    assert {"post-land", "handoff"} <= set(jobs["alert"]["needs"])
