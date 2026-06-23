#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "questionary",
#   "ruamel.yaml",
# ]
# ///
"""
Bulk-add the openstack-python3-next-jobs Zuul template to OpenStack repos.

For each repo resolved from the OpenStack governance projects.yaml, this script:

  1. Fetches latest changes from all remotes
  2. Creates a worktree in /tmp on a new 'python-next-jobs' branch from origin/master
  3. Runs pre-commit autoupdate and commits the result (if .pre-commit-config.yaml exists)
  4. Inserts openstack-python3-next-jobs after openstack-python3-jobs in the Zuul config
     and normalizes formatting in the same commit
  5. Commits the change

After all repos are prepared in parallel, a list of worktrees is shown and the user is
asked to confirm before submitting reviews with git review -y. Worktrees are cleaned up
regardless of the answer.
"""

import argparse
import concurrent.futures
import logging
import pathlib
import shutil
import subprocess
import sys
import uuid
from dataclasses import dataclass, field

import questionary
import ruamel.yaml
import ruamellib

LOG = logging.getLogger(__name__)

BRANCH_NAME = "python-next-jobs"
PRECOMMIT_COMMIT_MSG = "pre-commit: Bump versions"
ZUUL_COMMIT_MSG = """zuul: Use openstack-python3-next-jobs template

Test the project against the latest and greatest Python versions.
"""


@dataclass
class RepoResult:
    repo: str
    success: bool = False
    skipped: bool = False
    aborted: bool = False
    message: str = ""
    details: list[str] = field(default_factory=list)
    worktree_dir: pathlib.Path | None = None
    repo_dir: pathlib.Path | None = None
    base_ref: str = ""


