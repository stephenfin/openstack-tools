#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "questionary",
#   "ruamel.yaml",
#   "tomlkit",
# ]
# ///
"""
Bulk-update Python version metadata across OpenStack repos.

For each repo resolved from the OpenStack governance projects.yaml, this script:

  1. Fetches latest changes from all remotes
  2. Creates a worktree in /tmp on a new 'update-python-versions' branch
  3. Updates pyproject.toml:
     - requires-python to the new minimum
     - Python version classifiers (remove old, add missing up to maximum)
     - Removes tool.ruff target-version if present
     - Updates tool.mypy python_version to the new minimum
  4. Updates pyXY references in Zuul config files
  5. Commits the changes

After all repos are prepared in parallel, a diff is shown and the user is
asked to confirm before submitting reviews with git review -y.
"""

import functools
import logging
import pathlib
import re
import sys

import tomlkit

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

BRANCH_NAME = "update-python-versions"

_CLASSIFIER_PREFIX = "Programming Language :: Python :: "
_CLASSIFIER_VERSION_RE = re.compile(r"^\d+\.\d+$")


def _parse_version(version_str: str) -> tuple[int, int]:
    major, minor = version_str.split(".")
    return int(major), int(minor)


def _update_requires_python(
    project: tomlkit.items.Table,
    min_version: str,
    result: RepoResult,
) -> str | None:
    """Update requires-python. Returns the old minimum or None on error."""
    old_value = project.get("requires-python", "")
    match = re.fullmatch(r">=\s*(\d+\.\d+)", old_value.strip())
    if not match:
        result.message = (
            f"Unsupported requires-python format: {old_value!r} "
            f"(expected '>=X.Y' with no additional specifiers)"
        )
        return None

    old_min = match.group(1)
    if old_min == min_version:
        return old_min

    project["requires-python"] = f">={min_version}"
    result.details.append(f"requires-python: >={old_min} -> >={min_version}")
    return old_min


def _update_classifiers(
    project: tomlkit.items.Table,
    min_version: str,
    max_version: str,
    result: RepoResult,
) -> None:
    """Remove classifiers below min, add missing up to max."""
    classifiers = project.get("classifiers")
    if classifiers is None:
        return

    version_classifiers = [
        c
        for c in classifiers
        if c.startswith(_CLASSIFIER_PREFIX)
        and _CLASSIFIER_VERSION_RE.match(c[len(_CLASSIFIER_PREFIX) :])
    ]
    if not version_classifiers:
        return

    min_parts = _parse_version(min_version)
    max_parts = _parse_version(max_version)

    first_idx = min(classifiers.index(c) for c in version_classifiers)

    removed = []
    for c in version_classifiers:
        v = c[len(_CLASSIFIER_PREFIX) :]
        if _parse_version(v) < min_parts or _parse_version(v) > max_parts:
            classifiers.remove(c)
            removed.append(v)
    if removed:
        result.details.append(f"Removed classifiers: {', '.join(removed)}")

    major = min_parts[0]
    added = []
    insert_at = first_idx
    for minor in range(min_parts[1], max_parts[1] + 1):
        classifier = f"{_CLASSIFIER_PREFIX}{major}.{minor}"
        if classifier not in classifiers:
            classifiers.insert(insert_at, classifier)
            added.append(f"{major}.{minor}")
        insert_at = classifiers.index(classifier) + 1
    if added:
        result.details.append(f"Added classifiers: {', '.join(added)}")


def _remove_ruff_target_version(
    doc: tomlkit.TOMLDocument,
    result: RepoResult,
) -> None:
    tool = doc.get("tool")
    if tool is None:
        return
    ruff = tool.get("ruff")
    if ruff is None:
        return
    if "target-version" in ruff:
        del ruff["target-version"]
        result.details.append("Removed tool.ruff.target-version")


def _update_mypy_python_version(
    doc: tomlkit.TOMLDocument,
    min_version: str,
    result: RepoResult,
) -> None:
    tool = doc.get("tool")
    if tool is None:
        return
    mypy = tool.get("mypy")
    if mypy is None:
        return
    if "python_version" in mypy:
        old = mypy["python_version"]
        mypy["python_version"] = min_version
        result.details.append(f"tool.mypy.python_version: {old} -> {min_version}")


