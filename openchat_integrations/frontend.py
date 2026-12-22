"""Data-driven export of prerendered integration frontend pages.

Replaces the previously hardcoded `frontend/scripts/export_integration_pages.sh`
mapping. The page list comes from the manifest (`frontend.pages`), or from an
integration-owned `integration.frontend.json` when present (Phase 2).
"""

from __future__ import annotations

import json
import os
import shutil
import warnings
from pathlib import Path
from typing import Callable, List, Optional

from .manifest import Frontend, FrontendMount, FrontendPage, Integration, Manifest


class ExportError(RuntimeError):
    pass


def _replace_symlink(target: Path, link: Path) -> None:
    if link.is_symlink() or link.exists():
        if link.is_dir() and not link.is_symlink():
            shutil.rmtree(link)
        else:
            link.unlink()
    link.parent.mkdir(parents=True, exist_ok=True)
    # Relative links stay valid wherever the repo is mounted: the manager may
    # run in the integration-sync container while Vite resolves the pages in
    # the frontend container, where the absolute repo root differs.
    os.symlink(os.path.relpath(target, start=link.parent), link)


def _ensure_frontend_workspace(frontend_root: Path, log) -> None:
    """Add `integrations/*` to the frontend npm workspaces once."""
    package_json = frontend_root / "package.json"
    if not package_json.exists():
        return
    data = json.loads(package_json.read_text(encoding="utf-8"))
    workspaces = data.get("workspaces")
    if not isinstance(workspaces, list):
        return
    if "integrations/*" in workspaces:
        return
    workspaces.append("integrations/*")
    data["workspaces"] = workspaces
    package_json.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    log("frontend: added integrations/* to npm workspaces")


FRONTEND_JSON_NAME = "integration.frontend.json"


def _load_frontend_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def effective_frontend(manifest: Manifest, integ: Integration) -> Optional[Frontend]:
    """Resolve the frontend contribution of an integration.

    An integration owns its frontend contribution: if the integration checkout
    provides `integration.frontend.json`, it fully describes the page set
    (name defaults to the integration id when no manifest entry exists). The
    manifest `frontend` entry only matters for the publish-name/link target
    and a bundled npm `package`, neither of which the JSON needs.
    """
    json_path = manifest.path_for(integ) / FRONTEND_JSON_NAME
    if json_path.exists():
        from .manifest import Frontend as _Frontend

        raw = _load_frontend_json(json_path)
        default = integ.frontend
        name = default.name if default else integ.id
        package = default.package if default else None
        path = default.path if default else "frontend"
        return _Frontend(
            name=str(raw.get("name", name)),
            package=raw.get("package") or package,
            path=str(raw.get("path", path)),
            pages=_pages_from_integration_json(json_path),
            extension=str(raw.get("extension", "") or (default.extension if default else "") or ""),
            mounts=_mounts_from_integration_json(json_path),
        )
    return integ.frontend


def _prune_integration_links(frontend_root: Path, manifest: Manifest) -> None:
    """Remove manager-owned symlinks that point into integration checkouts.

    Mounts can move pages to arbitrary (root) routes, so stale links from a
    previously selected profile must be removed before re-linking — otherwise a
    core-only build would still contain a private page.
    """
    bases = []
    for integ in manifest.integrations.values():
        try:
            bases.append(manifest.path_for(integ).resolve())
        except OSError:
            continue
    if not bases:
        return

    def owned(link: Path) -> bool:
        if not link.is_symlink():
            return False
        try:
            target = (link.parent / os.readlink(link)).resolve()
        except OSError:
            return False
        # Integration checkouts always live under clients/integrations, so any
        # link pointing there is manager-owned even when the current profile
        # (e.g. core-only, which has no private manifest) does not list the
        # integration. This prevents stale private pages leaking into a build.
        if "clients" in target.parts and "integrations" in target.parts:
            return True
        return any(target == base or base in target.parents for base in bases)

    roots = [p for p in (frontend_root / "pages", frontend_root / "integrations") if p.exists()]
    for root in roots:
        for current, dirs, files in os.walk(root, followlinks=False):
            for name in list(dirs):
                candidate = Path(current) / name
                if owned(candidate):
                    candidate.unlink()
                    dirs.remove(name)
            for name in files:
                candidate = Path(current) / name
                if owned(candidate):
                    candidate.unlink()

    # Remove now-empty directories the manager created under the page prefixes.
    for prefix in (frontend_root / "pages" / "integrations", frontend_root / "integrations"):
        if not prefix.exists():
            continue
        for current, dirs, files in os.walk(prefix, topdown=False):
            if Path(current) == prefix:
                continue
            try:
                if not any(Path(current).iterdir()):
                    Path(current).rmdir()
            except OSError:
                pass