def _run(
    cmd: list[str],
    cwd: pathlib.Path | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess:
    LOG.debug("Running: %s (cwd=%s)", " ".join(cmd), cwd)
    result = subprocess.run(cmd, cwd=cwd, check=False, capture_output=True, text=True)
    if check and result.returncode != 0:
        raise subprocess.CalledProcessError(
            result.returncode, cmd, result.stdout, result.stderr
        )
    return result


def find_repos(
    projects: dict,
    org: str | None,
    deliverables: list[str] | None,
) -> list[str]:
    repos: list[str] = []

    if org is not None:
        if org not in projects:
            raise ValueError(f"Organization '{org}' not found in projects.yaml")
        for deliv_data in projects[org].get("deliverables", {}).values():
            repos.extend(deliv_data.get("repos", []))
    else:
        assert deliverables is not None
        wanted = set(deliverables)
        found: set[str] = set()
        for team_data in projects.values():
            for deliv_name, deliv_data in team_data.get("deliverables", {}).items():
                if deliv_name in wanted:
                    repos.extend(deliv_data.get("repos", []))
                    found.add(deliv_name)
        missing = wanted - found
        if missing:
            raise ValueError(
                f"Deliverable(s) not found in projects.yaml: {', '.join(sorted(missing))}"
            )

    return repos


def _select_repos(repos: list[str]) -> list[str]:
    """Interactive checkbox to filter the repo list before processing begins."""
    choices = [questionary.Choice(repo, checked=True) for repo in repos]
    selected = questionary.checkbox("Select repos to process:", choices=choices).ask()
    if selected is None:  # Ctrl-C
        sys.exit("Aborted.")
    if not selected:
        sys.exit("No repos selected; exiting.")
    return selected


def _find_zuul_file(worktree_dir: pathlib.Path) -> pathlib.Path | None:
    for candidate in (
        worktree_dir / ".zuul.yaml",
        worktree_dir / "zuul.d" / "project.yaml",
    ):
        if candidate.exists():
            return candidate
    return None


class _AlreadyPresent(Exception):
    pass


def _make_yaml() -> ruamellib.YAML:
    ryaml = ruamellib.YAML()
    ryaml.yaml.preserve_quotes = True
    ryaml.yaml.explicit_start = True
    return ryaml


def _add_next_jobs_template(zuul_path: pathlib.Path) -> None:
    """Insert openstack-python3-next-jobs after openstack-python3-jobs."""
    ryaml = _make_yaml()

    with zuul_path.open() as f:
        data = ryaml.load(f)

    project = None
    for block in data:
        if isinstance(block, dict) and "project" in block:
            project = block["project"]
            break

    if project is None:
        raise ValueError("No 'project' block found in zuul file")

    templates = project.get("templates")
    if not templates:
        raise ValueError("No 'templates' key found in project block")

    if "openstack-python3-next-jobs" in templates:
        raise _AlreadyPresent

    try:
        idx = templates.index("openstack-python3-jobs")
    except ValueError:
        raise ValueError(
            "'openstack-python3-jobs' not found in templates list"
        ) from None

    templates.insert(idx + 1, "openstack-python3-next-jobs")

    with zuul_path.open("w") as f:
        ryaml.dump(data, f)


def _resolve_base_ref(repo_dir: pathlib.Path) -> str:
    for ref in ("origin/master", "origin/main"):
        proc = _run(["git", "rev-parse", "--verify", ref], cwd=repo_dir, check=False)
        if proc.returncode == 0:
            return ref
    raise ValueError("Neither origin/master nor origin/main found")


def _cleanup_worktree(result: RepoResult) -> None:
    if result.repo_dir and result.worktree_dir:
        _run(
            ["git", "worktree", "remove", "--force", str(result.worktree_dir)],
            cwd=result.repo_dir,
            check=False,
        )
        shutil.rmtree(result.worktree_dir, ignore_errors=True)
        result.worktree_dir = None


def prepare_repo(repo_name: str, root_dir: pathlib.Path) -> RepoResult:
    """Phase 1: fetch, worktree, pre-commit autoupdate, zuul edit, commit."""
    result = RepoResult(repo=repo_name)
    local_name = repo_name.split("/")[-1]
    repo_dir = root_dir / local_name
    worktree_dir = (
        pathlib.Path("/tmp") / f"{local_name}-{BRANCH_NAME}-{uuid.uuid4().hex[:8]}"
    )

    if not repo_dir.is_dir():
        result.message = f"Local directory not found: {repo_dir}"
        return result

    if not (repo_dir / ".git").exists():
        result.message = f"Not a git repository: {repo_dir}"
        return result

    result.repo_dir = repo_dir

    try:
        result.details.append("Fetching...")
        _run(["git", "fetch", "--all", "--prune"], cwd=repo_dir)

        base_ref = _resolve_base_ref(repo_dir)
        result.base_ref = base_ref
        result.details.append(f"Creating worktree from {base_ref}")
        _run(["git", "branch", "-D", BRANCH_NAME], cwd=repo_dir, check=False)
        _run(
            ["git", "worktree", "add", "-b", BRANCH_NAME, str(worktree_dir), base_ref],
            cwd=repo_dir,
        )
        result.worktree_dir = worktree_dir

        pre_commit_cfg = worktree_dir / ".pre-commit-config.yaml"
        if not pre_commit_cfg.exists():
            result.details.append("No .pre-commit-config.yaml; skipping autoupdate")
        else:
            result.details.append("Running pre-commit autoupdate...")
            _run(["pre-commit", "autoupdate"], cwd=worktree_dir)
            proc = _run(["git", "status", "--porcelain"], cwd=worktree_dir)
            if proc.stdout.strip():
                _run(["git", "commit", "-asm", PRECOMMIT_COMMIT_MSG], cwd=worktree_dir)
                result.details.append("Committed pre-commit changes")
            else:
                result.details.append("pre-commit autoupdate: no changes")

        zuul_file = _find_zuul_file(worktree_dir)
        if zuul_file is None:
            result.message = "No .zuul.yaml or zuul.d/project.yaml found"
            _cleanup_worktree(result)
            return result

        zuul_rel = zuul_file.relative_to(worktree_dir)
        result.details.append(f"Modifying {zuul_rel}...")
        try:
            _add_next_jobs_template(zuul_file)
        except _AlreadyPresent:
            result.skipped = True
            result.message = "openstack-python3-next-jobs already present"
            _cleanup_worktree(result)
            return result

        _run(["git", "commit", "-asm", ZUUL_COMMIT_MSG], cwd=worktree_dir)
        result.details.append("Committed zuul change")
        result.message = "Ready for review"

    except subprocess.CalledProcessError as exc:
        stderr = exc.stderr.strip() if exc.stderr else ""
        stdout = exc.stdout.strip() if exc.stdout else ""
        result.message = (
            f"Command failed: {' '.join(exc.cmd)}"
            + (f"\n  stdout: {stdout}" if stdout else "")
            + (f"\n  stderr: {stderr}" if stderr else "")
        )
        _cleanup_worktree(result)
    except ValueError as exc:
        result.message = str(exc)
        _cleanup_worktree(result)
    except Exception as exc:
        result.message = f"Unexpected error: {exc}"
        _cleanup_worktree(result)

    return result


def submit_repo(result: RepoResult) -> RepoResult:
    """Phase 2 (confirmed): submit via git review then clean up."""
    assert result.worktree_dir is not None
    try:
        result.details.append("Submitting with git review...")
        _run(["git", "review", "-y"], cwd=result.worktree_dir)
        result.success = True
        result.message = "Done"
    except subprocess.CalledProcessError as exc:
        stderr = exc.stderr.strip() if exc.stderr else ""
        stdout = exc.stdout.strip() if exc.stdout else ""
        result.message = (
            "git review failed"
            + (f"\n  stdout: {stdout}" if stdout else "")
            + (f"\n  stderr: {stderr}" if stderr else "")
        )
    finally:
        _cleanup_worktree(result)
    return result


def abort_repo(result: RepoResult) -> RepoResult:
    """Phase 2 (declined): clean up without submitting."""
    result.aborted = True
    result.message = "Aborted by user"
    _cleanup_worktree(result)
    return result


def _prompt_confirm(
    prepared: list[RepoResult],
) -> tuple[list[RepoResult], list[RepoResult]]:
    to_submit: list[RepoResult] = []
    to_abort: list[RepoResult] = []

    for r in sorted(prepared, key=lambda r: r.repo):
        print()
        print(f"{'=' * 72}")
        print(f"  {r.repo}  (branch: {BRANCH_NAME}, worktree: {r.worktree_dir})")
        print(f"{'=' * 72}")
        print()
        with subprocess.Popen(
            ["git", "log", "--reverse", "--color=always", "-p", f"{r.base_ref}..HEAD"],
            cwd=r.worktree_dir,
            stdout=subprocess.PIPE,
        ) as git_proc:
            subprocess.run(["less", "-R"], stdin=git_proc.stdout)
        print()
        answer = questionary.confirm(
            f"Submit {r.repo} for Gerrit review?", default=False
        ).ask()
        (to_submit if answer else to_abort).append(r)

    return to_submit, to_abort


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "root_dir",
        type=pathlib.Path,
        help="Root directory containing local OpenStack repo clones (e.g. ~/Development/openstack)",
    )
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument(
        "--org",
        metavar="NAME",
        help="Process all repos under this team/organization (e.g. oslo, nova)",
    )
    target.add_argument(
        "--deliverable",
        nargs="+",
        metavar="NAME",
        help="Process repos for these specific deliverables (e.g. oslo.messaging nova)",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=4,
        metavar="N",
        help="Number of parallel workers (default: 4)",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable debug logging",
    )

    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-8s %(message)s",
        datefmt="%H:%M:%S",
    )

    root_dir = args.root_dir.expanduser().resolve()

    governance_dir = root_dir / "governance"
    if not governance_dir.is_dir():
        sys.exit(f"error: governance repo not found at {governance_dir}")

    projects_yaml = governance_dir / "reference" / "projects.yaml"
    if not projects_yaml.exists():
        sys.exit(f"error: {projects_yaml} does not exist")

    LOG.info("Loading %s", projects_yaml)
    with projects_yaml.open() as f:
        projects = ruamel.yaml.YAML(typ="safe").load(f)

    try:
        repos = find_repos(projects, args.org, args.deliverable)
    except ValueError as exc:
        sys.exit(f"error: {exc}")

    if not repos:
        sys.exit("error: no repos found for the given criteria")

    repos = _select_repos(repos)
    LOG.info("Selected %d repo(s) for processing", len(repos))

    # Phase 1: prepare all repos in parallel
    all_results: list[RepoResult] = []
    prepared: list[RepoResult] = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as executor:
        futures = {
            executor.submit(prepare_repo, repo, root_dir): repo for repo in repos
        }
        for future in concurrent.futures.as_completed(futures):
            result = future.result()
            all_results.append(result)
            if result.worktree_dir is not None:
                prepared.append(result)
                tag = "PREP"
            elif result.skipped:
                tag = "SKIP"
            else:
                tag = "FAIL"
            LOG.info("[%s] %s: %s", tag, result.repo, result.message)

    # Phase 2: confirm then submit or abort
    if not prepared:
        LOG.info("No repos were successfully prepared; nothing to submit.")
    else:
        to_submit, to_abort = _prompt_confirm(prepared)
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=args.workers
        ) as executor:
            futures2 = [executor.submit(submit_repo, r) for r in to_submit] + [
                executor.submit(abort_repo, r) for r in to_abort
            ]
            for future in concurrent.futures.as_completed(futures2):
                result = future.result()
                if result.success:
                    tag = "OK  "
                elif result.aborted:
                    tag = "ABRT"
                else:
                    tag = "FAIL"
                LOG.info("[%s] %s: %s", tag, result.repo, result.message)

    # Report
    all_results.sort(key=lambda r: r.repo)
    succeeded = [r for r in all_results if r.success]
    skipped = [r for r in all_results if r.skipped]
    aborted = [r for r in all_results if r.aborted]
    failed = [
        r for r in all_results if not r.success and not r.skipped and not r.aborted
    ]

    print()
    print("=" * 72)
    print("REPORT")
    print("=" * 72)

    if succeeded:
        print(f"\nSucceeded ({len(succeeded)}):")
        for r in succeeded:
            print(f"  + {r.repo}")
            for detail in r.details:
                print(f"      {detail}")

    if skipped:
        print(f"\nSkipped ({len(skipped)}):")
        for r in skipped:
            print(f"  ~ {r.repo}: {r.message}")

    if aborted:
        print(f"\nAborted ({len(aborted)}):")
        for r in aborted:
            print(f"  - {r.repo}")

    if failed:
        print(f"\nFailed ({len(failed)}):")
        for r in failed:
            print(f"  x {r.repo}")
            print(f"      {r.message}")

    print()
    print(
        f"Total: {len(repos)} | "
        f"Succeeded: {len(succeeded)} | "
        f"Skipped: {len(skipped)} | "
        f"Aborted: {len(aborted)} | "
        f"Failed: {len(failed)}"
    )

    sys.exit(0 if not failed else 1)


if __name__ == "__main__":
    main()
