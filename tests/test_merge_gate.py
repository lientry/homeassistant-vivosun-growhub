from __future__ import annotations

import base64
import json
import subprocess
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import yaml

REPO = "lientry/homeassistant-vivosun-growhub"
HEAD = "a" * 40
BASE = "b" * 40
RUNS = f"actions/runs?event=pull_request&head_sha={HEAD}&per_page=100"
JOBS = {
    "ci.yml": ["quality (requirements-dev.txt)", "quality (.github/requirements-minimum.txt)"],
    "hacs.yml": ["validate"],
    "hassfest.yml": ["hassfest"],
}
LINEAR = "rulesets/30085712"


def blob(text: str) -> dict:
    return {"size": len(text), "encoding": "base64", "content": base64.b64encode(text.encode()).decode()}


def tree(path: str, mode: str, sha: str) -> dict:
    return {"truncated": False, "tree": [{"path": path, "mode": mode, "sha": sha}]}


def proposal(tool: str = "ruff", old: str = "0.16.4", new: str = "0.17.8") -> dict:
    branch = f"renovate/{tool}-{old.split('.')[0]}.x"
    link = {"number": 42, "head": {"sha": HEAD}, "base": {"sha": BASE}}
    answers = {
        "pulls/42": {
            "state": "open",
            "draft": False,
            "commits": 1,
            "user": {"id": 255036717, "type": "Bot"},
            "head": {"ref": branch, "repo": {"id": 1174428145}, "sha": HEAD},
            "base": {"ref": "main", "repo": {"id": 1174428145}, "sha": BASE},
        },
        f"commits/{HEAD}": {
            "parents": [{"sha": BASE}],
            "author": {"id": 255036717},
            "committer": {"id": 19864447},
            "commit": {"verification": {"verified": True}},
        },
        f"git/trees/{BASE}": tree(".github", "040000", "old"),
        f"git/trees/{HEAD}": tree(".github", "040000", "new"),
        "git/trees/old": tree("requirements-ci.txt", "100644", "before"),
        "git/trees/new": tree("requirements-ci.txt", "100644", "after"),
        "git/blobs/before": blob(f"websockets\n{tool}=={old}\n"),
        "git/blobs/after": blob(f"websockets\n{tool}=={new}\n"),
        "git/ref/heads/main": {"object": {"sha": BASE}},
        "rules/branches/main": [
            {"type": "pull_request"},
            {
                "type": "required_status_checks",
                "parameters": {
                    "strict_required_status_checks_policy": True,
                    "required_status_checks": [
                        {"context": name, "integration_id": 15368} for names in JOBS.values() for name in names
                    ],
                },
            },
        ],
        LINEAR: {
            "target": "branch",
            "enforcement": "active",
            "current_user_can_bypass": "never",
            "conditions": {"ref_name": {"include": ["~ALL"], "exclude": ["refs/heads/main"]}},
            "rules": [{"type": "required_linear_history"}],
        },
    }
    runs = []
    for index, (workflow, names) in enumerate(JOBS.items(), 1):
        runs.append(
            {
                "path": f".github/workflows/{workflow}",
                "event": "pull_request",
                "head_repository": {"id": 1174428145},
                "head_branch": branch,
                "head_sha": HEAD,
                "pull_requests": [link],
                "status": "completed",
                "conclusion": "success",
                "id": index,
                "run_attempt": 1,
            }
        )
        answers[f"actions/runs/{index}/attempts/1/jobs"] = {
            "total_count": len(names),
            "jobs": [
                {"name": name, "run_id": index, "run_attempt": 1, "head_sha": HEAD, "conclusion": "success"}
                for name in names
            ],
        }
    answers[RUNS] = {"total_count": len(runs), "workflow_runs": runs}
    return answers


def run_gate(answers: dict) -> Mock:
    workflow = Path(__file__).parents[1] / ".github/workflows/merge.yml"
    (step,) = yaml.safe_load(workflow.read_text())["jobs"]["merge"]["steps"]
    merge = Mock()

    def github(args: list[str], *, input: str | None = None, text: bool = False) -> str:
        assert args[:2] == ["gh", "api"]
        path = args[2].removeprefix(f"repos/{REPO}/")
        if input is None:
            assert len(args) == 3
            return json.dumps(answers[path])
        assert text and path == "pulls/42/merge" and args[3:] == ["--method", "PUT", "--input", "-"]
        merge(json.loads(input))
        return '{"merged":true}'

    event = json.dumps({"workflow_run": answers[RUNS]["workflow_runs"][-1]})
    with (
        patch.dict("os.environ", GITHUB_EVENT_PATH="event", GITHUB_REPOSITORY=REPO, GITHUB_SHA=BASE),
        patch.object(Path, "read_text", return_value=event),
        patch.object(subprocess, "check_output", github),
    ):
        try:
            exec(compile(step["run"], str(workflow), "exec"), {})
        except SystemExit as exc:
            assert exc.code == 0
    return merge


