"""Structural check: every workflow is valid YAML, a valid workflow, and runnable.

A workflow file that GitHub cannot parse, or whose schema is wrong, does not appear in the
Actions tab and has no *Run workflow* button — the failure mode is silence, not an error the
contributor sees. This file parses each workflow itself (the dev lock has no YAML library) and
asserts the part of GitHub's schema that decides whether a workflow is listed and runnable:

- it parses as block YAML, with no duplicate keys;
- every key is one GitHub defines, and every job and step is complete;
- no value is a plain scalar containing ": " (GitHub rejects the file; an invalid workflow is
  listed nowhere and cannot be dispatched, so it looks like a missing file rather than a typo);
- the workflow has a name (otherwise the Actions tab lists it by file path);
- it can be dispatched by hand (``workflow_dispatch``), so a maintainer can always run it;
- a ``push`` filter matches the default branch, because a filter that misses the repository's
  default branch silently stops validation after a merge;
- the workflows that build or scan can run from a branch and from a pull request, so a new
  workflow file is exercisable before it reaches the default branch, where GitHub first offers
  it in the Actions tab and to *Run workflow*.
"""

from __future__ import annotations

import fnmatch
import tempfile
from pathlib import Path

import pytest

from tests.structural.workflow_yaml import (
    BLOCK_MARKERS,
    WORKFLOWS,
    WorkflowError,
    as_list,
    minutes,
    parse_workflow,
    split_key,
    workflow_files,
)

# A `push` filter must match the default branch. The repository does not record its name, so
# both conventional spellings must be covered, by name or by a glob such as `**`; an unmatched
# filter disables the workflow after every merge, with no error anywhere.
DEFAULT_BRANCHES = ("main", "master")
TOP_LEVEL_KEYS = {
    "name",
    "run-name",
    "on",
    "permissions",
    "env",
    "defaults",
    "concurrency",
    "jobs",
}
JOB_KEYS = {
    "name",
    "permissions",
    "needs",
    "if",
    "runs-on",
    "environment",
    "concurrency",
    "outputs",
    "env",
    "defaults",
    "steps",
    "timeout-minutes",
    "strategy",
    "continue-on-error",
    "container",
    "services",
    "uses",
    "with",
    "secrets",
}
STEP_KEYS = {
    "id",
    "if",
    "name",
    "uses",
    "run",
    "working-directory",
    "shell",
    "with",
    "env",
    "continue-on-error",
    "timeout-minutes",
}
TRIGGERS = {
    "branch_protection_rule",
    "check_run",
    "check_suite",
    "create",
    "delete",
    "deployment",
    "deployment_status",
    "discussion",
    "discussion_comment",
    "fork",
    "gollum",
    "issue_comment",
    "issues",
    "label",
    "merge_group",
    "milestone",
    "page_build",
    "project",
    "project_card",
    "project_column",
    "public",
    "pull_request",
    "pull_request_review",
    "pull_request_review_comment",
    "pull_request_target",
    "push",
    "registry_package",
    "release",
    "repository_dispatch",
    "schedule",
    "status",
    "watch",
    "workflow_call",
    "workflow_dispatch",
    "workflow_run",
}
MAX_TIMEOUT_MINUTES = 360


def _unquote(value: object) -> str:
    """Drop the surrounding quotes the parser keeps on a quoted scalar."""
    text = value if isinstance(value, str) else str(value)
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    return text


def _yaml_lines(path: Path):
    """Yield ``(number, text)`` for each YAML line outside a block scalar body."""
    block_indent: int | None = None
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        indent = len(raw) - len(raw.lstrip(" "))
        text = raw.strip()
        if block_indent is not None:
            if not text or indent > block_indent:
                continue
            block_indent = None
        if not text or text.startswith("#"):
            continue
        yield number, text
        tail = text.partition(":")[2].strip()
        if tail in BLOCK_MARKERS:
            block_indent = indent


def scalar_problems(path: Path) -> list[str]:
    """Reject a plain scalar that YAML would read as a nested mapping.

    An unquoted `: ` inside a value makes GitHub answer "You have an error in your yaml syntax
    on line <n>" and then treat the workflow as absent: it is not listed in the Actions tab,
    cannot be dispatched, and looks exactly like a missing file. `release.yml` shipped
    `- name: Validate: fast tests` for that reason. Block scalar bodies are skipped, so a
    `run: |` script may contain colons freely.
    """
    problems: list[str] = []
    for number, text in _yaml_lines(path):
        if text.startswith("- "):
            text = text[2:].strip()
        _, value = split_key(text, path.name, number)
        if value is None:
            continue
        value = value.strip()
        if not value or value[0] in "\"'":
            continue
        if ": " in value or value.endswith(":"):
            problems.append(f"{path.name}:{number}: quote a value containing ': ' ({text})")
    return problems