def link(manifest: Manifest, selected: List[str], log) -> int:
    """Link integration-owned Vike frontend pages/packages into the aggregator.

    Integration pages live in the (possibly private) integration repositories
    under `frontend/pages`. They are symlinked into
    `frontend/pages/integrations/<name>` so Vike's filesystem routing picks
    them up, but only for integrations present in the current profile. This
    keeps per-integration React code out of the public frontend repository.
    Integrations may additionally ship a full npm package under `frontend/`
    (with `package.json`), which is linked into `frontend/integrations/<id>`.
    """
    frontend_root = manifest.repo_root / "frontend"
    if not frontend_root.exists():
        log("frontend: aggregator not present, skipping")
        return 0

    integ_root = frontend_root / "integrations"
    _prune_integration_links(frontend_root, manifest)
    packages_linked = 0
    pages_linked = 0
    linked_extensions: List[str] = []
    for integ_id in selected:
        integ = manifest.integrations[integ_id]
        front = effective_frontend(manifest, integ)
        if front is None:
            continue
        src = manifest.path_for(integ) / front.path
        if not src.exists():
            continue
        if front.package and (src / "package.json").exists():
            _replace_symlink(src, integ_root / integ_id)
            packages_linked += 1
        # Link the integration's page mounts. Without an explicit `mounts` list
        # the whole `pages/` directory mounts under the default
        # `/integrations/<name>` route prefix; explicit mounts can place pages at
        # arbitrary (root) routes (e.g. `/sign-up`).
        mounts = front.mounts or [_default_mount(front)]
        linked_any = False
        for mount in mounts:
            src_dir = src / mount.source if mount.source else src
            if not src_dir.exists():
                continue
            _warn_on_generic_overview_shadow(
                integ_id, mount, src_dir, frontend_root, log
            )
            dest = Path("pages") / mount.dest if mount.dest else Path("pages")
            _replace_symlink(src_dir, frontend_root / dest)
            pages_linked += 1
            linked_any = True
        if linked_any:
            _anchor_node_modules(src, frontend_root, log)
            extension = (front.extension or "").strip()
            if extension:
                linked_extensions.append(
                    f'import "../pages/integrations/{front.name}/{extension}";'
                )

    # Always rewrite the extensions entry: profiles without chat extensions
    # must reset the committed baseline to empty, otherwise a previously linked
    # private page set would leave dangling imports.
    write_extensions_entry(frontend_root, linked_extensions)

    if packages_linked:
        _ensure_frontend_workspace(frontend_root, log)
    if packages_linked or pages_linked:
        log(
            f"frontend: linked {pages_linked} page set(s) "
            f"and {packages_linked} package(s)"
        )
    return pages_linked + packages_linked


EXTENSIONS_ENTRY_REL = Path("integrations") / "extensions.gen.ts"


def write_extensions_entry(frontend_root: Path, imports: List[str]) -> None:
    """(Re)generate the aggregator side of integration frontend registrations.

    The public app imports this module at startup (LayoutDefault). It is
    committed as an empty baseline; private integrations only add their import
    when linked (see `integration.frontend.json` -> `extension`).
    """
    entry = frontend_root / EXTENSIONS_ENTRY_REL
    entry.parent.mkdir(parents=True, exist_ok=True)
    body = "\n".join(imports) + "\n" if imports else ""
    entry.write_text(body, encoding="utf-8")


def _anchor_node_modules(
    src: Path, frontend_root: Path, log: Optional[Callable[[str], None]] = None
) -> None:
    """Point the linked page set's `frontend/node_modules` at the aggregator.

    Vite (rolldown) resolves bare imports from the symlink target's real
    location, which is outside the aggregator's node_modules tree. A
    localizing symlink keeps dev-mode and image builds working; the
    integration repos gitignore `frontend/node_modules`. Idempotent.
    """

    def warn(message: str) -> None:
        if log is None:
            warnings.warn(message, stacklevel=2)
        else:
            log(message)

    node_modules = src / "node_modules"
    rel = os.path.relpath(frontend_root / "node_modules", start=src)
    if node_modules.is_symlink():
        try:
            current = node_modules.readlink()
        except OSError:
            current = None
        if current == Path(rel):
            return
        # A stale or foreign symlink (for example one tracked inside an
        # integration repository) cannot be replaced in place, because
        # ``symlink_to`` raises ``FileExistsError``. Unlink it first.
        try:
            node_modules.unlink()
        except OSError as exc:
            warn(f"warning: could not replace node_modules anchor at {src}: {exc}")
            return
    elif node_modules.exists():
        # A real node_modules in the integration checkout wins.
        return
    try:
        node_modules.symlink_to(rel)
    except OSError as exc:
        warn(f"warning: could not create node_modules anchor at {src}: {exc}")


