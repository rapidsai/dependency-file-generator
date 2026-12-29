"""Logic for generating Pixi ``pixi.toml`` manifests."""

from __future__ import annotations

import os
import re
import textwrap
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

import tomlkit
import tomlkit.items

from . import _config
from ._constants import HEADER, cli_name, default_requires_pixi

ARCH_TO_SUBDIR: Mapping[str, str] = MappingProxyType(
    {
        "x86_64": "linux-64",
        "aarch64": "linux-aarch64",
    }
)
DEFAULT_SUBDIRS: tuple[str, ...] = ("linux-64", "linux-aarch64")
SYSROOT_PACKAGES: frozenset[str] = frozenset({"sysroot_linux-64", "sysroot_linux-aarch64"})

_CONDA_NAME_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._+-]*)")
_CONDA_CLAUSE_RE = re.compile(r"^(?:(\*)|(==|!=|>=|<=|~=|=(?!=)|<|>)?((?:[0-9]+!)?[A-Za-z0-9*][A-Za-z0-9._*+-]*))$")
_CONDA_BUILD_RE = re.compile(r"^[A-Za-z0-9._*-]+$")
_CONDA_BUILD_SPLIT_RE = re.compile(r"(?<![!<>=~])=(?!=)")

_PYPI_SPEC_RE = re.compile(r"^([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\s*(?:\[([^\]]*)\])?\s*(.*)$")
_PYPI_EXTRA_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_PYPI_CLAUSE_RE = re.compile(r"^(===|==|!=|~=|>=|<=|>|<)\s*((?:[0-9]+!)?[A-Za-z0-9][A-Za-z0-9._*+-]*)$")

_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_SYSROOT_VERSION_RE = re.compile(r"^(?:==|=)?([0-9]+(?:\.[0-9]+)*)$")
_ENV_SANITIZE_RE = re.compile(r"[^a-z0-9-]")


@dataclass(frozen=True, slots=True)
class CondaSpec:
    """A parsed conda package specification for Pixi."""

    name: str
    version: str
    build: str | None = None
    channel: str | None = None

    def sort_key(self) -> tuple[str, str, str, str]:
        """Return a deterministic sort key for this specification."""
        return (self.name, self.version, self.build or "", self.channel or "")

    def to_toml_value(self) -> str | tomlkit.items.InlineTable:
        """Convert this specification to a TOML string or inline table."""
        if self.build is None and self.channel is None:
            return self.version
        table = tomlkit.inline_table()
        table["version"] = self.version
        if self.build is not None:
            table["build"] = self.build
        if self.channel is not None:
            table["channel"] = self.channel
        return table


@dataclass(frozen=True, slots=True)
class PypiSpec:
    """A parsed PyPI package specification for Pixi."""

    name: str
    version: str | None = None
    extras: tuple[str, ...] = ()
    url: str | None = None
    git: str | None = None
    rev: str | None = None
    subdirectory: str | None = None

    def sort_key(self) -> tuple[str, str, tuple[str, ...], str, str, str, str]:
        """Return a deterministic sort key for this specification."""
        return (
            self.name,
            self.version or "",
            self.extras,
            self.url or "",
            self.git or "",
            self.rev or "",
            self.subdirectory or "",
        )

    def to_toml_value(self) -> str | tomlkit.items.InlineTable:
        """Convert this specification to a TOML string or inline table."""
        if (
            self.version is not None
            and not self.extras
            and self.url is None
            and self.git is None
            and self.rev is None
            and self.subdirectory is None
        ):
            return self.version
        table = tomlkit.inline_table()
        if self.version is not None:
            table["version"] = self.version
        if self.url is not None:
            table["url"] = self.url
        if self.git is not None:
            table["git"] = self.git
        if self.rev is not None:
            table["rev"] = self.rev
        if self.subdirectory is not None:
            table["subdirectory"] = self.subdirectory
        if self.extras:
            table["extras"] = list(self.extras)
        return table


@dataclass(frozen=True, slots=True)
class PlatformSpec:
    """A Pixi target platform with optional virtual package constraints."""

    subdir: str
    cuda: str | None = None
    glibc: str | None = None


@dataclass(frozen=True, slots=True)
class ResolvedInclude:
    """Parsed conda and PyPI specs resolved for one ``include`` and one matrix combo."""

    include: str
    conda: frozenset[CondaSpec]
    pypi: frozenset[PypiSpec]


@dataclass(frozen=True, slots=True)
class FeaturePayload:
    """A deduplicated feature payload split into shared and per-subdir target specs."""

    shared_conda: frozenset[CondaSpec]
    shared_pypi: frozenset[PypiSpec]
    target_conda: tuple[tuple[str, frozenset[CondaSpec]], ...]
    target_pypi: tuple[tuple[str, frozenset[PypiSpec]], ...]

    @property
    def is_empty(self) -> bool:
        """Return ``True`` when the payload contains no conda or PyPI specs."""
        return (
            not self.shared_conda
            and not self.shared_pypi
            and all(not specs for _, specs in self.target_conda)
            and all(not specs for _, specs in self.target_pypi)
        )

    @property
    def has_pypi(self) -> bool:
        """Return ``True`` when the payload contains any PyPI specs."""
        return bool(self.shared_pypi) or any(bool(specs) for _, specs in self.target_pypi)


@dataclass(frozen=True, slots=True)
class FeatureLayer:
    """One TOML-representable feature table with unique package names per section."""

    shared_conda: tuple[CondaSpec, ...]
    shared_pypi: tuple[PypiSpec, ...]
    target_conda: tuple[tuple[str, tuple[CondaSpec, ...]], ...]
    target_pypi: tuple[tuple[str, tuple[PypiSpec, ...]], ...]


@dataclass(frozen=True, slots=True)
class WorkspaceFileEntry:
    """One resolved matrix combination for a file key targeting a Pixi workspace."""

    file_key: str
    matrix_combo: tuple[tuple[str, str | None], ...]
    includes: tuple[ResolvedInclude, ...]


