"""scripts/ci_gate.py: the develop gate tolerates skipped jobs, the release gate and pushes do not."""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

SCRIPT = Path(__file__).parents[2] / "scripts" / "ci_gate.py"
spec = importlib.util.spec_from_file_location("ci_gate", SCRIPT)
ci_gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ci_gate)


def needs(**results):
    return {job: {"result": r, "outputs": {}} for job, r in results.items()}


@pytest.mark.parametrize("event,base", [("pull_request", "develop"), ("pull_request", "feature/x")])
def test_a_non_release_pull_request_passes_with_skipped_jobs(event, base):
    assert ci_gate.failures(needs(unit="success", **{"e2e-full": "skipped"}), event, base) == {}


@pytest.mark.parametrize("event,base", [("pull_request", "main"), ("push", ""), ("workflow_dispatch", "")])
def test_a_release_pull_request_or_a_push_fails_on_a_skipped_job(event, base):
    assert ci_gate.failures(needs(unit="success", **{"e2e-full": "skipped"}), event, base) == {"e2e-full": "skipped"}


@pytest.mark.parametrize("event,base", [("pull_request", "develop"), ("pull_request", "main"), ("push", "")])
@pytest.mark.parametrize("result", ["failure", "cancelled"])
def test_a_failed_or_cancelled_job_always_fails(event, base, result):
    assert ci_gate.failures(needs(unit="success", e2e=result), event, base) == {"e2e": result}


@pytest.mark.parametrize("event,base,code", [("pull_request", "develop", 0), ("pull_request", "main", 1)])
def test_the_script_exit_code_follows_the_tier(event, base, code):
    env = {"RESULTS": json.dumps(needs(unit="success", **{"e2e-full": "skipped"})), "EVENT": event, "BASE_REF": base}
    assert subprocess.run([sys.executable, str(SCRIPT)], env=env, capture_output=True).returncode == code


# The gate only judges the jobs it `needs`: tie that list to the workflow so a new or dropped job can't pass silently.
WORKFLOW = yaml.safe_load((Path(__file__).parents[2] / ".github" / "workflows" / "pr.yml").read_text())
JOBS = WORKFLOW["jobs"]


def test_the_gate_needs_every_other_job():
    assert sorted(JOBS["gate"]["needs"]) == sorted(job for job in JOBS if job != "gate")


def test_the_gate_always_runs_and_reports_a_release_specific_name():
    gate = JOBS["gate"]
    assert gate["if"] == "always()"
    assert gate["name"] == "${{ github.event.pull_request.base.ref == 'main' && 'release-gate' || 'gate' }}"


def test_e2e_full_runs_on_pushes_and_on_pull_requests_into_main_only():
    assert JOBS["e2e-full"]["if"] == "github.event_name == 'push' || github.event.pull_request.base.ref == 'main'"
    assert JOBS["e2e-full"]["uses"] == "./.github/workflows/e2e-full.yml"
