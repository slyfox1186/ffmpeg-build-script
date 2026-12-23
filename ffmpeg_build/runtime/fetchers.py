"""Per-package release discovery.

Most packages resolve through `github_version` or `gitlab_version` with the
tag convention recorded in the tables at the bottom. The methods below cover
the rest: projects whose tags need their own shape, and projects that publish
no tag list this project can read and need an index scraper. `find_git_repo`
maps a recipe's upstream identifier onto the right resolver, and an identifier
it does not know is an error rather than a guess at a tag convention.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from dataclasses import dataclass

from .errors import BuildError
from .settings import integer_setting
from .versioncmp import version_sort
from .versions import DEFAULT_VERSION_PATTERN, VersionResolver

_THREE_PART = re.compile(r"^[0-9]+(\.[0-9]+){2}$")
# libjpeg-turbo and Fontconfig number development releases x.y.90 and up
# (libjpeg-turbo 3.1.90 is "3.2 beta1"; Fontconfig 2.13.91-2.13.96 preceded
# 2.14.0), as plain tags the numeric pattern would otherwise accept.
STABLE_RELEASE_PATTERN = re.compile(r"^[0-9]+\.[0-9]+\.(?:[0-9]|[1-8][0-9])(?:\.[0-9]+)?$")

FREEDESKTOP_PKG_CONFIG_GIT = "https://gitlab.freedesktop.org/pkg-config/pkg-config.git"
X265_BITBUCKET_GIT = "https://bitbucket.org/multicoreware/x265_git.git"
X265_GITHUB_GIT = "https://github.com/Multicorewareinc/x265.git"
X265_RELEASE_PATTERN = re.compile(r"^[0-9]+(\.[0-9]+){1,2}$")

# Which implementation a pkg-config version belongs to.
PKGCONF_SOURCE = "pkgconf"
FREEDESKTOP_SOURCE = "freedesktop"

# VideoLAN projects whose release tags carry no prefix.
VIDEOLAN_PROJECTS = frozenset({"videolan/libdvdread", "videolan/libdvdnav", "videolan/libudfread"})

# These are upstream tag naming conventions, never fixed release versions.
GIT_RELEASE_PREFIXES = {
    "av1-git": "v",
    "zimg-git": "release-",
    "ant-git": "rel/",
    "gpac-git": "v",
    "libgav1-git": "v",
    "libwebp-git": "v",
    "opencl-sdk-git": "v",
    "vulkan-headers-git": "v",
    "libplacebo": "v",
    "rubberband-git": "v",
    "lv2-git": "v",
}


@dataclass(frozen=True)
class ResolvedVersion:
    """A version plus which upstream produced it.

    FreeType publishes release tarballs and GitLab archives under different
    names, so its download URL depends on which source answered; pkg-config
    records whether pkgconf or freedesktop pkg-config was built.
    """

    version: str
    source: str = "release"


class PackageVersions:
    """Version fetchers for packages that need more than a tag list."""

    def __init__(self, resolver: VersionResolver) -> None:
        self.resolver = resolver
        self.logger = resolver.logger

    # -- freedesktop -----------------------------------------------------

    def freetype(self) -> ResolvedVersion | None:
        version = self.resolver.scrape_highest(
            "https://download.savannah.gnu.org/releases/freetype/",
            r"freetype-([0-9]+\.[0-9]+\.[0-9]+)\.tar\.(?:xz|gz|bz2)",
            max_time=integer_setting("FREEDESKTOP_RELEASE_INDEX_MAX_TIME"),
            connect_timeout=int(
                os.environ.get("FREEDESKTOP_RELEASE_CONNECT_TIMEOUT")
                or os.environ.get("DOWNLOAD_CONNECT_TIMEOUT")
                or "2"
            ),
        )
        if version:
            return ResolvedVersion(version, "release")
        self.logger.warn("FreeType release archive is unavailable; trying FreeDesktop GitLab.")
        hyphenated = self.resolver.gitlab_version(
            "https://gitlab.freedesktop.org",
            "freetype/freetype",
            "VER-",
            re.compile(r"^[0-9]+(-[0-9]+){2,3}$"),
        )
        if hyphenated:
            return ResolvedVersion(hyphenated.replace("-", "."), "gitlab")
        return None

    def fontconfig(self) -> str | None:
        # The legacy release directory stopped updating before the GitLab
        # releases. Upstream tags decide, so a reachable old mirror cannot
        # silently select an obsolete version; the mirror is only a download
        # fallback.
        version = self.resolver.gitlab_version(
            "https://gitlab.freedesktop.org", "fontconfig/fontconfig", "", STABLE_RELEASE_PATTERN
        )
        if version is None:
            self.logger.warn("Unable to discover the latest Fontconfig release from upstream tags.")
        return version

    # -- release indexes -------------------------------------------------

    def sdl2(self) -> str | None:
        # SDL2 and SDL3 share a repository and the same release tag prefix.
        version = self.resolver.github_version(
            "libsdl-org/SDL", "release-", re.compile(r"2\.[0-9]+\.[0-9]+")
        )
        if version is not None:
            return version
        self.logger.warn("SDL2 release tags unavailable on GitHub. Trying libsdl.org.")
        # The index also lists detached signatures ending in .tar.gz.sig.
        return self.resolver.scrape_highest(
            "https://www.libsdl.org/release/",
            r"(?<![\w.-])SDL2-(2\.[0-9]+\.[0-9]+)\.tar\.gz(?![\w.-])",
        )

    def lame(self) -> str | None:
        # Require both the release directory and filename to be numeric. The
        # feed also includes old beta releases in their own directories.
        return self.resolver.scrape_highest(
            "https://sourceforge.net/projects/lame/rss?path=/lame",
            r"/lame/[0-9]+(?:\.[0-9]+)+/lame-([0-9]+(?:\.[0-9]+)+)\.tar\.gz",
        )

    def gnutls(self) -> str | None:
        root = "https://www.gnupg.org/ftp/gcrypt/gnutls/"
        listing = self.resolver.fetch_text(root)
        if listing is None:
            return None
        series = re.findall(r'href="v([0-9]+\.[0-9]+)/?"', listing)
        for branch in version_sort(series, reverse=True, unique=True):
            releases = self.resolver.fetch_text(f"{root}v{branch}/")
            if releases is None:
                # A failed newer-series lookup must not silently choose an old series.
                return None
            matches = re.findall(rf"gnutls-({re.escape(branch)}\.[0-9]+)\.tar\.xz", releases)
            ordered = version_sort(matches, reverse=True, unique=True)
            if ordered:
                return ordered[0]
        return None

    def rust(self) -> str | None:
        text = self.resolver.fetch_text(
            "https://static.rust-lang.org/dist/channel-rust-stable.toml"
        )
        if text is None:
            return None
        try:
            report = tomllib.loads(text)["pkg"]["rust"]["version"]
            version = report.split()[0] if isinstance(report, str) else ""
        except (tomllib.TOMLDecodeError, KeyError, TypeError, IndexError):
            version = ""
        if not _THREE_PART.fullmatch(version):
            self.logger.warn(
                "The Rust stable channel manifest has no valid pkg.rust.version. Check the response from static.rust-lang.org."
            )
            return None
        return version

    def cargo_c(self) -> str | None:
        # The official sparse registry includes the full Cargo build metadata
        # and yanked status, unlike Git tags or a hardcoded compatible version.
        text = self.resolver.fetch_text("https://index.crates.io/ca/rg/cargo-c")
        if text is None:
            return None
        versions: list[str] = []
        try:
            for line in text.splitlines():
                entry = json.loads(line)
                if not isinstance(entry, dict):
                    self.logger.warn(
                        "Expected a package record in the crates.io cargo-c index. Check the registry response."
                    )
                    return None
                version = entry.get("vers")
                if (
                    entry.get("yanked") is False
                    and isinstance(version, str)
                    and re.fullmatch(r"[0-9]+(?:\.[0-9]+){2}(?:\+[A-Za-z0-9.-]+)?", version)
                ):
                    versions.append(version)
        except json.JSONDecodeError as error:
            self.logger.warn(
                f"Invalid JSON in the crates.io cargo-c index ({error}). Check the registry response."
            )
            return None
        ordered = version_sort(versions, reverse=True, unique=True)
        return ordered[0] if ordered else None

    def opencore_amr(self) -> str | None:
        return self.resolver.scrape_highest(
            "https://sourceforge.net/projects/opencore-amr/files/opencore-amr/",
            r"opencore-amr-([0-9]+\.[0-9]+\.[0-9]+)\.tar\.gz",
        )

    def xvidcore(self) -> str | None:
        return self.resolver.scrape_highest(
            "https://downloads.xvid.com/downloads/",
            r"xvidcore-([0-9]+\.[0-9]+\.[0-9]+)\.tar\.bz2",
        )

    def giflib(self) -> str | None:
        version = self.resolver.scrape_highest(
            "https://sourceforge.net/projects/giflib/rss?path=/",
            r"giflib-([0-9]+\.[0-9]+(?:\.[0-9]+)?)\.tar\.gz",
        )
        if version is None:
            self.logger.warn("Could not identify a giflib release in the SourceForge RSS feed.")
        return version

    def nasm(self) -> str | None:
        """Discover NASM releases from the same index used for downloads.

        `/pub/nasm/stable/` no longer exists. Prereleases and dated snapshots
        are ignored, and the HTTP result is checked before parsing because a
        failed transfer can contain a partial listing that must not be mistaken
        for the newest release.
        """
        index_url = "https://www.nasm.us/pub/nasm/releasebuilds/"
        listing = self.resolver.fetch_text(index_url, connect_timeout=2)
        if listing is None:
            self.logger.warn(f"Failed to fetch the NASM release index '{index_url}'.")
            return None
        matches = re.findall(r'href="([0-9]+(?:\.[0-9]+){1,2})/"', listing)
        ordered = version_sort(list(matches), reverse=True, unique=True)
        if not ordered:
            self.logger.warn(f"No stable NASM release was found in '{index_url}'.")
            return None
        return ordered[0]

    # -- forge-specific shapes -------------------------------------------

    def openssl(self) -> str | None:
        return self.resolver.github_version("openssl/openssl", "openssl-")

    def rav1e(self) -> str | None:
        return self.resolver.github_version("xiph/rav1e", "v")

    def vapoursynth(self) -> str | None:
        return self.resolver.github_version("vapoursynth/vapoursynth", "R", re.compile(r"^[0-9]+$"))

    def pkgconf(self) -> ResolvedVersion | None:
        """The workspace pkg-config: pkgconf, else freedesktop.org pkg-config.

        pkgconf honors `Cflags.private` and needs no host GLib. The freedesktop
        tool publishes no release after 2017, so its newest `HEAD` commit is
        the version, and it is recorded as that full commit.
        """
        version = self.pkgconf_release()
        if version is not None:
            return ResolvedVersion(version, PKGCONF_SOURCE)
        self.logger.warn(
            "pkgconf releases are unavailable; falling back to freedesktop pkg-config."
        )
        commit = self.freedesktop_pkg_config_commit()
        if commit is None:
            return None
        return ResolvedVersion(commit, FREEDESKTOP_SOURCE)

    def pkgconf_release(self) -> str | None:
        return self.resolver.github_version("pkgconf/pkgconf", "pkgconf-")

    def freedesktop_pkg_config_commit(self) -> str | None:
        return self.resolver.remote_head_commit(FREEDESKTOP_PKG_CONFIG_GIT)

    def nv_codec_headers(self) -> str | None:
        return self.resolver.github_version(
            "FFmpeg/nv-codec-headers", "n", re.compile(r"^[0-9]+(\.[0-9]+){3}$")
        )

    def ffmpeg(self) -> str | None:
        return self.resolver.github_version("FFmpeg/FFmpeg", "n")

    def x265(self) -> str | None:
        """The newest x265 release tagged on either host.

        Bitbucket is the official repository, but its GitHub mirror has carried
        releases Bitbucket lacked, so neither host alone is authoritative.
        """
        releases: list[str] = []
        for host, repository in (("Bitbucket", X265_BITBUCKET_GIT), ("GitHub", X265_GITHUB_GIT)):
            tags = self.resolver.remote_tag_names(repository)
            release = (
                None
                if tags is None
                else self.resolver.select_prefixed_version(tags, "", X265_RELEASE_PATTERN)
            )
            if release is None:
                self.logger.warn(
                    f"x265: no release tag could be read from {host}; "
                    "the newest release may be missed."
                )
                continue
            releases.append(release)
        if not releases:
            return None
        return version_sort(releases)[-1]

    def x264(self) -> str:
        """x264 publishes branches, not release tags.

        The 40-character commit on `refs/heads/stable` is both the download
        component and the recorded marker version, so a failure here is fatal
        rather than recoverable.
        """
        commit = self.resolver.remote_head_commit(
            "https://code.videolan.org/videolan/x264.git", "refs/heads/stable"
        )
        if commit is None:
            raise BuildError(
                "Failed to detect x264 stable commit. Check that the VideoLAN x264 repository is reachable and still has a stable branch."
            )
        return commit

    def videolan(self, project: str) -> str | None:
        """Resolve the newest unprefixed release tag of a VideoLAN project."""
        tags = self.resolver.remote_tag_names(f"https://code.videolan.org/{project}.git")
        if not tags:
            return None
        return self.resolver.select_prefixed_version(tags, "")

    def svt_av1(self) -> str | None:
        return self.resolver.gitlab_version("https://gitlab.com", "AOMediaCodec/SVT-AV1", "v")


# --------------------------------------------------------------------------
# Archive URL builders for sources whose name depends on where it came from
# --------------------------------------------------------------------------


def freetype_gitlab_archive_url(dotted_version: str) -> str:
    hyphenated = dotted_version.replace(".", "-")
    return (
        f"https://gitlab.freedesktop.org/freetype/freetype/-/archive/VER-{hyphenated}"
        f"/freetype-VER-{hyphenated}.tar.bz2?ref_type=tags"
    )


def freetype_release_archive_url(version: str) -> str:
    return f"https://download-mirror.savannah.gnu.org/releases/freetype/freetype-{version}.tar.xz"


def freetype_sourceforge_archive_url(version: str) -> str:
    return (
        f"https://downloads.sourceforge.net/project/freetype/freetype2/{version}"
        f"/freetype-{version}.tar.xz"
    )


def fontconfig_gitlab_archive_url(version: str) -> str:
    return (
        f"https://gitlab.freedesktop.org/fontconfig/fontconfig/-/archive/{version}"
        f"/fontconfig-{version}.tar.gz"
    )


def fontconfig_release_archive_url(version: str) -> str:
    return f"https://www.freedesktop.org/software/fontconfig/release/fontconfig-{version}.tar.xz"


def sdl2_download_urls(version: str) -> tuple[str, str]:
    archive = f"SDL2-{version}.tar.gz"
    return (
        f"https://github.com/libsdl-org/SDL/releases/download/release-{version}/{archive}",
        f"https://www.libsdl.org/release/{archive}",
    )


def rav1e_download_url(version: str) -> str:
    if not DEFAULT_VERSION_PATTERN.match(version):
        raise BuildError(f"rav1e_download_url() received an invalid release version: '{version}'.")
    return f"https://github.com/xiph/rav1e/archive/refs/tags/v{version}.tar.gz"


def giflib_download_url(version: str) -> str:
    match = re.match(r"^([0-9]+)\.[0-9]+(\.[0-9]+)?$", version)
    if match is None:
        raise BuildError(f"giflib_download_url() received an invalid version: '{version}'.")
    major = match.group(1)
    return (
        f"https://downloads.sourceforge.net/project/giflib/giflib-{major}.x/giflib-{version}.tar.gz"
    )


# --------------------------------------------------------------------------
# Dispatch
# --------------------------------------------------------------------------

# Repositories whose tags carry no prefix at all.
_UNPREFIXED_GITHUB = frozenset(
    {
        "libass/libass",
        "harfbuzz/harfbuzz",
        "google/highway",
        "jemalloc/jemalloc",
        "libsndfile/libsndfile",
        "chirlu/soxr",
        "KhronosGroup/glslang",
    }
)

# Repositories using the conventional "v" prefix and nothing else.
_V_PREFIXED_GITHUB = frozenset(
    {
        "ninja-build/ninja",
        "facebook/zstd",
        "xiph/ogg",
        "xiph/opus",
        "xiph/vorbis",
        "xiph/theora",
        "freeglut/freeglut",
        "fribidi/fribidi",
        "google/brotli",
        "gflags/gflags",
        "c-ares/c-ares",
        "pnggroup/libpng",
        "strukturag/libheif",
        "uclouvain/openjpeg",
        "ultravideo/kvazaar",
        "AOMediaCodec/libavif",
        "Haivision/srt",
        "georgmartius/vid.stab",
        "mstorsjo/fdk-aac",
        "hoene/libmysofa",
        "Netflix/vmaf",
    }
)

_GITLAB_PROJECTS = {
    "drobilla/zix": ("https://gitlab.com", "drobilla/zix"),
    "libtiff/libtiff": ("https://gitlab.com", "libtiff/libtiff"),
    "GNOME/libxml2": ("https://gitlab.gnome.org", "GNOME/libxml2"),
}


def find_git_repo(versions: PackageVersions, repository: str) -> str | None:
    """Resolve a version for one of the recipes' upstream identifiers."""
    resolver = versions.resolver
    if repository == "xiph/rav1e":
        return versions.rav1e()
    if repository == "videolan/x264":
        return versions.x264()
    if repository == "GPUOpen-LibrariesAndSDKs/AMF":
        return resolver.github_version("GPUOpen-LibrariesAndSDKs/AMF", "v")
    if repository == "AviSynth/AviSynthPlus":
        return resolver.github_version("AviSynth/AviSynthPlus", "v")
    if repository == "vapoursynth/vapoursynth":
        return versions.vapoursynth()
    if repository in ("MediaArea/ZenLib", "MediaArea/MediaInfoLib", "MediaArea/MediaInfo"):
        return resolver.github_version(repository, "v")
    if repository == "AOMediaCodec/SVT-AV1":
        return versions.svt_av1()
    if repository in VIDEOLAN_PROJECTS:
        return versions.videolan(repository)
    if repository == "Kitware/CMake":
        return resolver.github_version("Kitware/CMake", "v")
    if repository == "mesonbuild/meson":
        return resolver.github_version("mesonbuild/meson", "")
    if repository == "madler/zlib":
        return resolver.github_version("madler/zlib", "v")
    if repository == "mm2/Little-CMS":
        return resolver.github_version("mm2/Little-CMS", "lcms")
    if repository == "libjpeg-turbo/libjpeg-turbo":
        return resolver.github_version(repository, "", STABLE_RELEASE_PATTERN)
    if repository in _GITLAB_PROJECTS:
        base_url, project = _GITLAB_PROJECTS[repository]
        return resolver.gitlab_version(base_url, project, "v")
    if repository in _UNPREFIXED_GITHUB:
        return resolver.github_version(repository, "")
    if repository in _V_PREFIXED_GITHUB:
        return resolver.github_version(repository, "v")
    raise BuildError(f"No release rule is registered for '{repository}'.")