def normalize_channel(channel: str) -> str:
    """Normalize a conda channel name, URL, or local path for Pixi.

    Local filesystem paths are converted to ``file://`` URIs because Pixi
    requires URLs for local channels. Named channels and existing URLs are
    returned unchanged.

    Parameters
    ----------
    channel : str
        Channel name, URL, or filesystem path.

    Returns
    -------
    str
        Normalized channel string suitable for ``pixi.toml``.
    """
    stripped = channel.strip()
    if not stripped:
        raise ValueError(
            "Empty channel name is not allowed for Pixi output. "
            "Provide a named channel (such as 'conda-forge'), a URL, or a local directory path."
        )
    if _URL_SCHEME_RE.match(stripped):
        return stripped
    if (
        os.path.isabs(stripped)
        or stripped.startswith(".")
        or "\\" in stripped
        or ("/" in stripped and Path(stripped).exists())
    ):
        return Path(stripped).resolve().as_uri()
    return stripped


def map_arch_to_subdir(arch: str) -> str:
    """Map a ``dependencies.yaml`` ``arch`` value to a Pixi ``subdir`` name.

    Parameters
    ----------
    arch : str
        Architecture string from a matrix combination.

    Returns
    -------
    str
        Corresponding Pixi platform subdir (e.g. ``"linux-64"``).
    """
    try:
        return ARCH_TO_SUBDIR[arch]
    except KeyError as err:
        supported = ", ".join(sorted(ARCH_TO_SUBDIR))
        raise ValueError(
            f"Unsupported arch value {arch!r} for Pixi output. "
            f"Supported arch values are: {supported}. "
            "Update the matrix arch value or remove it to default to linux-64 and linux-aarch64."
        ) from err


def sanitize_environment_name(
    file_key: str,
    non_arch_combo: Sequence[tuple[str, str | None]],
) -> str:
    """Build and sanitize a Pixi environment name from a file key and matrix.

    Parameters
    ----------
    file_key : str
        File key name from ``dependencies.yaml``.
    non_arch_combo : Sequence[tuple[str, str | None]]
        Non-``arch`` matrix key-value pairs in declaration order.

    Returns
    -------
    str
        Sanitized Pixi environment name matching ``[a-z0-9-]+``.
    """
    parts = [file_key]
    for key, value in non_arch_combo:
        if value:
            parts.append(f"{key}{value.replace('.', '')}")
    raw_name = "-".join(parts)
    sanitized = _ENV_SANITIZE_RE.sub("-", raw_name.lower())
    if not sanitized or not any(ch.isalnum() for ch in sanitized):
        raise ValueError(
            f"Cannot derive a valid Pixi environment name from file key {file_key!r} and matrix "
            f"{dict(non_arch_combo)!r}: sanitized value {sanitized!r} contains no alphanumeric characters. "
            "Use a file key containing lowercase letters or digits."
        )
    return sanitized


def _normalize_conda_version_clause(clause: str, raw_spec: str) -> str:
    match = _CONDA_CLAUSE_RE.match(clause)
    if match is None:
        raise ValueError(
            f"Malformed conda version constraint {clause!r} in requirement {raw_spec!r}. "
            "Use a valid conda VersionSpec such as '>=1.0,<2.0', '==2.28', '14.*', or '*'."
        )
    if match.group(1) is not None:
        return "*"
    op = match.group(2) or ""
    version = match.group(3)
    if op in {"=", "=="} and "*" in version:
        return version
    return f"{op}{version}"


def _normalize_conda_version_spec(version_raw: str, raw_spec: str) -> str:
    if not version_raw:
        raise ValueError(
            f"Missing version constraint in conda requirement {raw_spec!r}. "
            "Provide a version specifier after the operator or remove the trailing operator."
        )
    or_parts = version_raw.split("|")
    normalized_or: list[str] = []
    for or_part in or_parts:
        and_parts = or_part.split(",")
        normalized_and: list[str] = []
        for clause in and_parts:
            stripped_clause = clause.strip()
            if not stripped_clause:
                raise ValueError(
                    f"Empty version clause in conda requirement {raw_spec!r}. "
                    "Remove extra commas or '|' separators from the version specifier."
                )
            normalized_and.append(_normalize_conda_version_clause(stripped_clause, raw_spec))
        normalized_or.append(",".join(normalized_and))
    return "|".join(normalized_or)


def _validate_conda_build(build: str, raw_spec: str) -> str:
    if not build or _CONDA_BUILD_RE.match(build) is None:
        raise ValueError(
            f"Malformed conda build string {build!r} in requirement {raw_spec!r}. "
            "Build strings must be non-empty and contain only letters, digits, '.', '_', '-', or '*'."
        )
    return build


def _compact_conda_version_whitespace(text: str) -> str:
    compacted = re.sub(r"\s*([,|])\s*", r"\1", text.strip())
    return re.sub(r"(==|!=|>=|<=|~=|=(?!=)|<|>)\s+", r"\1", compacted)