@pytest.mark.parametrize(
    ("tool", "old", "new"),
    [
        ("ruff", "0.16.4", "0.16.5"),
        ("ruff", "0.16.4", "0.17.8"),
        ("mypy", "2.3.1", "2.3.2"),
        ("mypy", "2.3.1", "2.5.0"),
        ("pytest-cov", "7.1.0", "7.1.1"),
        ("pytest-cov", "7.1.0", "7.2.0"),
    ],
)
def test_merge_pins_head_and_uses_method_forbidden_outside_main(tool: str, old: str, new: str) -> None:
    write = run_gate(proposal(tool, old, new))
    write.assert_called_once()
    request = write.call_args.args[0]
    assert request["sha"] == HEAD
    assert request["merge_method"] == "merge"


def assert_rejected(answers: dict, reason: str, capsys: pytest.CaptureFixture[str]) -> None:
    run_gate(answers).assert_not_called()
    assert capsys.readouterr().out.strip() == f"Manual review: {reason}"


@pytest.mark.parametrize(
    ("version", "reason"),
    [
        ("1.0.0", "not a stable same-major pin"),
        ("0.16.4", "expected one changed line"),
        ("0.15.0", "not an upgrade"),
        ("0.17.0rc1", "not a stable same-major pin"),
        ("0.17.0\nmypy==2.5.0", "changed line count"),
    ],
)
def test_reject_other_changes(version: str, reason: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert_rejected(proposal(new=version), reason, capsys)


def test_reject_combined_workflow_edit(capsys: pytest.CaptureFixture[str]) -> None:
    answers = proposal()
    answers["git/trees/new"]["tree"].append({"path": "workflows", "mode": "040000", "sha": "other"})
    assert_rejected(answers, "unexpected file or mode", capsys)


def test_reject_other_dependencies(capsys: pytest.CaptureFixture[str]) -> None:
    assert_rejected(proposal("homeassistant", "2026.11.0", "2026.12.3"), "unexpected branch", capsys)


@pytest.mark.parametrize(
    ("path", "value", "reason"),
    [
        (("pulls/42", "user", "id"), 1, "unexpected author"),
        (("pulls/42", "head", "repo", "id"), 1, "repository, branch or revision changed"),
        (("pulls/42", "base", "ref"), "other", "repository, branch or revision changed"),
        (("pulls/42", "head", "sha"), "other", "repository, branch or revision changed"),
        ((f"commits/{HEAD}", "author", "id"), 1, "not a verified bot commit"),
        ((f"commits/{HEAD}", "commit", "verification", "verified"), False, "not a verified bot commit"),
        ((f"commits/{HEAD}", "parents", 0, "sha"), "stale", "not based on current main"),
        (("git/ref/heads/main", "object", "sha"), "advanced", "main advanced"),
        (("git/trees/new", "tree", 0, "mode"), "120000", "unexpected file or mode"),
        (("git/blobs/after",), blob("other\nruff==0.17.8\n"), "expected one changed line"),
        ((RUNS, "workflow_runs", 0, "event"), "push", "PR validation unsuccessful"),
        ((RUNS, "workflow_runs", 0, "pull_requests"), [], "stale PR validation"),
        ((RUNS, "workflow_runs", 0, "conclusion"), "failure", "PR validation unsuccessful"),
        (("actions/runs/1/attempts/1/jobs", "jobs", 0, "run_attempt"), 2, "required job stale or unsuccessful"),
        (("actions/runs/1/attempts/1/jobs", "jobs", 1, "head_sha"), "stale", "required job stale or unsuccessful"),
        (("actions/runs/2/attempts/1/jobs", "jobs", 0, "conclusion"), "skipped", "required job stale or unsuccessful"),
        (("actions/runs/3/attempts/1/jobs", "jobs", 0, "conclusion"), "neutral", "required job stale or unsuccessful"),
        (
            ("rules/branches/main", 1, "parameters", "strict_required_status_checks_policy"),
            False,
            "missing strict Actions checks",
        ),
        (
            ("rules/branches/main", 1, "parameters", "required_status_checks", 0, "integration_id"),
            1,
            "missing strict Actions checks",
        ),
        ((LINEAR, "enforcement"), "disabled", "merge commits must be restricted to main"),
        ((LINEAR, "current_user_can_bypass"), "always", "merge commits must be restricted to main"),
        (
            (LINEAR, "conditions", "ref_name", "include"),
            ["refs/heads/renovate/**/*"],
            "merge commits must be restricted to main",
        ),
        (
            (LINEAR, "conditions", "ref_name", "exclude"),
            ["refs/heads/main", "refs/heads/other"],
            "merge commits must be restricted to main",
        ),
        ((LINEAR, "rules"), [], "merge commits must be restricted to main"),
    ],
)
def test_manual_review(
    path: tuple[str | int, ...], value: object, reason: str, capsys: pytest.CaptureFixture[str]
) -> None:
    answers = proposal()
    target = answers
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    assert_rejected(answers, reason, capsys)


@pytest.mark.parametrize("status", ["queued", "in_progress", "missing"])
def test_wait_for_other_workflows(status: str, capsys: pytest.CaptureFixture[str]) -> None:
    answers = proposal()
    if status == "missing":
        answers[RUNS]["workflow_runs"].pop(0)
        answers[RUNS]["total_count"] -= 1
    else:
        answers[RUNS]["workflow_runs"][0].update(status=status, conclusion=None)
    run_gate(answers).assert_not_called()
    assert "Waiting for checks: ci.yml" in capsys.readouterr().out
