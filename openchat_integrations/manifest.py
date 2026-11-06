"""Manifest loading and profile resolution for Open-Chat integrations.

The manifest (`integrations.yaml` at the repository root) is the single source
of truth for integration source locations, profile membership, and the Go /
frontend contributions of each integration.
"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional


def _ensure_yaml():
    """Import PyYAML, installing it on demand for CI/dev convenience.

    The build images install PyYAML explicitly; this fallback keeps the manager
    working on minimal runners/sandboxes without a separate setup step.
    """
    try:
        import yaml  # noqa: F401

        return yaml
    except ModuleNotFoundError:
        pass

    attempts = (
        [sys.executable, "-m", "pip", "install", "--quiet", "pyyaml"],
        [sys.executable, "-m", "pip", "install", "--quiet", "--break-system-packages", "pyyaml"],
        [sys.executable, "-m", "pip", "install", "--quiet", "--user", "pyyaml"],
    )
    last_error: Optional[Exception] = None
    for attempt in attempts:
        try:
            subprocess.check_call(attempt)
            break
        except (subprocess.CalledProcessError, FileNotFoundError) as exc:
            last_error = exc
    try:
        import yaml  # noqa: F401

        return yaml
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "PyYAML is required by the integration manager; install it with "
            "`python3 -m pip install pyyaml`"
        ) from (last_error or exc)


yaml = _ensure_yaml()

MANIFEST_NAME = "integrations.yaml"
LOCAL_OVERLAY_NAME = "integrations.local.yaml"

# Private manifest fragment and lockfile, mirrored from a `ci` checkout into a
# stable gitignored location by `profile setup`. When the mirror is absent (e.g.
# inside a Docker build that only copied the ci checkout, not the mirror) the
# fragment is read straight from the checkout.
PRIVATE_MANIFEST_REL = Path(".integrations") / "private" / "integrations.private.yaml"
PRIVATE_LOCK_REL = Path(".integrations") / "private" / "integrations.private.lock.json"
CI_FRAGMENT_REL = Path("development") / "ci" / "openchat"
CI_MANIFEST_REL = CI_FRAGMENT_REL / "integrations.private.yaml"
CI_LOCK_REL = CI_FRAGMENT_REL / "integrations.private.lock.json"

VALID_SOURCES = ("git", "local", "submodule")


def _deep_merge(base: Dict[str, Any], extra: Dict[str, Any]) -> Dict[str, Any]:
    """Recursively merge ``extra`` into ``base`` (extra wins)."""
    merged = dict(base)
    for key, value in extra.items():
        current = merged.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            merged[key] = _deep_merge(current, value)
        else:
            merged[key] = value
    return merged


class ManifestError(RuntimeError):
    pass


@dataclass
class FrontendPage:
    source: str
    asset: str
    route: Optional[str] = None
    public: bool = False


@dataclass
class FrontendMount:
    """Map a directory in the integration's frontend to an aggregator path.

    `source` is relative to the integration's frontend directory (e.g. `pages`
    or `pages/sign-up`); `dest` is relative to the aggregator's `frontend/pages`
    (e.g. `integrations/<name>` or `sign-up`). The destination determines the
    Vike route, so a mount can place pages at the default `/integrations/<name>`
    prefix or at an arbitrary root route.
    """

    source: str
    dest: str


@dataclass
class Frontend:
    name: str
    package: Optional[str] = None
    path: str = "frontend"
    pages: List[FrontendPage] = field(default_factory=list)
    extension: Optional[str] = None
    mounts: List[FrontendMount] = field(default_factory=list)


@dataclass
class Integration:
    id: str
    module: str
    import_path: str
    source: str
    repo: Optional[str]
    ref: str
    path: str
    private: bool
    tags: List[str]
    bootstrap: Optional[str]
    depends_on: List[str]
    frontend: Optional[Frontend]

    @property
    def dir_name(self) -> str:
        return Path(self.path).name


@dataclass
class Manifest:
    version: int
    default_profile: str
    cache_dir: str
    profiles: Dict[str, List[str]]
    integrations: Dict[str, Integration]
    repo_root: Path

    @classmethod
    def load(
        cls,
        repo_root: Path,
        apply_local_overlay: bool = True,
        private_fragment: Optional[Path] = None,
    ) -> "Manifest":
        repo_root = repo_root.resolve()
        manifest_path = repo_root / MANIFEST_NAME
        if not manifest_path.exists():
            raise ManifestError(f"manifest not found: {manifest_path}")

        raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
        if not isinstance(raw, dict):
            raise ManifestError("manifest root must be a mapping")

        # Merge the private fragment (private integrations + profiles) when the
        # owning checkout (or its mirror) is present. It is a no-op for
        # public-only profiles.
        if private_fragment is not None:
            candidates = [private_fragment]
        else:
            candidates = [
                repo_root / PRIVATE_MANIFEST_REL,
                repo_root / CI_MANIFEST_REL,
            ]
        for fragment_path in candidates:
            if not fragment_path.exists():
                continue
            fragment = yaml.safe_load(fragment_path.read_text(encoding="utf-8")) or {}
            if not isinstance(fragment, dict):
                raise ManifestError(f"private manifest {fragment_path} must be a mapping")
            raw = _deep_merge(raw, fragment)
            break

        overlay: Dict[str, Any] = {}
        overlay_path = repo_root / LOCAL_OVERLAY_NAME
        if apply_local_overlay and overlay_path.exists():
            loaded = yaml.safe_load(overlay_path.read_text(encoding="utf-8")) or {}
            if isinstance(loaded, dict):
                overlay = loaded

        version = int(raw.get("version", 1))
        default_profile = str(raw.get("default_profile", "default"))
        cache_dir = str(raw.get("cache_dir", ".integrations"))

        profiles_raw = raw.get("profiles") or {}
        if not isinstance(profiles_raw, dict):
            raise ManifestError("profiles must be a mapping")
        profiles: Dict[str, List[str]] = {}
        for name, ids in profiles_raw.items():
            if not isinstance(ids, list):
                raise ManifestError(f"profile {name!r} must be a list")
            profiles[str(name)] = [str(i) for i in ids]

        integrations_raw = raw.get("integrations") or {}
        if not isinstance(integrations_raw, dict):
            raise ManifestError("integrations must be a mapping")

        overrides_raw = overlay.get("overrides") or {}
        if not isinstance(overrides_raw, dict):
            raise ManifestError("integrations.local.yaml overrides must be a mapping")

        integrations: Dict[str, Integration] = {}
        for integ_id, entry in integrations_raw.items():
            integ_id = str(integ_id)
            if not isinstance(entry, dict):
                raise ManifestError(f"integration {integ_id!r} must be a mapping")

            merged = dict(entry)
            override = overrides_raw.get(integ_id)
            if isinstance(override, dict):
                merged.update(override)

            integrations[integ_id] = _parse_integration(integ_id, merged)

        manifest = cls(
            version=version,
            default_profile=default_profile,
            cache_dir=cache_dir,
            profiles=profiles,
            integrations=integrations,
            repo_root=repo_root,
        )
        manifest.validate()
        return manifest

    def validate(self) -> None:
        for profile, ids in self.profiles.items():
            for integ_id in ids:
                if integ_id == "*":
                    continue
                # A `!id` entry excludes an integration from the profile (used to
                # keep two mutually-exclusive integrations that share Go tool
                # names, eg the private and community coders, from ever being
                # built together). It must still name a known integration.
                if integ_id.startswith("!"):
                    if integ_id[1:] not in self.integrations:
                        raise ManifestError(
                            f"profile {profile!r} excludes unknown integration {integ_id[1:]!r}"
                        )
                    continue
                if integ_id not in self.integrations:
                    raise ManifestError(
                        f"profile {profile!r} references unknown integration {integ_id!r}"
                    )
        for integ in self.integrations.values():
            for dep in integ.depends_on:
                if dep not in self.integrations:
                    raise ManifestError(
                        f"integration {integ.id!r} depends on unknown integration {dep!r}"
                    )

    def resolve_profile(self, profile: Optional[str]) -> str:
        if not profile:
            profile = os.environ.get("INTEGRATION_PROFILE") or self.default_profile
        if profile not in self.profiles:
            known = ", ".join(sorted(self.profiles))
            raise ManifestError(f"unknown profile {profile!r} (known: {known})")
        return profile

    def profile_ids(self, profile: str) -> List[str]:
        raw = self.profiles[profile]
        # `!id` entries exclude an integration from an otherwise `*` (or explicit)
        # membership, so two integrations that share Go tool names (the private
        # and community coders) can coexist in one manifest without ever being
        # built together.
        excludes = {i[1:] for i in raw if i.startswith("!")}
        members = [i for i in raw if not i.startswith("!")]
        if "*" in members:
            ids = list(self.integrations.keys())
        else:
            # Preserve manifest declaration order.
            member_set = set(members)
            ids = [i for i in self.integrations if i in member_set]
        return [i for i in ids if i not in excludes]

    def closure(self, ids: List[str]) -> List[str]:
        """Return ids plus every transitively required integration."""
        seen: List[str] = []
        pending = list(ids)
        known = set(ids)
        while pending:
            current = pending.pop(0)
            if current in seen:
                continue
            seen.append(current)
            integ = self.integrations.get(current)
            if integ is None:
                continue
            for dep in integ.depends_on:
                if dep not in known:
                    known.add(dep)
                    pending.append(dep)
        # Keep deterministic manifest order.
        return [i for i in self.integrations if i in set(seen)]

    def path_for(self, integ: Integration) -> Path:
        return (self.repo_root / integ.path).resolve()


def _parse_frontend(raw: Any, integ_id: str) -> Optional[Frontend]:
    if raw is None:
        return None
    if isinstance(raw, str):
        return Frontend(name=raw)
    if not isinstance(raw, dict):
        raise ManifestError(f"integration {integ_id!r} frontend must be a mapping")
    name = str(raw.get("name") or integ_id)
    pages: List[FrontendPage] = []
    for page in raw.get("pages") or []:
        if not isinstance(page, dict):
            raise ManifestError(f"integration {integ_id!r} frontend page must be a mapping")
        source = str(page.get("source", "")).strip()
        asset = str(page.get("asset", "")).strip()
        if not source or not asset:
            raise ManifestError(
                f"integration {integ_id!r} frontend page needs source and asset"
            )
        pages.append(
            FrontendPage(
                source=source,
                asset=asset,
                route=str(page["route"]) if page.get("route") else None,
                public=bool(page.get("public", False)),
            )
        )
    return Frontend(
        name=name,
        package=str(raw["package"]) if raw.get("package") else None,
        path=str(raw.get("path", "frontend")),
        pages=pages,
        extension=str(raw["extension"]) if raw.get("extension") else None,
        mounts=_parse_frontend_mounts(integ_id, raw.get("mounts")),
    )


def _parse_frontend_mounts(integ_id: str, raw: Any) -> List[FrontendMount]:
    mounts: List[FrontendMount] = []
    for mount in raw or []:
        if not isinstance(mount, dict):
            raise ManifestError(f"integration {integ_id!r} frontend mount must be a mapping")
        source = str(mount.get("source", "")).strip()
        dest = str(mount.get("dest", "")).strip()
        if not source:
            raise ManifestError(f"integration {integ_id!r} frontend mount needs source")
        mounts.append(FrontendMount(source=source, dest=dest))
    return mounts


def _parse_integration(integ_id: str, entry: Dict[str, Any]) -> Integration:
    module = str(entry.get("module", "")).strip()
    import_path = str(entry.get("import", "") or module).strip()
    if not module:
        raise ManifestError(f"integration {integ_id!r} is missing module")
    if not import_path:
        raise ManifestError(f"integration {integ_id!r} is missing import")

    source = str(entry.get("source", "git")).strip() or "git"
    if source not in VALID_SOURCES:
        raise ManifestError(
            f"integration {integ_id!r} has invalid source {source!r} "
            f"(valid: {', '.join(VALID_SOURCES)})"
        )

    repo = entry.get("repo")
    repo = str(repo).strip() if repo else None
    if source == "git" and not repo:
        raise ManifestError(f"integration {integ_id!r} with source git needs repo")

    path = str(entry.get("path", "")).strip()
    if not path:
        raise ManifestError(f"integration {integ_id!r} is missing path")

    ref = str(entry.get("ref", "main")).strip() or "main"

    tags = [str(t) for t in (entry.get("tags") or [])]
    depends_on = [str(d) for d in (entry.get("depends_on") or [])]

    bootstrap = entry.get("bootstrap")
    bootstrap = str(bootstrap) if bootstrap else None

    # Developer override: OPENCHAT_INTEGRATION_<ID>_PATH points an integration
    # at a local checkout without editing the manifest.
    env_path = os.environ.get(f"OPENCHAT_INTEGRATION_{integ_id.upper()}_PATH")
    if env_path:
        source = "local"
        path = env_path
        repo = None

    return Integration(
        id=integ_id,
        module=module,
        import_path=import_path,
        source=source,
        repo=repo,
        ref=ref,
        path=path,
        private=bool(entry.get("private", False)),
        tags=tags,
        bootstrap=bootstrap,
        depends_on=depends_on,
        frontend=_parse_frontend(entry.get("frontend"), integ_id),
    )