def parse_conda_spec(spec: str) -> CondaSpec:
    """Parse a conda MatchSpec string into a :class:`CondaSpec`.

    Parameters
    ----------
    spec : str
        Conda requirement string from ``dependencies.yaml``.

    Returns
    -------
    CondaSpec
        Parsed package name, normalized Pixi version specifier, and optional
        build string and channel.
    """
    raw = spec.strip()
    if not raw:
        raise ValueError(
            f"Empty conda requirement {spec!r} is not valid for Pixi output. "
            "Remove the empty entry or specify a conda package name."
        )

    channel: str | None = None
    rest = raw
    if "::" in raw:
        channel_part, rest = raw.split("::", 1)
        channel_part = channel_part.strip()
        rest = rest.strip()
        if not channel_part or not rest:
            raise ValueError(
                f"Malformed channel-prefixed conda requirement {spec!r}. "
                "Provide both a channel and a package name in the form '<channel>::<package>'."
            )
        channel = normalize_channel(channel_part)

    name_match = _CONDA_NAME_RE.match(rest)
    if name_match is None:
        raise ValueError(
            f"Malformed conda requirement {spec!r}: expected a package name at the start of {rest!r}. "
            "Conda package names must start with a letter or digit."
        )
    name = name_match.group(1)
    remainder = rest[len(name) :]

    if not remainder:
        return CondaSpec(name=name, version="*", channel=channel)

    build: str | None = None
    if remainder[0].isspace():
        tokens = _compact_conda_version_whitespace(remainder).split()
        if len(tokens) == 1:
            version_raw = tokens[0]
        elif len(tokens) == 2:
            version_raw, build = tokens
        else:
            raise ValueError(
                f"Malformed conda requirement {spec!r}: found {len(tokens)} whitespace-separated "
                "constraint tokens after the package name, expected at most 2 (version and optional build)."
            )
    elif remainder.startswith(("==", "!=", ">=", "<=", "~=", "<", ">")):
        if remainder.startswith("=="):
            after_eq = remainder[2:]
            build_matches = list(_CONDA_BUILD_SPLIT_RE.finditer(after_eq))
            if len(build_matches) > 1:
                raise ValueError(
                    f"Malformed conda requirement {spec!r}: found multiple build '=' delimiters. "
                    "Use at most one '=<build>' suffix."
                )
            if len(build_matches) == 1:
                split_idx = build_matches[0].start()
                version_raw = f"=={after_eq[:split_idx]}"
                build = after_eq[split_idx + 1 :]
            else:
                tokens = _compact_conda_version_whitespace(remainder).split()
                if len(tokens) == 1:
                    version_raw = tokens[0]
                elif len(tokens) == 2:
                    version_raw, build = tokens
                else:
                    raise ValueError(
                        f"Malformed conda requirement {spec!r}: found unexpected trailing tokens after version."
                    )
        else:
            tokens = _compact_conda_version_whitespace(remainder).split()
            if len(tokens) == 1:
                version_raw = tokens[0]
            elif len(tokens) == 2:
                version_raw, build = tokens
            else:
                raise ValueError(
                    f"Malformed conda requirement {spec!r}: found unexpected trailing tokens after version."
                )
    elif remainder.startswith("="):
        after_eq = remainder[1:]
        if not after_eq:
            raise ValueError(
                f"Malformed conda requirement {spec!r}: trailing '=' has no version specifier. "
                "Provide a version after '=' or remove the '='."
            )
        build_matches = list(_CONDA_BUILD_SPLIT_RE.finditer(after_eq))
        if len(build_matches) > 1:
            raise ValueError(
                f"Malformed conda requirement {spec!r}: found multiple build '=' delimiters. "
                "Use the form '<package>=<version>=<build>'."
            )
        if len(build_matches) == 1:
            split_idx = build_matches[0].start()
            version_raw = after_eq[:split_idx]
            build = after_eq[split_idx + 1 :]
        else:
            tokens = _compact_conda_version_whitespace(remainder).split()
            if len(tokens) == 1:
                version_raw = tokens[0]
            elif len(tokens) == 2:
                version_raw, build = tokens
            else:
                raise ValueError(
                    f"Malformed conda requirement {spec!r}: found {len(tokens)} whitespace-separated "
                    "constraint tokens after the package name, expected at most 2 (version and optional build)."
                )
    else:
        raise ValueError(
            f"Malformed conda requirement {spec!r}: unexpected constraint syntax {remainder!r}. "
            "Use a valid conda MatchSpec such as 'pkg>=1.0', 'pkg=1.2', or 'pkg=*=cuda*'."
        )

    version = _normalize_conda_version_spec(version_raw, spec)
    if build is not None:
        build = _validate_conda_build(build, spec)
    return CondaSpec(name=name, version=version, build=build, channel=channel)


def _parse_git_direct_url(url: str, raw_spec: str) -> tuple[str, str | None, str | None]:
    without_prefix = url[len("git+") :]
    if not _URL_SCHEME_RE.match(without_prefix):
        raise ValueError(
            f"Malformed git URL {url!r} in PyPI requirement {raw_spec!r}. "
            "Provide a full URL scheme after 'git+', such as 'pkg @ git+https://github.com/org/repo.git'."
        )

    subdirectory: str | None = None
    if "#" in without_prefix:
        without_prefix, fragment = without_prefix.split("#", 1)
        for item in fragment.split("&"):
            if item.startswith("subdirectory="):
                subdirectory = item[len("subdirectory=") :]
                if not subdirectory:
                    raise ValueError(
                        f"Empty subdirectory in git URL {url!r} for PyPI requirement {raw_spec!r}. "
                        "Provide a non-empty path after 'subdirectory='."
                    )

    scheme_end = without_prefix.index("://") + 3
    path_start = without_prefix.find("/", scheme_end)
    rev: str | None = None
    if path_start != -1 and "@" in without_prefix[path_start:]:
        at_idx = without_prefix.rfind("@")
        rev = without_prefix[at_idx + 1 :]
        without_prefix = without_prefix[:at_idx]
        if not rev:
            raise ValueError(
                f"Empty git revision after '@' in PyPI requirement {raw_spec!r}. "
                "Provide a branch, tag, or commit hash after '@' or remove the trailing '@'."
            )

    return without_prefix, rev, subdirectory


