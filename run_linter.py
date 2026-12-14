#!/usr/bin/env python3
"""Run static analysis and the repository's generated-contract checks."""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

from ffmpeg_build import registry
from ffmpeg_build.config import BuildSettings, default_states, render_config
from ffmpeg_build.runtime.dotenv import TEMPLATE_NAME, render_dotenv_example
from ffmpeg_build.runtime.settings import DOTENV_SETTINGS
from ffmpeg_build.usage import COMMAND, SCRIPT_NAME, SCRIPT_VERSION

REPO_ROOT = Path(__file__).resolve().parent
# Developer directories that .gitignore keeps out of the published repository.
# They are still checked whenever they exist in the checkout.
LOCAL_ONLY_DIRECTORIES = ("tests", "tools")


def checked_files(root: Path) -> set[bytes]:
    published = ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"]
    local_only = ["git", "ls-files", "-z", "--others", "--ignored", "--exclude-standard"]
    names: set[bytes] = set()
    for command in (published, [*local_only, "--", *LOCAL_ONLY_DIRECTORIES]):
        listing = subprocess.run(command, cwd=root, capture_output=True, check=True)
        names.update(listing.stdout.split(b"\0"))
    return names - {b""}


def mypy_targets(root: Path) -> list[str]:
    with (root / "pyproject.toml").open("rb") as handle:
        configured: list[str] = tomllib.load(handle)["tool"]["mypy"]["files"]
    return [name for name in configured if (root / name).exists()]


def contract_errors(root: Path) -> list[str]:
    errors: list[str] = []
    template = (root / "example.toml").read_text(encoding="utf-8")
    keys = set(tomllib.loads(template)["packages"])
    declared = [package.key for group in registry.GROUPS for package in group.packages]
    registered = set(registry.PACKAGE_NAMES)
    if keys != registered or len(set(declared)) != len(declared):
        errors.append(
            f"Template/registry mismatch: template-only={sorted(keys - registered)}, "
            f"registry-only={sorted(registered - keys)}; duplicate registry keys are forbidden."
        )
    if template != render_config(BuildSettings(), default_states()):
        errors.append(
            "example.toml differs from config.render_config() with the template defaults."
        )
    dotenv_template = root / TEMPLATE_NAME
    if not dotenv_template.is_file() or dotenv_template.read_text(
        encoding="utf-8"
    ) != render_dotenv_example(SCRIPT_NAME, DOTENV_SETTINGS):
        errors.append(f"{TEMPLATE_NAME} differs from render_dotenv_example(); regenerate it.")

    completed = subprocess.run(
        [sys.executable, "-B", str(root / SCRIPT_NAME), "--help"],
        cwd=root,
        env={**os.environ, "NO_COLOR": "1"},
        capture_output=True,
        text=True,
        check=False,
    )
    readme = (root / "README.md").read_text(encoding="utf-8")
    blocks = [
        block.replace("<version>", SCRIPT_VERSION, 1)
        for block in re.findall(r"```text\n(.*?)\n```", readme, re.S)
        if f"Usage: {COMMAND}" in block
    ]
    if completed.returncode:
        errors.append(
            f"Cannot check README.md because {SCRIPT_NAME} --help failed (status {completed.returncode}): {completed.stderr.strip() or 'Run the launcher with --help to check its output.'}"
        )
    elif blocks != [completed.stdout]:
        errors.append("README.md CLI block must match live --help byte for byte.")

    stage_flags = {
        node.value
        for path in (root / "ffmpeg_build/stages").glob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }
    for package in registry.PACKAGES.values():
        for flag in package.ffmpeg_flags:
            if flag not in stage_flags:
                errors.append(
                    f"{package.key} advertises {flag}, which is absent from build stages."
                )

    # Assembling the tokens keeps this checker from flagging its own source.
    forbidden = ("apt" + "-get", "apt" + "-cache")
    for raw_name in sorted(checked_files(root)):
        path = root / raw_name.decode("utf-8", "surrogateescape")
        if not path.is_file() or path.is_symlink():
            continue
        data = path.read_bytes()
        if b"\0" in data:
            continue
        try:
            content = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        for number, line in enumerate(content.splitlines(), 1):
            if line.rstrip(" \t") != line:
                errors.append(f"{path.relative_to(root)}:{number}: trailing whitespace")
            if path.suffix in (".py", ".sh", ".yml", ".yaml"):
                for token in forbidden:
                    if token in line:
                        errors.append(
                            f"{path.relative_to(root)}:{number}: use apt instead of {token}"
                        )
    return errors


def main() -> int:
    failed = False
    try:
        targets = mypy_targets(REPO_ROOT)
    except (OSError, KeyError, ValueError, TypeError) as error:
        print(
            f"Cannot read mypy targets from pyproject.toml: {error}. Check [tool.mypy].files.",
            file=sys.stderr,
        )
        return 1
    commands = (
        ("ruff", "check", "."),
        ("ruff", "format", "--check", "."),
        ("mypy", *targets),
    )
    for command in commands:
        try:
            result = subprocess.run([sys.executable, "-m", *command], cwd=REPO_ROOT, check=False)
        except OSError as error:
            print(
                f"Cannot run {command[0]} with '{sys.executable}': {error}. Check the project Python environment.",
                file=sys.stderr,
            )
            failed = True
            continue
        if result.returncode:
            print(
                f"Check '{' '.join(command)}' failed (status {result.returncode}). Review its diagnostics above and rerun the linter.",
                file=sys.stderr,
            )
            failed = True
    try:
        errors = contract_errors(REPO_ROOT)
    except subprocess.CalledProcessError as error:
        reason = (
            error.stderr.decode(errors="replace").strip()
            if error.stderr
            else "Check the Git checkout."
        )
        errors = [f"Cannot list repository files with Git (status {error.returncode}): {reason}"]
    except (OSError, ValueError, KeyError, TypeError, SyntaxError) as error:
        errors = [
            f"Unable to check repository contracts: {error}. Verify the source files and generated templates in '{REPO_ROOT}'."
        ]
    for diagnostic in errors:
        print(diagnostic, file=sys.stderr)
    if not errors:
        print(f"Repository contracts: OK ({len(registry.PACKAGE_NAMES)} packages)")
    return int(failed or bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