def audit(path: Path) -> list[str]:
    """Everything that stops GitHub from listing, running, or dispatching this workflow."""
    problems: list[str] = []
    try:
        document = parse_workflow(path)
    except WorkflowError as exc:
        return [str(exc)]
    problems.extend(scalar_problems(path))
    unknown = set(document) - TOP_LEVEL_KEYS
    if unknown:
        problems.append(f"{path.name}: unknown top-level keys {sorted(unknown)}")
    if not isinstance(document.get("name"), str) or not document["name"].strip():
        problems.append(f"{path.name}: a workflow needs a name in the Actions tab")
    triggers = document.get("on")
    if isinstance(triggers, dict):
        unknown = set(triggers) - TRIGGERS
        if unknown:
            problems.append(f"{path.name}: unknown triggers {sorted(unknown)}")
    elif isinstance(triggers, str):
        if triggers not in TRIGGERS:
            problems.append(f"{path.name}: unknown trigger {triggers!r}")
    else:
        problems.append(f"{path.name}: on: must name a trigger")
    jobs = document.get("jobs")
    if not isinstance(jobs, dict) or not jobs:
        return problems + [f"{path.name}: no jobs"]
    for job_name, job in jobs.items():
        if not isinstance(job, dict):
            problems.append(f"{path.name}:{job_name}: job is not a mapping")
            continue
        unknown = set(job) - JOB_KEYS
        if unknown:
            problems.append(f"{path.name}:{job_name}: unknown job keys {sorted(unknown)}")
        if "runs-on" not in job and "uses" not in job:
            problems.append(f"{path.name}:{job_name}: no runs-on")
        if "uses" in job and "steps" in job:
            problems.append(f"{path.name}:{job_name}: has both uses: and steps:")
        needs = job.get("needs")
        for dependency in [needs] if isinstance(needs, str) else as_list(needs):
            if dependency not in jobs:
                problems.append(f"{path.name}:{job_name}: needs unknown job {dependency}")
        ceiling = minutes(job.get("timeout-minutes"))
        if job.get("timeout-minutes") is not None and not (
            ceiling and 0 < ceiling <= MAX_TIMEOUT_MINUTES
        ):
            problems.append(f"{path.name}:{job_name}: bad timeout-minutes")
        steps = as_list(job.get("steps"))
        if "uses" not in job and not steps:
            problems.append(f"{path.name}:{job_name}: no steps")
        for position, step in enumerate(steps, 1):
            label = f"{path.name}:{job_name}: step {position}"
            if not isinstance(step, dict):
                problems.append(f"{label}: not a mapping")
                continue
            unknown = set(step) - STEP_KEYS
            if unknown:
                problems.append(f"{label}: unknown keys {sorted(unknown)}")
            if ("uses" in step) == ("run" in step):
                problems.append(f"{label}: needs exactly one of uses: and run:")
            if "with" in step and "uses" not in step:
                problems.append(f"{label}: with: without uses:")
            if "shell" in step and "run" not in step:
                problems.append(f"{label}: shell: without run:")
            ceiling = minutes(step.get("timeout-minutes"))
            if step.get("timeout-minutes") is not None and not (
                ceiling and 0 < ceiling <= MAX_TIMEOUT_MINUTES
            ):
                problems.append(f"{label}: bad timeout-minutes")
    return problems


def test_every_workflow_is_a_valid_workflow() -> None:
    assert workflow_files(), "the workflows are missing"
    problems: list[str] = []
    for path in workflow_files():
        problems.extend(audit(path))
    assert not problems, problems


def test_an_unquoted_colon_space_in_a_value_is_reported() -> None:
    """`release.yml` shipped `- name: Validate: fast tests`, and GitHub rejected the whole file.

    The failure mode is silent in the UI — the workflow is not listed and cannot be dispatched
    — so the check has to name the line before the push.
    """
    source = (
        "name: Example\n"
        "on:\n"
        "  workflow_dispatch:\n"
        "jobs:\n"
        "  build:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - name: Validate: fast tests\n"
        "        run: echo ok\n"
    )
    with tempfile.TemporaryDirectory() as directory:
        broken = Path(directory) / "broken.yml"
        broken.write_text(source, encoding="utf-8")
        problems = audit(broken)
        assert any("quote a value containing" in problem for problem in problems), problems
        fixed = Path(directory) / "fixed.yml"
        fixed.write_text(source.replace(": Validate:", ': "Validate:'), encoding="utf-8")
        assert audit(fixed) == []