def parse_pypi_spec(spec: str) -> PypiSpec:
    """Parse a PEP 508 PyPI requirement string into a :class:`PypiSpec`.

    Parameters
    ----------
    spec : str
        PyPI requirement string from a ``pip:`` dependency list.

    Returns
    -------
    PypiSpec
        Parsed package name, version specifier or direct URL/git source, and
        optional extras.
    """
    raw = spec.strip()
    if not raw:
        raise ValueError(
            f"Empty PyPI requirement {spec!r} is not valid for Pixi output. "
            "Remove the empty entry or specify a PyPI package name."
        )

    if raw.startswith("git+") or _URL_SCHEME_RE.match(raw):
        raise ValueError(
            f"Unnamed direct URL or VCS PyPI requirement {spec!r} cannot be represented in Pixi "
            "'pypi-dependencies' because Pixi requires a package name key. "
            f"Rewrite it using PEP 508 syntax: '<package-name> @ {raw}'."
        )

    if ";" in raw:
        raise ValueError(
            f"PEP 508 environment markers in PyPI requirement {spec!r} are not supported in Pixi "
            "'pypi-dependencies'. Move conditional requirements to 'specific' matrix entries in dependencies.yaml."
        )

    match = _PYPI_SPEC_RE.match(raw)
    if match is None:
        raise ValueError(
            f"Malformed PyPI requirement {spec!r}. "
            "Use a valid PEP 508 requirement such as 'pkg', 'pkg>=1.0', 'pkg[extra]', or 'pkg @ https://...'."
        )

    name = match.group(1)
    extras_raw = match.group(2)
    remainder = match.group(3).strip()

    extras: tuple[str, ...] = ()
    if extras_raw is not None:
        parsed_extras = [item.strip() for item in extras_raw.split(",")]
        if not parsed_extras or any(not item or _PYPI_EXTRA_RE.match(item) is None for item in parsed_extras):
            raise ValueError(
                f"Malformed extras '[{extras_raw}]' in PyPI requirement {spec!r}. "
                "Provide one or more valid extra names separated by commas, such as 'pkg[extra1,extra2]'."
            )
        extras = tuple(parsed_extras)

    if not remainder:
        return PypiSpec(name=name, version="*", extras=extras)

    if remainder.startswith("@"):
        direct_url = remainder[1:].strip()
        if not direct_url:
            raise ValueError(
                f"Missing URL after '@' in PyPI requirement {spec!r}. "
                "Provide a full URL such as 'pkg @ https://example.com/pkg.whl'."
            )
        if direct_url.startswith("git+"):
            git_url, rev, subdirectory = _parse_git_direct_url(direct_url, spec)
            return PypiSpec(name=name, extras=extras, git=git_url, rev=rev, subdirectory=subdirectory)
        if not _URL_SCHEME_RE.match(direct_url):
            raise ValueError(
                f"Direct reference {direct_url!r} in PyPI requirement {spec!r} must include a URL scheme "
                "(for example 'https://', 'http://', 'file://', or 'git+https://')."
            )
        return PypiSpec(name=name, extras=extras, url=direct_url)

    version_text = remainder
    if version_text.startswith("(") and version_text.endswith(")"):
        version_text = version_text[1:-1].strip()

    clauses = [clause.strip() for clause in version_text.split(",")]
    normalized_clauses: list[str] = []
    for clause in clauses:
        clause_match = _PYPI_CLAUSE_RE.match(clause)
        if clause_match is None:
            raise ValueError(
                f"Malformed PyPI version specifier {remainder!r} in requirement {spec!r}. "
                "Use valid PEP 440 version clauses such as '>=1.0,<2.0' or '==2.2.*'."
            )
        normalized_clauses.append(f"{clause_match.group(1)}{clause_match.group(2)}")

    return PypiSpec(name=name, version=",".join(normalized_clauses), extras=extras)


def parse_dependencies_for_include(
    include: str,
    raw_dependencies: Sequence[str | _config.PipRequirements | dict[str, Any]],
) -> ResolvedInclude:
    """Parse raw dependencies for a single ``include`` into conda and PyPI specs.

    Parameters
    ----------
    include : str
        Name of the dependency set from ``dependencies.yaml``.
    raw_dependencies : Sequence[str | PipRequirements | dict[str, Any]]
        Raw dependency entries collected for this ``include``.

    Returns
    -------
    ResolvedInclude
        Deduplicated parsed conda and PyPI specifications.
    """
    conda_specs: set[CondaSpec] = set()
    pypi_specs: set[PypiSpec] = set()

    for dep in raw_dependencies:
        if isinstance(dep, str):
            conda_specs.add(parse_conda_spec(dep))
        elif isinstance(dep, _config.PipRequirements):
            for pip_req in dep.pip:
                pypi_specs.add(parse_pypi_spec(pip_req))
        elif isinstance(dep, dict) and "pip" in dep:
            for pip_req in dep["pip"]:
                pypi_specs.add(parse_pypi_spec(pip_req))
        else:
            raise ValueError(
                f"Unsupported map dependency {dep!r} in dependency set {include!r} for Pixi output. "
                "Only conda requirement strings and 'pip:' mappings are supported for Pixi."
            )

    return ResolvedInclude(
        include=include,
        conda=frozenset(conda_specs),
        pypi=frozenset(pypi_specs),
    )


def infer_glibc_version(
    conda_specs: Sequence[CondaSpec] | frozenset[CondaSpec],
    *,
    subdir: str | None = None,
) -> str | None:
    """Infer a Pixi ``glibc`` platform constraint from ``sysroot_linux-*`` specs.

    Parameters
    ----------
    conda_specs : Sequence[CondaSpec] | frozenset[CondaSpec]
        Parsed conda specifications for a single target subdir.
    subdir : str | None, default None
        Target Pixi subdir (e.g. ``"linux-64"``). When provided, only
        ``sysroot_<subdir>`` specifications are inspected.

    Returns
    -------
    str | None
        Inferred glibc version (e.g. ``"2.28"``) or ``None`` if no pinned
        ``sysroot_linux-*`` specification is present.
    """
    allowed_packages = (f"sysroot_{subdir}",) if subdir is not None else SYSROOT_PACKAGES
    versions: set[str] = set()
    for spec in conda_specs:
        if spec.name in allowed_packages:
            match = _SYSROOT_VERSION_RE.match(spec.version)
            if match is not None:
                versions.add(match.group(1))
    if not versions:
        return None
    if len(versions) > 1:
        sorted_versions = ", ".join(sorted(versions))
        raise ValueError(
            f"Conflicting sysroot_linux-* glibc versions found for Pixi platform inference: {sorted_versions}. "
            "Pin a single sysroot_linux-* version per environment and architecture."
        )
    return next(iter(versions))


def _assign_platform_names(platforms: Sequence[PlatformSpec]) -> dict[PlatformSpec, str]:
    glibc_by_subdir_cuda: dict[tuple[str, str | None], set[str | None]] = {}
    for plat in platforms:
        glibc_by_subdir_cuda.setdefault((plat.subdir, plat.cuda), set()).add(plat.glibc)

    names: dict[PlatformSpec, str] = {}
    for plat in platforms:
        if plat.cuda is None and plat.glibc is None:
            names[plat] = plat.subdir
        elif plat.cuda is not None:
            base = f"{plat.subdir}-cuda{plat.cuda.replace('.', '')}"
            if plat.glibc is not None and len(glibc_by_subdir_cuda[(plat.subdir, plat.cuda)]) > 1:
                names[plat] = f"{base}-glibc{plat.glibc.replace('.', '')}"
            else:
                names[plat] = base
        else:
            assert plat.glibc is not None
            names[plat] = f"{plat.subdir}-glibc{plat.glibc.replace('.', '')}"
    return names


