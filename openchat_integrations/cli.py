"""Command line interface for the Open-Chat integration manager.

Usage:
    python3 -m openchat_integrations sync [--profile P] [--frozen] [--update]
    python3 -m openchat_integrations resolve [--profile P]
    python3 -m openchat_integrations export [--profile P] [--check]
    python3 -m openchat_integrations prepare [--profile P] [--frozen] [--update]
    python3 -m openchat_integrations check [--profile P]
    python3 -m openchat_integrations list [--profile P]
    python3 -m openchat_integrations dev --integration ID --path DIR
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import List, Optional

from . import credentials, cross_context, frontend, gowork, setup, sources
from .manifest import Manifest, ManifestError, MANIFEST_NAME, LOCAL_OVERLAY_NAME
from .sources import Lockfile, SourceError, load_lockfiles
from .setup import SetupError

LOCKFILE_NAME = "integrations.lock.json"


def log(message: str) -> None:
    print(f"[integrations] {message}", file=sys.stderr, flush=True)


def find_repo_root(start: Optional[Path]) -> Path:
    current = (start or Path.cwd()).resolve()
    for candidate in [current, *current.parents]:
        if (candidate / MANIFEST_NAME).exists():
            return candidate
    raise ManifestError(f"could not find {MANIFEST_NAME} above {current}")


def _repo_root(args) -> Path:
    return find_repo_root(Path(args.repo_root) if args.repo_root else None)


def _ensure_setup(args) -> Path:
    """Materialize the profile setup before any command that needs it."""
    repo_root = _repo_root(args)
    if getattr(args, "no_setup", False) or os.environ.get("OPENCHAT_NO_SETUP") == "1":
        return repo_root
    profile = setup.resolve_profile(repo_root, getattr(args, "profile", None))
    setup.ensure(
        repo_root,
        profile,
        force=getattr(args, "force_setup", False),
        update=getattr(args, "update", False),
        log=log,
    )
    return repo_root


def _lock(args, repo_root: Path) -> tuple:
    public = repo_root / LOCKFILE_NAME
    private = setup.existing_private_lock(repo_root) or setup.private_lock_path(repo_root)
    return load_lockfiles([public, private]), public, private


def _load(args) -> Manifest:
    repo_root = _ensure_setup(args)
    return Manifest.load(repo_root, apply_local_overlay=True)


def _profile(args, manifest: Manifest) -> str:
    return manifest.resolve_profile(getattr(args, "profile", None))


def cmd_setup(args) -> int:
    repo_root = _repo_root(args)
    profile = setup.resolve_profile(repo_root, getattr(args, "profile", None))
    setup.ensure(
        repo_root,
        profile,
        force=getattr(args, "force_setup", False) or getattr(args, "force", False),
        update=getattr(args, "update", False),
        only_repo=getattr(args, "repo", None),
        log=log,
    )
    return 0


def cmd_sync(args) -> int:
    manifest = _load(args)
    profile = _profile(args, manifest)
    selected = manifest.profile_ids(profile)
    closure = manifest.closure(selected)

    lock, lock_path, private_lock_path = _lock(args, manifest.repo_root)

    log(f"sync: profile={profile} selected={','.join(selected)}")
    for integ_id in closure:
        integ = manifest.integrations[integ_id]
        entry = sources.ensure_checkout(
            manifest,
            integ,
            lock,
            frozen=getattr(args, "frozen", False),
            update=getattr(args, "update", False),
            log=log,
        )
        lock.integrations[integ_id] = entry

    # Drop entries for integrations that no longer exist in the manifest.
    # The lockfile pins every integration, so syncing one profile must not
    # prune the entries belonging to other profiles.
    for integ_id in list(lock.integrations):
        if integ_id not in manifest.integrations:
            del lock.integrations[integ_id]

    # Never write private pins into the public lockfile.
    public_entries = {}
    private_entries = {}
    for integ_id, entry in lock.integrations.items():
        integ = manifest.integrations.get(integ_id)
        if integ is not None and integ.private:
            private_entries[integ_id] = entry
        else:
            public_entries[integ_id] = entry

    Lockfile(version=lock.version, integrations=public_entries).save(lock_path)
    log(f"sync: wrote {lock_path.relative_to(manifest.repo_root)}")

    if private_entries:
        canonical = setup.canonical_lock_path(manifest.repo_root)
        target = canonical or private_lock_path
        if not target.parent.exists():
            raise SetupError(
                "private integrations are selected but no private checkout is "
                f"available at {target.parent}; run `setup --profile {profile}` first"
            )
        Lockfile(version=lock.version, integrations=private_entries).save(target)
        log(f"sync: wrote {target.relative_to(manifest.repo_root)}")
        # Keep the gitignored mirror in sync with the canonical private lock.
        if canonical is not None:
            Lockfile(version=lock.version, integrations=private_entries).save(
                private_lock_path
            )
    return 0


def cmd_resolve(args) -> int:
    manifest = _load(args)
    profile = _profile(args, manifest)
    plan = gowork.build_plan(manifest, profile)
    log(f"resolve: profile={profile} closure={','.join(plan['closure'])}")
    gowork.write_go_work(manifest, plan["closure"], log)
    gowork.write_imports_gen(manifest, plan["selected"], log)
    gowork.write_plan(manifest, plan, log)
    if plan["tags"]:
        log(f"resolve: build tags: {','.join(plan['tags'])}")
    return 0


def cmd_export(args) -> int:
    manifest = _load(args)
    profile = _profile(args, manifest)
    selected = manifest.profile_ids(profile)
    dist_dir = Path(args.dist_dir) if args.dist_dir else manifest.repo_root / "frontend" / "dist" / "client"
    frontend.export_pages(manifest, selected, dist_dir, check=args.check, log=log)
    return 0


def cmd_prepare(args) -> int:
    rc = cmd_sync(args)
    if rc != 0:
        return rc
    rc = cmd_resolve(args)
    if rc != 0:
        return rc
    rc = cmd_frontend(args)
    if rc != 0:
        return rc
    if not getattr(args, "skip_cross_context", False) and os.environ.get("OPENCHAT_SKIP_CROSS_CONTEXT") != "1":
        try:
            cmd_cross_context(args)
        except cross_context.CrossContextError as exc:
            log(f"cross-context: warning: {exc}")
    return 0


def cmd_cross_context(args) -> int:
    manifest = _load(args)
    profile = _profile(args, manifest)
    plan = gowork.build_plan(manifest, profile)
    config = getattr(args, "config", None)
    explicit = Path(config).resolve() if config else None
    try:
        cross_context.init_cross_context(
            manifest,
            plan["closure"],
            repo_root=manifest.repo_root,
            explicit_config=explicit,
            log=log,
        )
    except cross_context.CrossContextError as exc:
        log(f"cross-context: error: {exc}")
        return 2
    return 0


def cmd_frontend(args) -> int:
    manifest = _load(args)
    profile = _profile(args, manifest)
    selected = manifest.profile_ids(profile)
    frontend.link(manifest, selected, log)
    return 0


def cmd_check(args) -> int:
    manifest = _load(args)
    profile = _profile(args, manifest)
    plan = gowork.build_plan(manifest, profile)

    lock, lock_path, private_lock_path = _lock(args, manifest.repo_root)
    problems: List[str] = []
    for integ_id in plan["closure"]:
        integ = manifest.integrations[integ_id]
        path = manifest.path_for(integ)
        if not (path / "go.mod").exists():
            problems.append(f"{integ_id}: not materialized at {path}")
            continue
        entry = lock.integrations.get(integ_id)
        if entry is None:
            problems.append(f"{integ_id}: missing lock entry")
            continue
        current = sources._rev_parse(path)
        if current and entry.commit and current != entry.commit:
            problems.append(
                f"{integ_id}: checkout {current[:12]} != lock {entry.commit[:12]}"
            )

    gowork_path = manifest.repo_root / "backend" / gowork.GOWORK_REL
    if not gowork_path.exists():
        problems.append(f"missing {gowork_path.relative_to(manifest.repo_root)} (run resolve)")

    dist_dir = manifest.repo_root / "frontend" / "dist" / "client"
    if dist_dir.exists():
        try:
            frontend.export_pages(manifest, plan["selected"], dist_dir, check=True, log=log)
        except frontend.ExportError as exc:
            problems.append(str(exc))

    if problems:
        for problem in problems:
            log(f"check: FAIL {problem}")
        return 1
    log(f"check: OK profile={profile}")
    return 0


def cmd_list(args) -> int:
    manifest = _load(args)
    profile = _profile(args, manifest)
    selected = manifest.profile_ids(profile)
    closure = set(manifest.closure(selected))
    for integ_id, integ in manifest.integrations.items():
        marker = "*" if integ_id in selected else ("." if integ_id in closure else " ")
        front = integ.frontend.name if integ.frontend else "-"
        print(f"{marker} {integ_id:20s} {integ.module:55s} frontend={front}")
    return 0


def cmd_dev(args) -> int:
    manifest = _load(args)
    if args.integration not in manifest.integrations:
        raise ManifestError(f"unknown integration {args.integration!r}")
    target = Path(args.path).resolve()
    if not (target / "go.mod").exists():
        raise ManifestError(f"{target} is not a Go module (missing go.mod)")

    overlay_path = manifest.repo_root / LOCAL_OVERLAY_NAME
    overlay = {"overrides": {}}
    if overlay_path.exists():
        import yaml

        overlay = yaml.safe_load(overlay_path.read_text(encoding="utf-8")) or {"overrides": {}}
        overlay.setdefault("overrides", {})
    overlay["overrides"][args.integration] = {"source": "local", "path": str(target)}
    import yaml

    overlay_path.write_text(yaml.safe_dump(overlay, sort_keys=False), encoding="utf-8")
    log(f"dev: {args.integration} -> {target} (written to {overlay_path.name})")
    return cmd_prepare(args)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="openchat_integrations")
    parser.add_argument("--repo-root", help="repository root (defaults to nearest ancestor with integrations.yaml)")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p):
        p.add_argument("--profile", help="integration profile (defaults to INTEGRATION_PROFILE or manifest default)")
        p.add_argument("--repo-root", help=argparse.SUPPRESS)
        p.add_argument(
            "--no-setup",
            action="store_true",
            help="skip the automatic profile setup (repos/symlinks)",
        )

    for name in ("sync", "prepare"):
        p = sub.add_parser(name, help="materialize integration checkouts")
        add_common(p)
        p.add_argument("--frozen", action="store_true", help="use integrations.lock.json commits")
        p.add_argument("--update", action="store_true", help="update existing checkouts to ref")
        if name == "prepare":
            p.add_argument("--force-setup", action="store_true", help="re-run the profile setup")
            p.add_argument("--skip-cross-context", action="store_true", help="skip cross-context context initialization")

    p = sub.add_parser("setup", help="materialize the profile's repos and symlinks")
    add_common(p)
    p.add_argument("--update", action="store_true", help="update existing checkouts to ref")
    p.add_argument("--force-setup", action="store_true", help="re-run even if the marker matches")
    p.add_argument("--repo", help="materialize a single setup repo by id (e.g. llm_coding_agents)")
    p.add_argument("--force", action="store_true", help=argparse.SUPPRESS)

    p = sub.add_parser("resolve", help="generate go.work, imports_gen.go and the effective plan")
    add_common(p)

    p = sub.add_parser("frontend", help="link integration frontend packages into the aggregator")
    add_common(p)

    p = sub.add_parser("export", help="export prerendered integration pages")
    add_common(p)
    p.add_argument("--check", action="store_true", help="verify sources without copying")
    p.add_argument("--dist-dir", help="frontend dist/client directory")

    p = sub.add_parser("check", help="validate lockfile, checkouts and frontend pages")
    add_common(p)

    p = sub.add_parser("list", help="list integrations for a profile")
    add_common(p)

    p = sub.add_parser("cross-context", help="initialize AGENTS.md / CLAUDE.md / DEVELOPMENT.md context files")
    add_common(p)
    p.add_argument("--config", help="optional open-chat config document with bootstrap.cross_context.sources")

    p = sub.add_parser("dev", help="point an integration at a local checkout and prepare")
    add_common(p)
    p.add_argument("--integration", required=True)
    p.add_argument("--path", required=True)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    credentials.configure(log)
    handlers = {
        "setup": cmd_setup,
        "sync": cmd_sync,
        "prepare": cmd_prepare,
        "resolve": cmd_resolve,
        "frontend": cmd_frontend,
        "export": cmd_export,
        "check": cmd_check,
        "list": cmd_list,
        "cross-context": cmd_cross_context,
        "dev": cmd_dev,
    }
    try:
        return handlers[args.command](args)
    except (ManifestError, SourceError, SetupError, gowork.ResolveError, frontend.ExportError) as exc:
        log(f"error: {exc}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
