"""Shared utilities for OpenStack bulk-update scripts."""

import argparse
import concurrent.futures
import logging
import pathlib
import shutil
import subprocess
import sys
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

import questionary
import ruamel.yaml

LOG = logging.getLogger(__name__)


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


def run(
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
                f"Deliverable(s) not found in projects.yaml: "
                f"{', '.join(sorted(missing))}"
            )

    return repos


def select_repos(repos: list[str]) -> list[str]:
    choices = [questionary.Choice(repo, checked=True) for repo in repos]
    selected = questionary.checkbox("Select repos to process:", choices=choices).ask()
    if selected is None:
        sys.exit("Aborted.")
    if not selected:
        sys.exit("No repos selected; exiting.")
    return selected


def resolve_base_ref(repo_dir: pathlib.Path) -> str:
    for ref in ("origin/master", "origin/main"):
        proc = run(["git", "rev-parse", "--verify", ref], cwd=repo_dir, check=False)
        if proc.returncode == 0:
            return ref
    raise ValueError("Neither origin/master nor origin/main found")


def cleanup_worktree(result: RepoResult) -> None:
    if result.repo_dir and result.worktree_dir:
        run(
            ["git", "worktree", "remove", "--force", str(result.worktree_dir)],
            cwd=result.repo_dir,
            check=False,
        )
        shutil.rmtree(result.worktree_dir, ignore_errors=True)
        result.worktree_dir = None


def setup_worktree(
    repo_name: str,
    root_dir: pathlib.Path,
    branch_name: str,
) -> RepoResult:
    """Fetch, resolve base ref, and create a worktree.

    Returns a RepoResult with worktree_dir set on success, or
    worktree_dir=None and message set on failure.
    """
    result = RepoResult(repo=repo_name)
    local_name = repo_name.split("/")[-1]
    repo_dir = root_dir / local_name
    worktree_dir = (
        pathlib.Path("/tmp") / f"{local_name}-{branch_name}-{uuid.uuid4().hex[:8]}"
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
        run(["git", "fetch", "--all", "--prune"], cwd=repo_dir)

        base_ref = resolve_base_ref(repo_dir)
        result.base_ref = base_ref
        result.details.append(f"Creating worktree from {base_ref}")
        run(["git", "branch", "-D", branch_name], cwd=repo_dir, check=False)
        run(
            [
                "git",
                "worktree",
                "add",
                "-b",
                branch_name,
                str(worktree_dir),
                base_ref,
            ],
            cwd=repo_dir,
        )
        result.worktree_dir = worktree_dir
    except subprocess.CalledProcessError as exc:
        stderr = exc.stderr.strip() if exc.stderr else ""
        stdout = exc.stdout.strip() if exc.stdout else ""
        result.message = (
            f"Command failed: {' '.join(exc.cmd)}"
            + (f"\n  stdout: {stdout}" if stdout else "")
            + (f"\n  stderr: {stderr}" if stderr else "")
        )
        cleanup_worktree(result)
    except ValueError as exc:
        result.message = str(exc)
        cleanup_worktree(result)

    return result


def handle_prepare_error(result: RepoResult, exc: Exception) -> None:
    """Set result.message from an exception and clean up the worktree."""
    if isinstance(exc, subprocess.CalledProcessError):
        stderr = exc.stderr.strip() if exc.stderr else ""
        stdout = exc.stdout.strip() if exc.stdout else ""
        result.message = (
            f"Command failed: {' '.join(exc.cmd)}"
            + (f"\n  stdout: {stdout}" if stdout else "")
            + (f"\n  stderr: {stderr}" if stderr else "")
        )
    elif isinstance(exc, ValueError):
        result.message = str(exc)
    else:
        result.message = f"Unexpected error: {exc}"
    cleanup_worktree(result)


def submit_repo(result: RepoResult) -> RepoResult:
    """Submit via git review then clean up."""
    assert result.worktree_dir is not None
    try:
        result.details.append("Submitting with git review...")
        run(["git", "review", "-y"], cwd=result.worktree_dir)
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
        cleanup_worktree(result)
    return result


def abort_repo(result: RepoResult) -> RepoResult:
    """Clean up without submitting."""
    result.aborted = True
    result.message = "Aborted by user"
    cleanup_worktree(result)
    return result


def prompt_confirm(
    prepared: list[RepoResult],
    branch_name: str,
) -> tuple[list[RepoResult], list[RepoResult]]:
    to_submit: list[RepoResult] = []
    to_abort: list[RepoResult] = []

    for r in sorted(prepared, key=lambda r: r.repo):
        print()
        print(f"{'=' * 72}")
        print(f"  {r.repo}  (branch: {branch_name}, worktree: {r.worktree_dir})")
        print(f"{'=' * 72}")
        print()
        with subprocess.Popen(
            [
                "git",
                "log",
                "--reverse",
                "--color=always",
                "-p",
                f"{r.base_ref}..HEAD",
            ],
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


def print_report(all_results: list[RepoResult], total_count: int) -> int:
    """Print summary report. Returns exit code (0 if no failures)."""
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
        f"Total: {total_count} | "
        f"Succeeded: {len(succeeded)} | "
        f"Skipped: {len(skipped)} | "
        f"Aborted: {len(aborted)} | "
        f"Failed: {len(failed)}"
    )

    return 1 if failed else 0


def add_common_arguments(description: str) -> argparse.ArgumentParser:
    """Create parser with the arguments shared by all bulk-update scripts."""
    parser = argparse.ArgumentParser(
        description=description,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "root_dir",
        type=pathlib.Path,
        help=(
            "Root directory containing local OpenStack repo clones "
            "(e.g. ~/Development/openstack)"
        ),
    )
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument(
        "--org",
        metavar="NAME",
        help=("Process all repos under this team/organization (e.g. oslo, nova)"),
    )
    target.add_argument(
        "--deliverable",
        nargs="+",
        metavar="NAME",
        help=(
            "Process repos for these specific deliverables (e.g. oslo.messaging nova)"
        ),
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
    return parser


def load_repos(args: argparse.Namespace) -> tuple[pathlib.Path, list[str]]:
    """Load projects.yaml, find repos, run interactive selection.

    Returns (resolved_root_dir, selected_repos).
    """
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

    return root_dir, select_repos(repos)


def run_pipeline(
    repos: list[str],
    root_dir: pathlib.Path,
    branch_name: str,
    prepare_fn: Callable[[str, pathlib.Path], RepoResult],
    workers: int = 4,
) -> int:
    """Run the full prepare-confirm-submit pipeline. Returns exit code."""
    LOG.info("Selected %d repo(s) for processing", len(repos))

    all_results: list[RepoResult] = []
    prepared: list[RepoResult] = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(prepare_fn, repo, root_dir): repo for repo in repos}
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

    if not prepared:
        LOG.info("No repos were successfully prepared; nothing to submit.")
    else:
        to_submit, to_abort = prompt_confirm(prepared, branch_name)
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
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

    return print_report(all_results, len(repos))
