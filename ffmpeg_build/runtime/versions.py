"""Upstream release discovery.

A fetcher returns a version string, or None when upstream could not be reached
or published nothing usable; the GNU mirror and x264 lookups raise instead,
because their failure has no recorded version to fall back on. Enabled
packages fail explicitly; there is no fixed-version fallback that could
masquerade as the latest release.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from .errors import BuildError
from .exec import Runner, transfer_failure
from .logging import Logger
from .settings import DEFAULTS, integer_setting
from .versioncmp import version_sort

# mirrors.ibiblio.org is deliberately absent: its HTTPS listener stalls TCP
# accept and the TLS handshake for 5-15 seconds while plain HTTP answers at once.
GNU_PRIMARY_MIRROR = "https://mirror.team-cymru.com/gnu"
GNU_FALLBACK_MIRROR = "https://mirror.csclub.uwaterloo.ca/gnu"
_GNU_INDEX = re.compile(
    "^(?:"
    + "|".join(
        re.escape(base)
        for base in ("https://ftp.gnu.org/gnu", GNU_PRIMARY_MIRROR, GNU_FALLBACK_MIRROR)
    )
    + ")/(.*)$"
)

DEFAULT_VERSION_PATTERN = re.compile(r"^[0-9]+(\.[0-9]+){1,3}$")
_REPO_NAME = re.compile(r"^[a-zA-Z0-9._/-]+$")
_COMMIT = re.compile(r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$")


def is_full_commit(value: str) -> bool:
    """True for a complete SHA-1 or SHA-256 Git object name."""
    return _COMMIT.fullmatch(value) is not None


class VersionResolver:
    """Queries upstream tag lists and release indexes."""

    def __init__(
        self,
        runner: Runner,
        logger: Logger,
        *,
        git_timeout: int = int(DEFAULTS["GIT_OPERATION_TIMEOUT"]),
    ) -> None:
        self.runner = runner
        self.logger = logger
        self.git_timeout = git_timeout

    # -- transport -------------------------------------------------------

    def fetch_text(
        self, url: str, *, max_time: int | None = None, connect_timeout: int = 5
    ) -> str | None:
        """Fetch a release index page.

        HTTPS is pinned across redirects here exactly as it is for archive
        downloads: a version index that can be redirected to plain HTTP decides
        which bytes get compiled.
        """
        if max_time is None:
            max_time = integer_setting("VERSION_CHECK_MAX_TIME")
        completed = self.runner.capture(
            [
                "curl",
                "--disable",
                "--proto",
                "=https",
                "--proto-redir",
                "=https",
                "--tlsv1.2",
                "-fsSL",
                "--max-time",
                str(max_time),
                "--connect-timeout",
                str(connect_timeout),
                url,
            ],
            timeout=max_time + connect_timeout + 10,
        )
        if completed.returncode != 0:
            self.logger.warn(
                f"Could not read '{url}'. {transfer_failure(completed.returncode)} "
                f"{completed.stderr.strip()}"
            )
            return None
        return completed.stdout

    def remote_tag_names(self, repository_url: str) -> list[str] | None:
        if not repository_url.startswith("https://"):
            self.logger.warn(
                "Cannot query Git tags over this protocol. Use an HTTPS repository URL."
            )
            return None
        completed = self.runner.capture(
            [
                "git",
                "-c",
                "protocol.allow=never",
                "-c",
                "protocol.https.allow=always",
                "ls-remote",
                "--tags",
                "--refs",
                repository_url,
            ],
            env_overrides={"GIT_TERMINAL_PROMPT": "0"},
            timeout=self.git_timeout,
        )
        if completed.returncode != 0:
            self.logger.warn(
                f"Git tag lookup failed for '{repository_url}' (exit {completed.returncode}): "
                f"{completed.stderr.strip() or 'no diagnostic output'}"
            )
            return None
        tags: list[str] = []
        for line in completed.stdout.splitlines():
            _, separator, reference = line.partition("refs/tags/")
            if separator and reference:
                tags.append(reference)
        return tags

    def remote_head_commit(self, repository_url: str, reference: str = "HEAD") -> str | None:
        completed = self.runner.capture(
            [
                "git",
                "-c",
                "protocol.allow=never",
                "-c",
                "protocol.https.allow=always",
                "ls-remote",
                repository_url,
                reference,
                *([reference + "^{}"] if reference.startswith("refs/tags/") else []),
            ],
            env_overrides={"GIT_TERMINAL_PROMPT": "0"},
            timeout=self.git_timeout,
        )
        if completed.returncode != 0:
            self.logger.warn(
                f"Git reference lookup failed for '{repository_url}' "
                f"('{reference}', exit {completed.returncode}): "
                f"{completed.stderr.strip() or 'no diagnostic output'}"
            )
            return None
        references = {}
        for line in completed.stdout.splitlines():
            fields = line.split()
            if len(fields) == 2 and _COMMIT.fullmatch(fields[0]):
                references[fields[1]] = fields[0]
        # Annotated tag objects are not commits. Prefer the peeled commit;
        # lightweight tags have only the unpeeled reference.
        return references.get(reference + "^{}") or references.get(reference)

    # -- selection -------------------------------------------------------

    @staticmethod
    def select_prefixed_version(
        references: Sequence[str],
        prefix: str = "v",
        version_pattern: re.Pattern[str] = DEFAULT_VERSION_PATTERN,
    ) -> str | None:
        """Pick the newest tag matching a prefix and shape.

        The shape is a full match on the part after the prefix, so a tag such
        as `v1.2.0-rc1` or `R72-RC1` is rejected by the numeric pattern itself.
        """
        versions: list[str] = []
        for reference in references:
            if prefix:
                if not reference.startswith(prefix):
                    continue
                version = reference[len(prefix) :]
            else:
                version = reference
            if not version_pattern.fullmatch(version):
                continue
            versions.append(version)
        if not versions:
            return None
        return version_sort(versions, reverse=True, unique=True)[0]

    # -- hosted forges ---------------------------------------------------

    def github_version(
        self,
        repository: str,
        prefix: str = "v",
        version_pattern: re.Pattern[str] = DEFAULT_VERSION_PATTERN,
    ) -> str | None:
        if not _REPO_NAME.match(repository):
            raise BuildError(f"Invalid repository name format: '{repository}'.")
        tags = self.remote_tag_names(f"https://github.com/{repository}.git")
        if tags is None:
            self.logger.warn(f"Failed to fetch tags for GitHub repository '{repository}'.")
            return None
        version = self.select_prefixed_version(tags, prefix, version_pattern)
        if version is None:
            suffix = f" starting with '{prefix}'" if prefix else ""
            self.logger.warn(f"No matching GitHub release tags{suffix} found for '{repository}'.")
        return version

    def gitlab_version(
        self,
        base_url: str,
        project: str,
        prefix: str = "v",
        version_pattern: re.Pattern[str] = DEFAULT_VERSION_PATTERN,
    ) -> str | None:
        if not base_url.startswith("https://") or not _REPO_NAME.match(project):
            return None
        tags = self.remote_tag_names(f"{base_url}/{project}.git")
        if tags is None:
            self.logger.warn(
                f"Could not read the GitLab release tags for '{project}' at '{base_url}'."
            )
            return None
        version = self.select_prefixed_version(tags, prefix, version_pattern)
        if version is None:
            suffix = f" starting with '{prefix}'" if prefix else ""
            self.logger.warn(f"No matching GitLab release tags{suffix} found for '{project}'.")
        return version

    # -- GNU mirrors -----------------------------------------------------

    def gnu_version(self, index_url: str) -> str | None:
        """Scrape a GNU mirror directory listing for the newest release.

        GNU paths are always read from the primary mirror and then the fallback,
        never from ftp.gnu.org: it rate-limits aggressively enough that a build
        touching four GNU packages regularly failed on it.
        """
        if not re.match(r"^https://[a-zA-Z0-9._/-]+\.[a-zA-Z0-9._/-]*$", index_url):
            raise BuildError(f"Invalid repository URL format: '{index_url}'.")

        gnu_path = _GNU_INDEX.match(index_url)
        if gnu_path:
            ordered_candidates = [
                f"{GNU_PRIMARY_MIRROR}/{gnu_path.group(1)}",
                f"{GNU_FALLBACK_MIRROR}/{gnu_path.group(1)}",
            ]
        else:
            ordered_candidates = [index_url]
        for url in ordered_candidates:
            listing = self.fetch_text(url)
            if listing is None:
                continue
            if "libtool" in url:
                pattern = re.compile(r"libtool-([0-9]+\.[0-9]+(?:\.[0-9]+)?)\.tar\.xz")
            elif "m4" in url:
                pattern = re.compile(r"m4-([0-9]+\.[0-9]+(?:\.[0-9]+)?)\.tar\.xz")
            elif "autoconf" in url:
                pattern = re.compile(r"autoconf-([0-9]+\.[0-9]+(?:\.[0-9]+)?)\.tar\.xz")
            elif "libiconv" in url:
                pattern = re.compile(r"libiconv-([0-9]+\.[0-9]+(?:\.[0-9]+)?)\.tar\.gz")
            else:
                pattern = re.compile(
                    r"[a-z]+-([0-9]+\.[0-9]+(?:\.[0-9]+)?)\.(?:tar\.gz|tar\.bz2|tar\.xz)"
                )
            ordered = version_sort(pattern.findall(listing), reverse=True, unique=True)
            if ordered:
                return ordered[0]
        raise BuildError(
            f"Failed to detect latest version from '{index_url}' "
            f"(tried: '{' '.join(ordered_candidates)}'). Check that a mirror lists matching release archives."
        )

    # -- index scrapers --------------------------------------------------

    def scrape_highest(
        self,
        url: str,
        pattern: str,
        *,
        max_time: int | None = None,
        connect_timeout: int = 5,
    ) -> str | None:
        listing = self.fetch_text(url, max_time=max_time, connect_timeout=connect_timeout)
        if listing is None:
            return None
        matches = re.findall(pattern, listing)
        ordered = version_sort(list(matches), reverse=True, unique=True)
        if not ordered:
            self.logger.warn(
                f"No matching release was listed at '{url}'. Check whether the published filenames or index format changed."
            )
            return None
        return ordered[0]