def _update_zuul_files(
    worktree_dir: pathlib.Path,
    old_min: str,
    new_min: str,
    result: RepoResult,
) -> None:
    old_tag = "py" + old_min.replace(".", "")
    new_tag = "py" + new_min.replace(".", "")
    pattern = re.compile(re.escape(old_tag) + r"(?!\d)")

    zuul_files: list[pathlib.Path] = []
    zuul_yaml = worktree_dir / ".zuul.yaml"
    if zuul_yaml.exists():
        zuul_files.append(zuul_yaml)
    zuul_d = worktree_dir / "zuul.d"
    if zuul_d.is_dir():
        zuul_files.extend(sorted(zuul_d.glob("*.yaml")))

    for zuul_file in zuul_files:
        text = zuul_file.read_text()
        new_text = pattern.sub(new_tag, text)
        if new_text != text:
            zuul_file.write_text(new_text)
            rel = zuul_file.relative_to(worktree_dir)
            result.details.append(f"Updated {rel}: {old_tag} -> {new_tag}")


def prepare_repo(
    repo_name: str,
    root_dir: pathlib.Path,
    min_version: str,
    max_version: str,
) -> RepoResult:
    """Setup worktree, update pyproject.toml and zuul files, commit."""
    result = setup_worktree(repo_name, root_dir, BRANCH_NAME)
    if result.worktree_dir is None:
        return result

    try:
        worktree_dir = result.worktree_dir

        pyproject_path = worktree_dir / "pyproject.toml"
        if not pyproject_path.exists():
            result.message = "No pyproject.toml found"
            cleanup_worktree(result)
            return result

        doc = tomlkit.parse(pyproject_path.read_text())

        if "project" not in doc:
            result.skipped = True
            result.message = "No [project] table in pyproject.toml"
            cleanup_worktree(result)
            return result

        project = doc["project"]

        old_min = _update_requires_python(project, min_version, result)
        if old_min is None:
            cleanup_worktree(result)
            return result

        if old_min == min_version:
            result.skipped = True
            result.message = f"requires-python already set to >={min_version}"
            cleanup_worktree(result)
            return result

        _update_classifiers(project, min_version, max_version, result)
        _remove_ruff_target_version(doc, result)
        _update_mypy_python_version(doc, min_version, result)

        pyproject_path.write_text(tomlkit.dumps(doc))

        _update_zuul_files(worktree_dir, old_min, min_version, result)

        proc = run(["git", "status", "--porcelain"], cwd=worktree_dir)
        if not proc.stdout.strip():
            result.skipped = True
            result.message = "No changes needed"
            cleanup_worktree(result)
            return result

        reno_dir = worktree_dir / "releasenotes" / "notes"
        if reno_dir.is_dir():
            _, old_minor = _parse_version(old_min)
            run(
                ["reno", "new", f"drop-python-3.{old_minor}"],
                cwd=worktree_dir,
            )
            for note in reno_dir.glob(f"drop-python-3.{old_minor}-*.yaml"):
                note.write_text(
                    f"---\n"
                    f"upgrade:\n"
                    f"  - |\n"
                    f"    Support for Python {old_min} has been dropped."
                    f" The minimum version of Python now\n"
                    f"    supported is {min_version}.\n"
                )
                run(["git", "add", str(note)], cwd=worktree_dir)
                rel = note.relative_to(worktree_dir)
                result.details.append(f"Generated release note: {rel}")

        run(
            ["pre-commit", "run", "-a"],
            cwd=worktree_dir,
            check=False,
        )

        commit_msg = f"Drop Python {old_min} support"
        run(["git", "commit", "-asm", commit_msg], cwd=worktree_dir)
        result.details.append("Committed changes")
        result.message = "Ready for review"

    except Exception as exc:
        handle_prepare_error(result, exc)

    return result


def main() -> None:
    parser = add_common_arguments(description=__doc__)
    parser.add_argument(
        "--minimum",
        required=True,
        metavar="X.Y",
        help="New minimum Python version (e.g. 3.11)",
    )
    parser.add_argument(
        "--maximum",
        required=True,
        metavar="X.Y",
        help="Maximum Python version to include in classifiers (e.g. 3.14)",
    )
    args = parser.parse_args()

    for label, val in [
        ("--minimum", args.minimum),
        ("--maximum", args.maximum),
    ]:
        if not re.match(r"^\d+\.\d+$", val):
            parser.error(f"{label} must be in X.Y format (got {val!r})")
    if _parse_version(args.minimum) >= _parse_version(args.maximum):
        parser.error("--minimum must be less than --maximum")

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-8s %(message)s",
        datefmt="%H:%M:%S",
    )

    root_dir, repos = load_repos(args)

    prepare_fn = functools.partial(
        prepare_repo,
        min_version=args.minimum,
        max_version=args.maximum,
    )

    sys.exit(run_pipeline(repos, root_dir, BRANCH_NAME, prepare_fn, args.workers))


if __name__ == "__main__":
    main()
