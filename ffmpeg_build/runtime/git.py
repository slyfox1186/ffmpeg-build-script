"""Git snapshot management for the `*-git` packages.

A Git package's "version" is the commit that was actually checked out, not the
commit the remote advertised: a branch can advance between `ls-remote` and
`clone`, and recording the advertised one would make the marker a claim the
workspace does not support.
"""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Callable
from pathlib import Path

from .errors import BuildError
from .exec import Runner
from .logging import Logger
from .paths import safe_remove_tree

_REPO_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
_COMMIT = re.compile(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})")

CLONE_MODES = ("shallow", "recurse", "pinned")


class GitCloner:
    """Clones an upstream repository into the package cache."""

    def __init__(
        self,
        *,
        runner: Runner,
        logger: Logger,
        packages: Path,
        clone_timeout: int = 1800,
        operation_timeout: int = 120,
        register_temporary: Callable[[Path], None] | None = None,
        unregister_temporary: Callable[[Path], None] | None = None,
    ) -> None:
        self.runner = runner
        self.logger = logger
        self.packages = packages
        self.clone_timeout = clone_timeout
        self.operation_timeout = operation_timeout
        self._register = register_temporary or (lambda _path: None)
        self._unregister = unregister_temporary or (lambda _path: None)

    def local_head(self, directory: Path) -> str | None:
        completed = self.runner.capture(
            [
                "git",
                "-C",
                str(directory),
                "rev-parse",
                "--resolve-git-dir",
                ".git",
                "--verify",
                "HEAD^{commit}",
            ],
            timeout=self.operation_timeout,
        )
        if completed.returncode != 0:
            return None
        # Git prints the verified local .git directory or gitfile target, then the commit.
        commit = completed.stdout.rstrip("\n").rsplit("\n", 1)[-1]
        return commit if _COMMIT.fullmatch(commit) else None

    def clone(
        self,
        repository_url: str,
        repository_name: str,
        mode: str = "shallow",
        *,
        reference: str | None = None,
        expected_commit: str | None = None,
        timeout: int | None = None,
    ) -> str | None:
        """Clone and publish a snapshot, returning the checked-out commit."""
        if not repository_url.startswith("https://") or any(
            ord(character) < 0x20 for character in repository_url
        ):
            self.logger.warn("git clone requires a valid HTTPS repository URL.")
            return None
        if not _REPO_NAME.match(repository_name):
            self.logger.warn("git clone received an invalid repository name.")
            return None
        if mode not in CLONE_MODES:
            raise BuildError(f"Unsupported git clone mode '{mode}' for '{repository_name}'.")

        target_directory = self.packages / repository_name
        arguments = [
            "git",
            "-c",
            "protocol.allow=never",
            "-c",
            "protocol.https.allow=always",
            "clone",
            "--quiet",
        ]
        if mode == "shallow":
            arguments += ["--depth", "1"]
        elif mode == "recurse":
            arguments += ["--depth", "1", "--recurse-submodules", "--shallow-submodules"]
        else:
            if (
                reference is not None
                or expected_commit is None
                or not _COMMIT.fullmatch(expected_commit)
            ):
                raise BuildError("A pinned clone requires a full commit ID and no branch or tag.")
            # A recorded commit can predate every current branch tip.
            arguments.append("--no-checkout")
        if reference is not None:
            arguments += ["--branch", reference]
        arguments += ["--", repository_url]

        environment = {"GIT_TERMINAL_PROMPT": "0"}
        attempts = 2
        for attempt in range(1, attempts + 1):
            # A fresh staging directory per attempt: a failed clone can leave a
            # partial tree that git refuses to clone into again.
            clone_parent = Path(
                tempfile.mkdtemp(prefix=f".clone-{repository_name}.", dir=self.packages)
            )
            self._register(clone_parent)
            clone_directory = clone_parent / "repository"
            status = self.runner.run_logged(
                [*arguments, str(clone_directory)],
                env_overrides=environment,
                timeout=self.clone_timeout if timeout is None else min(self.clone_timeout, timeout),
                download=repository_name,
            )
            if status == 0:
                break
            self._discard(clone_parent)
            if attempt < attempts:
                self.logger.warn(f"Failed to clone '{repository_url}'; retrying once.")
        else:
            self.logger.warn(f"Failed to clone '{repository_url}' after {attempts} attempts.")
            return None

        if mode == "pinned":
            assert expected_commit is not None
            status = self.runner.run_logged(
                ["git", "checkout", "--quiet", "--detach", expected_commit, "--"],
                cwd=clone_directory,
                timeout=self.operation_timeout,
            )
            if status != 0:
                self._discard(clone_parent)
                return None

        actual_commit = self.local_head(clone_directory)
        if actual_commit is None or (
            expected_commit is not None and actual_commit != expected_commit
        ):
            self._discard(clone_parent)
            self.logger.warn(
                f"Cloned '{repository_url}', but its checked-out commit did not match the requested release."
            )
            return None

        if target_directory.is_symlink():
            raise BuildError(f"Refusing a symlinked Git destination: '{target_directory}'.")
        previous = clone_parent / ".previous-checkout"
        had_previous = target_directory.exists()
        # Once this directory can hold the old source, abort cleanup must leave
        # it alone. This also covers a signal immediately after the first rename.
        self._unregister(clone_parent)
        try:
            if had_previous:
                os.rename(target_directory, previous)
            try:
                os.rename(clone_directory, target_directory)
            except BaseException:
                if had_previous:
                    try:
                        os.rename(previous, target_directory)
                    except OSError as restore_error:
                        raise BuildError(
                            f"Git source restoration failed; recovery files remain at '{previous}'."
                        ) from restore_error
                raise
        except OSError as error:
            self._discard(clone_parent)
            self.logger.warn(
                f"Failed to publish the completed clone for '{repository_name}': {error}"
            )
            return None
        self._discard(clone_parent)
        return actual_commit

    def _discard(self, clone_parent: Path) -> None:
        """Remove a staging directory that will not be published."""
        safe_remove_tree(clone_parent, self.packages)
        self._unregister(clone_parent)