def _build_feature_payload(
    subdirs: Sequence[str],
    conda_by_subdir: Mapping[str, frozenset[CondaSpec]],
    pypi_by_subdir: Mapping[str, frozenset[PypiSpec]],
) -> FeaturePayload:
    if len(subdirs) == 1:
        only_subdir = subdirs[0]
        return FeaturePayload(
            shared_conda=conda_by_subdir[only_subdir],
            shared_pypi=pypi_by_subdir[only_subdir],
            target_conda=(),
            target_pypi=(),
        )

    shared_conda = frozenset.intersection(*(conda_by_subdir[s] for s in subdirs))
    shared_pypi = frozenset.intersection(*(pypi_by_subdir[s] for s in subdirs))

    target_conda = tuple(
        (subdir, remaining_c) for subdir in subdirs if (remaining_c := conda_by_subdir[subdir] - shared_conda)
    )
    target_pypi = tuple(
        (subdir, remaining_p) for subdir in subdirs if (remaining_p := pypi_by_subdir[subdir] - shared_pypi)
    )

    return FeaturePayload(
        shared_conda=shared_conda,
        shared_pypi=shared_pypi,
        target_conda=target_conda,
        target_pypi=target_pypi,
    )


def _split_payload_into_layers(payload: FeaturePayload) -> tuple[FeatureLayer, ...]:
    shared_conda_by_name: dict[str, list[CondaSpec]] = {}
    for cspec in sorted(payload.shared_conda, key=lambda s: s.sort_key()):
        shared_conda_by_name.setdefault(cspec.name, []).append(cspec)

    shared_pypi_by_name: dict[str, list[PypiSpec]] = {}
    for pspec in sorted(payload.shared_pypi, key=lambda s: s.sort_key()):
        shared_pypi_by_name.setdefault(pspec.name, []).append(pspec)

    target_conda_by_subdir: dict[str, dict[str, list[CondaSpec]]] = {}
    for subdir, c_target_specs in payload.target_conda:
        per_name: dict[str, list[CondaSpec]] = {}
        for cspec in sorted(c_target_specs, key=lambda s: s.sort_key()):
            per_name.setdefault(cspec.name, []).append(cspec)
        target_conda_by_subdir[subdir] = per_name

    target_pypi_by_subdir: dict[str, dict[str, list[PypiSpec]]] = {}
    for subdir, p_target_specs in payload.target_pypi:
        per_name_p: dict[str, list[PypiSpec]] = {}
        for pspec in sorted(p_target_specs, key=lambda s: s.sort_key()):
            per_name_p.setdefault(pspec.name, []).append(pspec)
        target_pypi_by_subdir[subdir] = per_name_p

    num_layers = 1
    for cspecs in shared_conda_by_name.values():
        num_layers = max(num_layers, len(cspecs))
    for pspecs in shared_pypi_by_name.values():
        num_layers = max(num_layers, len(pspecs))
    for per_name in target_conda_by_subdir.values():
        for name, cspecs in per_name.items():
            offset = len(shared_conda_by_name.get(name, ()))
            num_layers = max(num_layers, len(cspecs) + offset)
    for per_name_p in target_pypi_by_subdir.values():
        for name, pspecs in per_name_p.items():
            offset = len(shared_pypi_by_name.get(name, ()))
            num_layers = max(num_layers, len(pspecs) + offset)

    layers: list[FeatureLayer] = []
    for layer_idx in range(num_layers):
        layer_shared_conda = tuple(
            cspecs[layer_idx] for cspecs in shared_conda_by_name.values() if layer_idx < len(cspecs)
        )
        layer_shared_pypi = tuple(
            pspecs[layer_idx] for pspecs in shared_pypi_by_name.values() if layer_idx < len(pspecs)
        )

        layer_target_conda_list: list[tuple[str, tuple[CondaSpec, ...]]] = []
        for subdir, per_name in target_conda_by_subdir.items():
            entries: list[CondaSpec] = []
            for name, cspecs in per_name.items():
                offset = len(shared_conda_by_name.get(name, ()))
                idx = layer_idx - offset
                if 0 <= idx < len(cspecs):
                    entries.append(cspecs[idx])
            if entries:
                layer_target_conda_list.append((subdir, tuple(entries)))

        layer_target_pypi_list: list[tuple[str, tuple[PypiSpec, ...]]] = []
        for subdir, per_name_p in target_pypi_by_subdir.items():
            p_entries: list[PypiSpec] = []
            for name, pspecs in per_name_p.items():
                offset = len(shared_pypi_by_name.get(name, ()))
                idx = layer_idx - offset
                if 0 <= idx < len(pspecs):
                    p_entries.append(pspecs[idx])
            if p_entries:
                layer_target_pypi_list.append((subdir, tuple(p_entries)))

        layers.append(
            FeatureLayer(
                shared_conda=layer_shared_conda,
                shared_pypi=layer_shared_pypi,
                target_conda=tuple(layer_target_conda_list),
                target_pypi=tuple(layer_target_pypi_list),
            )
        )

    return tuple(layers)


def _format_header(config_file: os.PathLike[str] | str, output_dir: os.PathLike[str] | str) -> str:
    relative_path = os.path.relpath(config_file, output_dir)
    return textwrap.dedent(
        f"""\
        {HEADER}
        # To make changes, edit {relative_path} and run `{cli_name}`.

        """
    )


def _build_workspace_table(
    normalized_channels: Sequence[str],
    platforms: Sequence[PlatformSpec],
    platform_names: Mapping[PlatformSpec, str],
    has_pypi: bool,
) -> tomlkit.items.Table:
    workspace = tomlkit.table()
    channels_array = tomlkit.array()
    for ch in normalized_channels:
        channels_array.append(ch)
    workspace["channels"] = channels_array
    workspace["channel-priority"] = "strict"

    has_inline_platform = any(p.cuda is not None or p.glibc is not None for p in platforms)
    platforms_array = tomlkit.array()
    if has_inline_platform:
        platforms_array.multiline(True)
    for plat in platforms:
        if plat.cuda is None and plat.glibc is None:
            platforms_array.append(plat.subdir)
        else:
            plat_table = tomlkit.inline_table()
            plat_table["name"] = platform_names[plat]
            plat_table["subdir"] = plat.subdir
            if plat.cuda is not None:
                plat_table["cuda"] = plat.cuda
            if plat.glibc is not None:
                plat_table["glibc"] = plat.glibc
            platforms_array.append(plat_table)
    workspace["platforms"] = platforms_array
    workspace["requires-pixi"] = default_requires_pixi

    if has_pypi:
        mapped_channels: list[str] = []
        seen: set[str] = set()
        for ch in normalized_channels:
            if ch != "conda-forge" and ch not in seen:
                seen.add(ch)
                mapped_channels.append(ch)
        if mapped_channels:
            conda_pypi_map = tomlkit.table()
            for ch in mapped_channels:
                entry = tomlkit.inline_table()
                entry["same-name-heuristic"] = True
                conda_pypi_map[ch] = entry
            workspace["conda-pypi-map"] = conda_pypi_map

    return workspace