def test_every_workflow_has_its_own_name() -> None:
    """Two workflows with one name are indistinguishable in the Actions tab."""
    seen: dict[str, str] = {}
    duplicates = []
    for path in workflow_files():
        name = parse_workflow(path).get("name")
        if name in seen:
            duplicates.append(f"{path.name} and {seen[name]} are both named {name!r}")
        else:
            seen[name] = path.name
    assert not duplicates, duplicates


SCAN_WORKFLOW = "vulnerability-scan.yml"
# What starts each workflow: the triggers it must keep, and whether a push to the default
# branches and a release tag must start it (True), must not (False), or either (None).
#
# Every workflow keeps `workflow_dispatch`, or a stuck one cannot be retried by hand. The build
# and the scan also keep `pull_request`: GitHub lists a workflow and offers it to dispatch only
# once the file is on the default branch, and a pull request runs the file from its own commit,
# which is what makes a new workflow's first run possible. Commit pushes must not start the
# release build, and a weekly-only scan would report a bad image days after the commit that
# shipped it.
WORKFLOW_TRIGGERS = {
    "release.yml": ({"pull_request", "workflow_dispatch"}, False, None),
    "test-containers.yml": ({"workflow_dispatch"}, None, None),
    SCAN_WORKFLOW: ({"pull_request", "workflow_dispatch", "schedule"}, True, True),
}


def test_the_trigger_table_names_every_workflow() -> None:
    assert {path.name for path in workflow_files()} == set(WORKFLOW_TRIGGERS)


@pytest.mark.parametrize("filename", sorted(WORKFLOW_TRIGGERS))
def test_each_workflow_starts_on_its_triggers(filename: str) -> None:
    required, branch_push, tag_push = WORKFLOW_TRIGGERS[filename]
    triggers = parse_workflow(WORKFLOWS / filename).get("on")
    assert isinstance(triggers, dict), f"{filename}: on: must be a mapping"
    assert required <= set(triggers), f"{filename}: keep {sorted(required - set(triggers))}"
    push = triggers.get("push") if isinstance(triggers.get("push"), dict) else {}
    branches = [_unquote(pattern) for pattern in as_list(push.get("branches"))]
    # The filter is matched as a glob; one that misses the default branch disables the workflow
    # silently, whether it names the branches or uses `**`.
    missing = [
        branch
        for branch in DEFAULT_BRANCHES
        if not any(fnmatch.fnmatchcase(branch, pattern) for pattern in branches)
    ]
    if branch_push is not None:
        assert bool(branches) is branch_push, f"{filename}: branch push should be {branch_push}"
    if branches:
        assert not missing, f"{filename}: push filter misses {missing}"
    if tag_push is not None:
        assert bool(as_list(push.get("tags"))) is tag_push, f"{filename}: tag push"


def test_the_release_publishes_only_from_a_tag_or_a_dispatch() -> None:
    """A pull request from a fork gets a read-only token, so nothing may write to the registry.

    Branch and pull-request runs exist to exercise the pipeline; every write to GHCR and every
    step that needs a published manifest is guarded by the `PUBLISH` switch, so those runs
    build and package only.
    """
    path = WORKFLOWS / "release.yml"
    document = parse_workflow(path)
    environment = document.get("env")
    assert isinstance(environment, dict), "release.yml needs a top-level env"
    publish = environment.get("PUBLISH")
    assert isinstance(publish, str), "release.yml needs the PUBLISH switch in env"
    assert "workflow_dispatch" in publish, publish
    assert "refs/tags/" in publish, publish
    assert "pull_request" not in publish, publish
    unguarded = []
    for job_name, job in document["jobs"].items():
        for position, step in enumerate(as_list(job.get("steps")), 1):
            if not isinstance(step, dict):
                continue
            uses = str(step.get("uses", ""))
            if not uses.startswith(("docker/login-action", "docker/build-push-action")):
                continue
            guard = str(step.get("if", "")) + str(step.get("with", ""))
            if "PUBLISH" not in guard:
                unguarded.append(f"release.yml:{job_name} step {position}: {uses}")
    assert not unguarded, unguarded


def test_the_scan_can_read_the_release_runs_it_downloads_from() -> None:
    """`permissions:` sets every unlisted scope to `none`, and the manifest is another run's.

    Reading a workflow run and its artifacts needs `actions: read`; without it the fetch fails
    with 403 and the scan never starts, so the permission is part of the workflow's contract.
    """
    path = WORKFLOWS / SCAN_WORKFLOW
    permissions = parse_workflow(path).get("permissions")
    assert isinstance(permissions, dict), "the scan needs an explicit permissions mapping"
    assert permissions.get("actions") == "read", permissions
    assert permissions.get("contents") == "read", permissions
    assert permissions.get("packages") == "read", permissions