def _default_mount(front: Frontend) -> FrontendMount:
    return FrontendMount(source="pages", dest=f"integrations/{front.name}")


_ROOT_PAGE_NAMES = ("+Page.tsx", "+Page.jsx", "+Page.ts", "+Page.js")


def _root_page_files(directory: Path) -> List[Path]:
    """Return the Vike root `+Page.*` files directly inside a page mount."""
    if not directory.is_dir():
        return []
    return [
        entry
        for entry in sorted(directory.iterdir())
        if entry.is_file() and entry.name in _ROOT_PAGE_NAMES
    ]


def _warn_on_generic_overview_shadow(
    integ_id: str,
    mount: FrontendMount,
    src_dir: Path,
    frontend_root: Path,
    log,
) -> None:
    """Warn when an integration's root page shadows the generic overview route.

    The aggregator owns `/integrations/<name>/` through the generic
    `pages/integrations/@integration_name/+Page.tsx` route (and the backend's
    canonical redirect). An integration that mounts a root `+Page.*` at the
    same prefix takes that route over with a bespoke page, so the shared
    IntegrationOverviewView (README/API/models/pages/docs tabs) never renders.
    Sub-pages under `pages/<subroute>/` are unaffected. Warn instead of failing
    so older integrations with a root page keep building until they migrate.
    """
    dest = mount.dest.strip("/")
    parts = Path(dest).parts
    if len(parts) != 2 or parts[0] != "integrations":
        return
    if parts[1] not in (integ_id,):
        return
    root_pages = _root_page_files(src_dir)
    if not root_pages:
        return
    names = ", ".join(p.name for p in root_pages)
    route = "/" + dest
    log(
        f"warning: integration {integ_id} ships root page(s) {names} at {route}/, "
        "which shadows the aggregator's generic integration overview "
        "(IntegrationOverviewView); move the page(s) under a sub-route so "
        f"{route}/ keeps the shared overview"
    )


def _mounts_from_integration_json(path: Path) -> List[FrontendMount]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    mounts: List[FrontendMount] = []
    for mount in raw.get("mounts") or []:
        if not isinstance(mount, dict):
            raise ExportError(f"{path}: mount must be a mapping")
        source = str(mount.get("source", "")).strip()
        dest = str(mount.get("dest", "")).strip()
        if not source:
            raise ExportError(f"{path}: mount needs a source")
        mounts.append(FrontendMount(source=source, dest=dest))
    return mounts


def _pages_from_integration_json(path: Path) -> List[FrontendPage]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    pages: List[FrontendPage] = []
    for page in raw.get("pages") or []:
        source = str(page.get("source", "")).strip()
        asset = str(page.get("asset", "")).strip()
        if not source or not asset:
            raise ExportError(f"{path}: page needs source and asset")
        pages.append(
            FrontendPage(
                source=source,
                asset=asset,
                route=str(page["route"]) if page.get("route") else None,
                public=bool(page.get("public", False)),
            )
        )
    return pages


def pages_for(manifest: Manifest, integ: Integration) -> List[FrontendPage]:
    front = effective_frontend(manifest, integ)
    if front is None:
        return []
    return front.pages


def export_pages(
    manifest: Manifest,
    selected: List[str],
    dist_dir: Path,
    *,
    check: bool,
    log,
) -> int:
    """Copy prerendered pages into each integration's embedded assets.

    Returns the number of pages exported. When `check` is true, only verifies
    that every source exists.
    """
    count = 0
    missing: List[str] = []
    for integ_id in selected:
        integ = manifest.integrations[integ_id]
        pages = pages_for(manifest, integ)
        if not pages:
            continue
        target_root = manifest.path_for(integ) / "frontend_assets"
        for page in pages:
            src = dist_dir / page.source / "index.html"
            dst = target_root / page.asset
            if not src.exists():
                missing.append(f"{integ_id}: {src}")
                continue
            if not check:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
            count += 1

    if missing:
        raise ExportError(
            "missing prerendered pages (run the frontend build first):\n  "
            + "\n  ".join(missing)
        )
    action = "verified" if check else "exported"
    log(f"export: {action} {count} integration pages")
    return count