def _populate_spec_table(
    specs: Sequence[CondaSpec] | Sequence[PypiSpec],
) -> tomlkit.items.Table:
    table = tomlkit.table()
    for spec in specs:
        table[spec.name] = spec.to_toml_value()
    return table


def _attach_feature_layer(
    features_root: tomlkit.items.Table,
    feature_name: str,
    layer: FeatureLayer,
) -> None:
    feat_table = tomlkit.table(is_super_table=True)
    if layer.shared_conda:
        feat_table["dependencies"] = _populate_spec_table(layer.shared_conda)
    if layer.shared_pypi:
        feat_table["pypi-dependencies"] = _populate_spec_table(layer.shared_pypi)

    if layer.target_conda or layer.target_pypi:
        target_root = tomlkit.table(is_super_table=True)
        conda_map = dict(layer.target_conda)
        pypi_map = dict(layer.target_pypi)
        ordered_subdirs: list[str] = []
        for subdir, _ in layer.target_conda:
            if subdir not in ordered_subdirs:
                ordered_subdirs.append(subdir)
        for subdir, _ in layer.target_pypi:
            if subdir not in ordered_subdirs:
                ordered_subdirs.append(subdir)
        for subdir in ordered_subdirs:
            subdir_table = tomlkit.table(is_super_table=True)
            if subdir in conda_map:
                subdir_table["dependencies"] = _populate_spec_table(conda_map[subdir])
            if subdir in pypi_map:
                subdir_table["pypi-dependencies"] = _populate_spec_table(pypi_map[subdir])
            target_root[subdir] = subdir_table
        feat_table["target"] = target_root

    features_root[feature_name] = feat_table


def _claim_unique_name(base_name: str, used_names: set[str], fallback_suffix: str | None = None) -> str:
    candidate = base_name
    if candidate not in used_names:
        used_names.add(candidate)
        return candidate
    if fallback_suffix:
        candidate = f"{base_name}-{fallback_suffix}"
        if candidate not in used_names:
            used_names.add(candidate)
            return candidate
    index = 2
    while f"{base_name}-{index}" in used_names:
        index += 1
    candidate = f"{base_name}-{index}"
    used_names.add(candidate)
    return candidate


def _choose_variant_feature_names(
    include: str,
    payload_groups: Sequence[tuple[FeaturePayload, list[tuple[str, tuple[tuple[str, str | None], ...]]]]],
    used_names: set[str],
) -> dict[FeaturePayload, str]:
    if len(payload_groups) == 1:
        payload = payload_groups[0][0]
        return {payload: _claim_unique_name(include, used_names)}

    precomputed_groups: list[tuple[FeaturePayload, list[tuple[str, dict[str, str | None]]]]] = [
        (payload, [(env_name, dict(non_arch_combo)) for env_name, non_arch_combo in env_refs])
        for payload, env_refs in payload_groups
    ]
    all_keys = list(
        dict.fromkeys(key for _, env_maps in precomputed_groups for _, combo_map in env_maps for key in combo_map)
    )

    varying_keys: list[str] = []
    for key in all_keys:
        per_group_values = [{combo_map.get(key) for _, combo_map in env_maps} for _, env_maps in precomputed_groups]
        distinct_across_groups = set().union(*per_group_values)
        constant_in_each_group = all(len(vals) == 1 for vals in per_group_values)
        if len(distinct_across_groups) > 1 and constant_in_each_group:
            varying_keys.append(key)

    result: dict[FeaturePayload, str] = {}
    for payload, env_maps in precomputed_groups:
        first_env_name, first_combo_map = env_maps[0]
        suffix_keys = varying_keys if varying_keys else list(first_combo_map)
        suffix_parts = [f"{k}{val.replace('.', '')}" for k in suffix_keys if (val := first_combo_map.get(k))]
        candidate = f"{include}-{'-'.join(suffix_parts)}" if suffix_parts else include
        result[payload] = _claim_unique_name(candidate, used_names, fallback_suffix=first_env_name)
    return result


