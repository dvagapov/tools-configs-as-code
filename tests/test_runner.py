import json
from pathlib import Path

import pytest
import yaml

from cac.config import ConfigError, load_config
from cac.runner import run_workflow

ROOT = Path(__file__).resolve().parents[1]
DEFAULTS = ROOT / "framework" / "defaults.yaml"
PINS = load_config(DEFAULTS)["pins"]
PROBES = {**PINS, "runtime": "running"}
SCRIPT = {"plan_gate": "approved", "precommit_review": "pass", "final_review": "pass", "await_merge": "merged"}


def adapter(state):
    return SCRIPT.get(state, "ok")


@pytest.fixture
def env(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".cac").mkdir(parents=True)
    ws = tmp_path / "workspace.yaml"
    ws.write_text(yaml.safe_dump({
        "schemaVersion": 1, "workspace": "acme", "frameworkRef": "x@v1",
        "repos": [{"name": "fx", "url": "https://github.com/o/fx.git", "host": "github"}]}))
    policy = tmp_path / "repo-policy.yaml"

    def write_policy(manifest=".cac/verify.yaml"):
        policy.write_text(yaml.safe_dump({
            "schemaVersion": 1, "baseBranch": "develop", "branchPattern": "agent/{task_id}",
            "verification": {"manifest": manifest}}))

    def write_verify(code):
        (repo / ".cac" / "verify.yaml").write_text(yaml.safe_dump({
            "schemaVersion": 1, "steps": [{"id": "unit", "run": ["python3", "-c", code], "expectExit": 0}]}))

    write_policy()
    return type("E", (), dict(repo=repo, ws=ws, policy=policy, audit=tmp_path / "audit",
                              write_policy=staticmethod(write_policy), write_verify=staticmethod(write_verify)))


def go(env, probes=PROBES, run_id="r_1"):
    return run_workflow(DEFAULTS, env.ws, env.policy, env.repo, adapter, probes, env.audit, run_id)


def test_success_writes_audit_and_manifest(env):
    env.write_verify("pass")
    res = go(env)
    assert res.final == "done"
    lines = [json.loads(l) for l in (env.audit / "r_1.jsonl").read_text().splitlines()]
    assert len(lines) == len(res.events) and any(r["event"] == "step_result" for r in lines)
    m = yaml.safe_load((env.audit / "r_1.manifest.yaml").read_text())
    assert m["result"]["final"] == "done" and m["workspace"] == "acme" and len(m["configSha256"]) == 64


def test_failing_verification_ends_blocked_and_is_audited(env):
    env.write_verify("import sys; sys.exit(1)")
    res = go(env)
    assert res.final == "blocked:remediation_exhausted"
    m = yaml.safe_load((env.audit / "r_1.manifest.yaml").read_text())
    assert m["result"]["final"] == res.final


def test_missing_manifest_blocks(env):
    assert go(env).final == "blocked:no_manifest"


def test_drift_blocked_but_still_audited(env):
    env.write_verify("pass")
    res = go(env, probes={**PROBES, "claude": "0.0.1"})
    assert res.final == "blocked:drift"
    assert (env.audit / "r_1.jsonl").exists()


def test_manifest_path_escape_rejected_before_anything_runs(env):
    env.write_policy("../../etc/passwd")
    with pytest.raises(ConfigError, match="escapes"):
        go(env)
    assert not env.audit.exists()


def test_invalid_config_raises_before_audit(env):
    env.ws.write_text(yaml.safe_dump({"schemaVersion": 1}))
    with pytest.raises(ConfigError):
        go(env)
    assert not env.audit.exists()


def test_waiting_run_resumes_from_its_gate_not_from_intake(env):
    env.write_verify("pass")
    seen, approved = [], []

    def adapter(state):
        seen.append(state)
        return "pending" if state == "plan_gate" and not approved else SCRIPT.get(state, "ok")

    first = run_workflow(DEFAULTS, env.ws, env.policy, env.repo, adapter, PROBES, env.audit, "r_9")
    assert first.final == "waiting:plan_gate"
    seen.clear()
    approved.append(1)
    second = run_workflow(DEFAULTS, env.ws, env.policy, env.repo, adapter, PROBES, env.audit, "r_9")
    assert second.final == "done" and seen[0] == "plan_gate" and "intake" not in seen and "plan" not in seen


def test_tool_error_block_resumes_at_its_state_but_policy_stops_do_not(env):
    env.write_verify("pass")
    seen, broken = [], [1]

    def adapter(state):
        seen.append(state)
        if state == "wiki_update" and broken:
            return "blocked:orca down"
        return SCRIPT.get(state, "ok")

    first = run_workflow(DEFAULTS, env.ws, env.policy, env.repo, adapter, PROBES, env.audit, "r_8")
    assert first.final == "blocked:orca down"
    seen.clear()
    broken.clear()
    assert run_workflow(DEFAULTS, env.ws, env.policy, env.repo, adapter, PROBES, env.audit, "r_8").final == "done"
    assert seen == ["wiki_update"]
    seen.clear()  # a policy stop (drift) never resumes mid-run
    run_workflow(DEFAULTS, env.ws, env.policy, env.repo, adapter, {**PROBES, "runtime": "down"}, env.audit, "r_7")
    assert run_workflow(DEFAULTS, env.ws, env.policy, env.repo, adapter, PROBES, env.audit, "r_7").final == "done"
    assert seen[0] == "intake"


def test_preflight_stop_does_not_lose_the_gate_a_run_waited_at(env):
    env.write_verify("pass")
    seen, approved = [], []

    def adapter(state):
        seen.append(state)
        return "pending" if state == "plan_gate" and not approved else SCRIPT.get(state, "ok")

    def again(probes):
        return run_workflow(DEFAULTS, env.ws, env.policy, env.repo, adapter, probes, env.audit, "r_6")

    assert again(PROBES).final == "waiting:plan_gate"
    assert again({**PROBES, "runtime": "down"}).final == "blocked:no_runtime"
    assert again({**PROBES, "claude": "9.9"}).final == "blocked:drift"  # stops stack up in the log
    seen.clear()
    approved.append(1)
    assert again(PROBES).final == "done"
    assert seen[0] == "plan_gate" and "plan" not in seen


def test_preflight_stop_after_a_policy_stop_still_restarts_at_intake(env):
    env.write_verify("pass")
    seen = []

    def adapter(state):
        seen.append(state)
        return "fail" if state == "plan" else "ok"  # plan never works: retries_exhausted

    def again(probes):
        return run_workflow(DEFAULTS, env.ws, env.policy, env.repo, adapter, probes, env.audit, "r_5")

    assert again(PROBES).final == "blocked:retries_exhausted"
    again({**PROBES, "runtime": "down"})
    seen.clear()
    again(PROBES)
    assert seen[0] == "intake"
