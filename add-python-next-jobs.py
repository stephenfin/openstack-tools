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

import logging
import pathlib
import sys

import ruamellib
from common import (
    RepoResult,
    add_common_arguments,
    cleanup_worktree,
    handle_prepare_error,
    load_repos,
    run,
    run_pipeline,
    setup_worktree,
)

LOG = logging.getLogger(__name__)

BRANCH_NAME = "python-next-jobs"
PRECOMMIT_COMMIT_MSG = "pre-commit: Bump versions"
ZUUL_COMMIT_MSG = """zuul: Use openstack-python3-next-jobs template

Test the project against the latest and greatest Python versions.
"""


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


def prepare_repo(repo_name: str, root_dir: pathlib.Path) -> RepoResult:
    """Fetch, worktree, pre-commit autoupdate, zuul edit, commit."""
    result = setup_worktree(repo_name, root_dir, BRANCH_NAME)
    if result.worktree_dir is None:
        return result

    try:
        worktree_dir = result.worktree_dir

        pre_commit_cfg = worktree_dir / ".pre-commit-config.yaml"
        if not pre_commit_cfg.exists():
            result.details.append("No .pre-commit-config.yaml; skipping autoupdate")
        else:
            result.details.append("Running pre-commit autoupdate...")
            run(["pre-commit", "autoupdate"], cwd=worktree_dir)
            proc = run(["git", "status", "--porcelain"], cwd=worktree_dir)
            if proc.stdout.strip():
                run(
                    ["git", "commit", "-asm", PRECOMMIT_COMMIT_MSG],
                    cwd=worktree_dir,
                )
                result.details.append("Committed pre-commit changes")
            else:
                result.details.append("pre-commit autoupdate: no changes")

        zuul_file = _find_zuul_file(worktree_dir)
        if zuul_file is None:
            result.message = "No .zuul.yaml or zuul.d/project.yaml found"
            cleanup_worktree(result)
            return result

        zuul_rel = zuul_file.relative_to(worktree_dir)
        result.details.append(f"Modifying {zuul_rel}...")
        try:
            _add_next_jobs_template(zuul_file)
        except _AlreadyPresent:
            result.skipped = True
            result.message = "openstack-python3-next-jobs already present"
            cleanup_worktree(result)
            return result

        run(["git", "commit", "-asm", ZUUL_COMMIT_MSG], cwd=worktree_dir)
        result.details.append("Committed zuul change")
        result.message = "Ready for review"

    except Exception as exc:
        handle_prepare_error(result, exc)

    return result


def main() -> None:
    parser = add_common_arguments(description=__doc__)
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-8s %(message)s",
        datefmt="%H:%M:%S",
    )

    root_dir, repos = load_repos(args)
    sys.exit(run_pipeline(repos, root_dir, BRANCH_NAME, prepare_repo, args.workers))


if __name__ == "__main__":
    main()