def render_workspace_pixi_toml(
    *,
    entries: Sequence[WorkspaceFileEntry],
    conda_channels: Sequence[str],
    config_file: os.PathLike[str] | str,
    output_dir: os.PathLike[str] | str,
) -> str:
    """Render an aggregated multi-environment workspace ``pixi.toml``.

    Parameters
    ----------
    entries : Sequence[WorkspaceFileEntry]
        Resolved matrix combinations for all ``Output.PIXI`` file keys sharing
        ``output_dir``.
    conda_channels : Sequence[str]
        Ordered conda channels (including any prepended channels).
    config_file : PathLike | str
        Path to ``dependencies.yaml`` for the generated header comment.
    output_dir : PathLike | str
        Directory where ``pixi.toml`` will be written.

    Returns
    -------
    str
        Complete ``pixi.toml`` contents including the standard header.
    """
    normalized_channels = [normalize_channel(ch) for ch in conda_channels]

    env_groups: dict[tuple[str, tuple[tuple[str, str | None], ...]], list[WorkspaceFileEntry]] = {}
    for entry in entries:
        non_arch = tuple((k, v) for k, v in entry.matrix_combo if k != "arch")
        env_groups.setdefault((entry.file_key, non_arch), []).append(entry)

    seen_env_names: dict[str, tuple[str, tuple[tuple[str, str | None], ...]]] = {}
    env_order: list[tuple[str, str, tuple[tuple[str, str | None], ...], list[WorkspaceFileEntry]]] = []
    for (file_key, non_arch), group_entries in env_groups.items():
        env_name = sanitize_environment_name(file_key, non_arch)
        if env_name in seen_env_names:
            prev_key, prev_combo = seen_env_names[env_name]
            raise ValueError(
                f"Pixi environment name collision: {env_name!r} is produced by both "
                f"(file_key={prev_key!r}, matrix={dict(prev_combo)!r}) and "
                f"(file_key={file_key!r}, matrix={dict(non_arch)!r}). "
                "Rename one of the file keys or adjust its matrix values so sanitized names are unique."
            )
        seen_env_names[env_name] = (file_key, non_arch)
        env_order.append((env_name, file_key, non_arch, group_entries))

    workspace_platforms: list[PlatformSpec] = []
    workspace_platforms_seen: set[PlatformSpec] = set()
    env_platforms: dict[str, tuple[PlatformSpec, ...]] = {}
    env_include_payloads: dict[str, list[tuple[str, FeaturePayload]]] = {}
    include_payload_groups: dict[str, dict[FeaturePayload, list[tuple[str, tuple[tuple[str, str | None], ...]]]]] = {}
    has_pypi = False

    for env_name, _, non_arch, group_entries in env_order:
        cuda_value = dict(non_arch).get("cuda") or None

        subdirs: list[str] = []
        entries_by_subdir: dict[str, WorkspaceFileEntry] = {}
        for entry in group_entries:
            arch_value = dict(entry.matrix_combo).get("arch")
            entry_subdirs = (map_arch_to_subdir(arch_value),) if arch_value else DEFAULT_SUBDIRS
            for subdir in entry_subdirs:
                if subdir not in entries_by_subdir:
                    subdirs.append(subdir)
                    entries_by_subdir[subdir] = entry

        include_names = list(dict.fromkeys(inc.include for entry in group_entries for inc in entry.includes))
        inc_maps_by_subdir = {
            subdir: {inc.include: inc for inc in entries_by_subdir[subdir].includes} for subdir in subdirs
        }

        env_plats: list[PlatformSpec] = []
        for subdir in subdirs:
            subdir_conda = frozenset().union(*(inc.conda for inc in entries_by_subdir[subdir].includes))
            glibc_value = infer_glibc_version(subdir_conda, subdir=subdir)
            plat = PlatformSpec(subdir=subdir, cuda=cuda_value, glibc=glibc_value)
            env_plats.append(plat)
            if plat not in workspace_platforms_seen:
                workspace_platforms_seen.add(plat)
                workspace_platforms.append(plat)
        env_platforms[env_name] = tuple(env_plats)

        resolved_list: list[tuple[str, FeaturePayload]] = []
        for inc_name in include_names:
            conda_by_subdir: dict[str, frozenset[CondaSpec]] = {}
            pypi_by_subdir: dict[str, frozenset[PypiSpec]] = {}
            for subdir in subdirs:
                resolved = inc_maps_by_subdir[subdir].get(inc_name)
                conda_by_subdir[subdir] = resolved.conda if resolved is not None else frozenset()
                pypi_by_subdir[subdir] = resolved.pypi if resolved is not None else frozenset()
            payload = _build_feature_payload(subdirs, conda_by_subdir, pypi_by_subdir)
            if payload.is_empty:
                continue
            if payload.has_pypi:
                has_pypi = True
            resolved_list.append((inc_name, payload))
            include_payload_groups.setdefault(inc_name, {}).setdefault(payload, []).append((env_name, non_arch))
        env_include_payloads[env_name] = resolved_list

    platform_names = _assign_platform_names(workspace_platforms)

    used_feature_names: set[str] = set()
    feature_layers_by_name: list[tuple[str, FeatureLayer]] = []
    payload_to_feature_names: dict[tuple[str, FeaturePayload], tuple[str, ...]] = {}

    for inc_name, groups_dict in include_payload_groups.items():
        base_names = _choose_variant_feature_names(inc_name, list(groups_dict.items()), used_feature_names)
        for payload, base_name in base_names.items():
            layers = _split_payload_into_layers(payload)
            layer_names: list[str] = []
            for idx, layer in enumerate(layers):
                fname = base_name if idx == 0 else _claim_unique_name(f"{base_name}-{idx + 1}", used_feature_names)
                layer_names.append(fname)
                feature_layers_by_name.append((fname, layer))
            payload_to_feature_names[(inc_name, payload)] = tuple(layer_names)

    doc = tomlkit.document()
    doc["workspace"] = _build_workspace_table(
        normalized_channels=normalized_channels,
        platforms=workspace_platforms,
        platform_names=platform_names,
        has_pypi=has_pypi,
    )

    if feature_layers_by_name:
        features_root = tomlkit.table(is_super_table=True)
        for fname, layer in feature_layers_by_name:
            _attach_feature_layer(features_root, fname, layer)
        doc["feature"] = features_root

    environments_table = tomlkit.table()
    for env_name, _, _, _ in env_order:
        env_features: list[str] = []
        for inc_name, payload in env_include_payloads[env_name]:
            env_features.extend(payload_to_feature_names[(inc_name, payload)])
        env_entry = tomlkit.inline_table()
        env_entry["features"] = env_features
        env_entry["platforms"] = [platform_names[p] for p in env_platforms[env_name]]
        env_entry["no-default-feature"] = True
        environments_table[env_name] = env_entry
    doc["environments"] = environments_table

    body = tomlkit.dumps(doc)
    if not body.endswith("\n"):
        body += "\n"
    return _format_header(config_file, output_dir) + body


def render_standalone_pixi_toml(
    *,
    entries: Sequence[WorkspaceFileEntry],
    conda_channels: Sequence[str],
    config_file: os.PathLike[str] | str,
    output_dir: os.PathLike[str] | str,
) -> str:
    """Render a standalone single-environment ``pixi.toml`` for stdout mode.

    Emits flat ``[dependencies]`` / ``[pypi-dependencies]`` tables when every
    package name has a single constraint across all resolved ``includes``.
    When distinct constraints exist for the same package name, emits per-group
    ``[feature.<name>]`` tables referenced by ``[environments].default`` so
    Pixi intersects constraints natively.

    Parameters
    ----------
    entries : Sequence[WorkspaceFileEntry]
        Resolved matrix combinations across one or more requested file keys.
        All entries must share a single non-``arch`` matrix combination.
    conda_channels : Sequence[str]
        Ordered conda channels (including any prepended channels).
    config_file : PathLike | str
        Path to ``dependencies.yaml`` for the generated header comment.
    output_dir : PathLike | str
        Directory relative to which the config path is shown in the header.

    Returns
    -------
    str
        Complete ``pixi.toml`` contents including the standard header.
    """
    normalized_channels = [normalize_channel(ch) for ch in conda_channels]

    non_arch_combos = {tuple((k, v) for k, v in entry.matrix_combo if k != "arch") for entry in entries}
    if len(non_arch_combos) > 1:
        raise ValueError(
            "Writing Pixi output to stdout requires a single non-arch matrix combination, "
            f"got {len(non_arch_combos)} combinations. Pass '--matrix' with one value per matrix key."
        )
    non_arch = next(iter(non_arch_combos)) if non_arch_combos else ()
    cuda_value = dict(non_arch).get("cuda") or None

    subdirs: list[str] = []
    includes_by_subdir: dict[str, dict[str, ResolvedInclude]] = {}
    include_order_seen: dict[str, None] = {}
    for entry in entries:
        arch_value = dict(entry.matrix_combo).get("arch")
        entry_subdirs = (map_arch_to_subdir(arch_value),) if arch_value else DEFAULT_SUBDIRS
        for subdir in entry_subdirs:
            if subdir not in includes_by_subdir:
                subdirs.append(subdir)
                includes_by_subdir[subdir] = {}
            for inc in entry.includes:
                include_order_seen[inc.include] = None
                existing = includes_by_subdir[subdir].get(inc.include)
                if existing is None:
                    includes_by_subdir[subdir][inc.include] = inc
                else:
                    includes_by_subdir[subdir][inc.include] = ResolvedInclude(
                        include=inc.include,
                        conda=existing.conda | inc.conda,
                        pypi=existing.pypi | inc.pypi,
                    )
    include_order = list(include_order_seen)

    if not subdirs:
        subdirs = list(DEFAULT_SUBDIRS)
        for subdir in subdirs:
            includes_by_subdir[subdir] = {}

    merged_conda_by_subdir = {
        subdir: frozenset().union(*(inc.conda for inc in includes_by_subdir[subdir].values())) for subdir in subdirs
    }
    merged_pypi_by_subdir = {
        subdir: frozenset().union(*(inc.pypi for inc in includes_by_subdir[subdir].values())) for subdir in subdirs
    }

    platforms = [
        PlatformSpec(
            subdir=subdir,
            cuda=cuda_value,
            glibc=infer_glibc_version(merged_conda_by_subdir[subdir], subdir=subdir),
        )
        for subdir in subdirs
    ]
    platform_names = _assign_platform_names(platforms)

    per_include_payloads: list[tuple[str, FeaturePayload]] = []
    has_pypi = False
    for inc_name in include_order:
        conda_by_subdir = {
            subdir: (
                found_c.conda if (found_c := includes_by_subdir[subdir].get(inc_name)) is not None else frozenset()
            )
            for subdir in subdirs
        }
        pypi_by_subdir = {
            subdir: (found_p.pypi if (found_p := includes_by_subdir[subdir].get(inc_name)) is not None else frozenset())
            for subdir in subdirs
        }
        payload = _build_feature_payload(subdirs, conda_by_subdir, pypi_by_subdir)
        if payload.is_empty:
            continue
        if payload.has_pypi:
            has_pypi = True
        per_include_payloads.append((inc_name, payload))

    merged_payload = _build_feature_payload(subdirs, merged_conda_by_subdir, merged_pypi_by_subdir)
    merged_layers = _split_payload_into_layers(merged_payload)

    doc = tomlkit.document()
    doc["workspace"] = _build_workspace_table(
        normalized_channels=normalized_channels,
        platforms=platforms,
        platform_names=platform_names,
        has_pypi=has_pypi,
    )

    if len(merged_layers) == 1:
        layer = merged_layers[0]
        if layer.shared_conda or (not layer.shared_pypi and not layer.target_conda and not layer.target_pypi):
            doc["dependencies"] = _populate_spec_table(layer.shared_conda)
        if layer.shared_pypi:
            doc["pypi-dependencies"] = _populate_spec_table(layer.shared_pypi)
        if layer.target_conda or layer.target_pypi:
            target_root = tomlkit.table(is_super_table=True)
            conda_map = dict(layer.target_conda)
            pypi_map = dict(layer.target_pypi)
            ordered_subdirs: list[str] = []
            for subdir, _ in layer.target_conda:
                if subdir not in ordered_subdirs:
                    ordered_subdirs.append(subdir)
            for subdir, _ in layer.target_pypi:
                if subdir not in ordered_subdirs:
                    ordered_subdirs.append(subdir)
            for subdir in ordered_subdirs:
                subdir_table = tomlkit.table(is_super_table=True)
                if subdir in conda_map:
                    subdir_table["dependencies"] = _populate_spec_table(conda_map[subdir])
                if subdir in pypi_map:
                    subdir_table["pypi-dependencies"] = _populate_spec_table(pypi_map[subdir])
                target_root[subdir] = subdir_table
            doc["target"] = target_root
    else:
        used_feature_names: set[str] = set()
        features_root = tomlkit.table(is_super_table=True)
        default_features: list[str] = []
        for inc_name, payload in per_include_payloads:
            layers = _split_payload_into_layers(payload)
            base_name = _claim_unique_name(inc_name, used_feature_names)
            for idx, layer in enumerate(layers):
                fname = base_name if idx == 0 else _claim_unique_name(f"{base_name}-{idx + 1}", used_feature_names)
                _attach_feature_layer(features_root, fname, layer)
                default_features.append(fname)
        doc["feature"] = features_root
        environments_table = tomlkit.table()
        default_env = tomlkit.inline_table()
        default_env["features"] = default_features
        default_env["no-default-feature"] = True
        environments_table["default"] = default_env
        doc["environments"] = environments_table

    body = tomlkit.dumps(doc)
    if not body.endswith("\n"):
        body += "\n"
    return _format_header(config_file, output_dir) + body
