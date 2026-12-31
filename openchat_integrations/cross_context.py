"""Cross-context development documentation initialization.

Integrations register a ``DEVELOPMENT.md`` in their own repository. The Go
``cross_context`` integration exposes ``open-chat cross-context init`` which
reads ``bootstrap.cross_context.sources`` (including the per-integration
``ExtendDefaultConfig`` defaults) and writes the configured destination files.

The integration manager runs the same operation during profile preparation so
a freshly prepared development workspace already has the base ``DEVELOPMENT.md``
context and the ``DEVELOPMENT.md`` of every integration in the build closure
populated into ``AGENTS.md``, ``CLAUDE.md`` and the workspace
``DEVELOPMENT.md`` (when the build includes the cross-context integration).
The Python implementation mirrors the Go managed-block format and is
idempotent, so running it again after the first ``open-chat`` build is a
no-op.
"""

from __future__ import annotations

import fnmatch
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .manifest import Manifest, _ensure_yaml

yaml = _ensure_yaml()

BEGIN_PREFIX = "<!-- cross-context:begin source="
END_PREFIX = "<!-- cross-context:end source="

DEFAULT_DESTINATIONS = ("./DEVELOPMENT.md", "./AGENTS.md", "./CLAUDE.md")


class CrossContextError(RuntimeError):
    pass


@dataclass
class SourceEntry:
    source: str
    mode: str = "append"
    dest: List[str] = field(default_factory=list)


@dataclass
class InitResult:
    changed: List[str] = field(default_factory=list)
    unchanged: List[str] = field(default_factory=list)
    sources: int = 0


def _normal_rel(repo_root: Path, path: Path) -> str:
    return path.resolve().relative_to(repo_root.resolve()).as_posix()


def _strip_managed_blocks(content: str) -> str:
    normalized = content.replace("\r\n", "\n")
    out: List[str] = []
    while True:
        start = normalized.find(BEGIN_PREFIX)
        if start < 0:
            out.append(normalized)
            break
        out.append(normalized[:start])
        line_end = normalized.find("-->", start)
        if line_end < 0:
            out.append(normalized[start:])
            break
        source_attr = normalized[start + len(BEGIN_PREFIX) : line_end].strip()
        marker_end = line_end + len("-->")
        end_marker = END_PREFIX + source_attr + " -->"
        end_idx = normalized.find(end_marker, marker_end)
        if end_idx < 0:
            out.append(normalized[start:])
            break
        after = end_idx + len(end_marker)
        if after < len(normalized) and normalized[after] == "\n":
            after += 1
        if after < len(normalized) and normalized[after] == "\n":
            after += 1
        normalized = normalized[after:]
    return "".join(out)


def _marker_source_key(source_rel: str) -> str:
    return source_rel.replace("-->", "-- >")


def _markers(source_rel: str) -> Tuple[str, str]:
    key = _marker_source_key(source_rel)
    return (
        f"{BEGIN_PREFIX}{key} -->",
        f"{END_PREFIX}{key} -->",
    )


def _prune_stale_managed_blocks(current: str, active: set[str]) -> str:
    """Remove managed blocks whose source is no longer configured.

    Destination files survive profile switches; without pruning, context from
    an integration that left the profile/closure stays forever. Active blocks
    and user-written content keep their order.
    """
    normalized = current.replace("\r\n", "\n")
    out: List[str] = []
    pos = 0
    removed = False
    while True:
        start = normalized.find(BEGIN_PREFIX, pos)
        if start < 0:
            out.append(normalized[pos:])
            break
        line_end = normalized.find("-->", start)
        if line_end < 0:
            out.append(normalized[pos:])
            break
        source_attr = normalized[start + len(BEGIN_PREFIX) : line_end].strip()
        marker_end = line_end + len("-->")
        end_marker = END_PREFIX + source_attr + " -->"
        end_idx = normalized.find(end_marker, marker_end)
        if end_idx < 0:
            out.append(normalized[pos:])
            break
        after = end_idx + len(end_marker)
        if after < len(normalized) and normalized[after] == "\n":
            after += 1
        if source_attr in active:
            out.append(normalized[pos:after])
        else:
            out.append(normalized[pos:start])
            if after < len(normalized) and normalized[after] == "\n":
                after += 1
            removed = True
        pos = after
    result = "".join(out)
    if removed:
        result = result.rstrip("\n")
        if result:
            result += "\n"
    return result


def _apply_block(current: str, source_rel: str, content: str, mode: str) -> str:
    body = content.rstrip("\n") + "\n"
    begin, end = _markers(source_rel)
    block = begin + "\n" + body + end + "\n"
    normalized = current.replace("\r\n", "\n")
    if mode in ("overwrite", "replace"):
        return block
    if mode == "prepend":
        start = normalized.find(begin)
        if start >= 0:
            end_idx = normalized.find(end, start)
            if end_idx >= 0:
                end_pos = end_idx + len(end)
                return block + normalized[:start] + normalized[end_pos:]
        return block if normalized == "" else block + "\n" + normalized
    # append
    start = normalized.find(begin)
    if start >= 0:
        end_idx = normalized.find(end, start)
        if end_idx >= 0:
            end_pos = end_idx + len(end)
            return normalized[:start] + begin + "\n" + body + end + normalized[end_pos:]
    if normalized == "":
        return block
    if not normalized.endswith("\n"):
        normalized += "\n"
    if not normalized.endswith("\n\n"):
        normalized += "\n"
    return normalized + block


def _resolve_within_root(repo_root: Path, rel: str) -> Path:
    cleaned = str(rel).strip()
    if not cleaned:
        raise CrossContextError("cross_context path is empty")
    if os.path.isabs(cleaned):
        raise CrossContextError(f"absolute paths are not allowed: {rel!r}")
    root = repo_root.resolve()
    joined = (root / cleaned).resolve()
    try:
        joined.relative_to(root)
    except ValueError:
        raise CrossContextError(f"path {rel!r} escapes workspace root {root}") from None
    return joined


def _expand_source(repo_root: Path, declared: str) -> List[Tuple[Path, str]]:
    if any(ch in declared for ch in "*?["):
        root = repo_root.resolve()
        pattern = str((root / declared))
        matches = sorted(Path(p) for p in _glob(pattern))
        if not matches:
            raise CrossContextError(f"cross_context source pattern {declared!r} matched no files")
        matched: List[Tuple[Path, str]] = []
        for match in matches:
            matched.append((match, _normal_rel(root, match)))
        return matched
    path = _resolve_within_root(repo_root, declared)
    if not path.is_file():
        raise CrossContextError(f"cross_context source {declared!r} does not exist")
    return [(path, _normal_rel(repo_root, path))]


def _glob(pattern: str) -> List[str]:
    import glob

    return glob.glob(pattern, recursive=True)


def _parse_frontmatter_list(config_path: Path) -> List[SourceEntry]:
    """Read optional explicit bootstrap.cross_context.sources from a config."""
    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # noqa: BLE001
        raise CrossContextError(f"failed reading open-chat config {config_path}: {exc}") from exc
    if not isinstance(raw, dict):
        return []
    bootstrap = raw.get("bootstrap")
    if not isinstance(bootstrap, dict):
        return []
    section = bootstrap.get("cross_context")
    if not isinstance(section, dict):
        return []
    entries: List[SourceEntry] = []
    for item in section.get("sources") or []:
        if not isinstance(item, dict):
            raise CrossContextError("bootstrap.cross_context.sources entries must be mappings")
        source = str(item.get("source", "")).strip()
        if not source:
            raise CrossContextError("bootstrap.cross_context source is required")
        mode = str(item.get("mode") or "append").strip().lower()
        if mode not in ("append", "prepend", "overwrite", "replace"):
            raise CrossContextError(
                f"bootstrap.cross_context source {source!r} has unsupported mode {mode!r}"
            )
        raw_dest = item.get("dest")
        dest = [str(x).strip() for x in (raw_dest if isinstance(raw_dest, list) else [raw_dest]) if str(x).strip()]
        if not dest:
            raise CrossContextError(f"bootstrap.cross_context source {source!r} has no dest")
        entries.append(SourceEntry(source=source, mode=mode, dest=dest))
    return entries


def _default_entries(repo_root: Path, closure: List[str], manifest: Manifest) -> List[SourceEntry]:
    """Mirror the ExtendDefaultConfig declarations of compiled integrations."""
    entries: List[SourceEntry] = []
    base = repo_root / "development" / "README.md"
    if not base.is_file() and (repo_root / "DEVELOPMENT.md").is_file():
        base = repo_root / "DEVELOPMENT.md"
    if base.is_file():
        entries.append(
            SourceEntry(
                source="./" + base.relative_to(repo_root).as_posix(),
                mode="append",
                dest=list(DEFAULT_DESTINATIONS),
            )
        )
    for integ_id in closure:
        integ = manifest.integrations.get(integ_id)
        if integ is None:
            continue
        rel = f"{integ.path.rstrip('/')}/DEVELOPMENT.md"
        if (repo_root / rel).is_file():
            entries.append(
                SourceEntry(
                    source=f"./{rel}",
                    mode="append",
                    dest=list(DEFAULT_DESTINATIONS),
                )
            )
    return entries


def _dedupe_entries(entries: List[SourceEntry]) -> List[SourceEntry]:
    seen = set()
    out: List[SourceEntry] = []
    for entry in entries:
        key = (os.path.normpath(entry.source), entry.mode, tuple(os.path.normpath(d) for d in entry.dest))
        if key in seen:
            continue
        seen.add(key)
        out.append(entry)
    return out


def collect_entries(
    manifest: Manifest,
    closure: List[str],
    repo_root: Optional[Path] = None,
    explicit_config: Optional[Path] = None,
) -> List[SourceEntry]:
    root = (repo_root or manifest.repo_root).resolve()
    entries: List[SourceEntry] = []
    config_path = explicit_config
    if config_path is None:
        for name in ("open-chat.yaml", "open-chat.yml", "open-chat.json", ".open-chat.yaml", ".open-chat.json"):
            candidate = root / name
            if candidate.is_file():
                config_path = candidate
                break
    if config_path is not None and config_path.is_file():
        entries.extend(_parse_frontmatter_list(config_path))
    elif explicit_config is not None:
        raise CrossContextError(f"cross-context config not found: {explicit_config}")
    entries.extend(_default_entries(root, closure, manifest))
    return _dedupe_entries(entries)


def init_cross_context(
    manifest: Manifest,
    closure: List[str],
    *,
    repo_root: Optional[Path] = None,
    explicit_config: Optional[Path] = None,
    log=print,
) -> InitResult:
    root = (repo_root or manifest.repo_root).resolve()
    entries = collect_entries(manifest, closure, root, explicit_config)
    result = InitResult(sources=len(entries))
    if not entries:
        return result

    loaded: List[Tuple[str, str, str, List[str]]] = []
    for entry in entries:
        for path, rel in _expand_source(root, entry.source):
            content = path.read_text(encoding="utf-8")
            loaded.append((rel, _strip_managed_blocks(content), entry.mode, entry.dest))

    active_sources = {_marker_source_key(source_rel) for source_rel, _content, _mode, _dest in loaded}
    changed_seen: Dict[str, bool] = {}
    for source_rel, content, mode, dests in loaded:
        source_path = (root / source_rel).resolve()
        for dest in dests:
            dest_path = _resolve_within_root(root, dest)
            if dest_path == source_path and mode != "overwrite":
                continue
            current = dest_path.read_text(encoding="utf-8") if dest_path.exists() else ""
            next_content = _prune_stale_managed_blocks(
                _apply_block(current, source_rel, content, mode),
                active_sources,
            )
            rel_dest = _normal_rel(root, dest_path)
            if next_content == current:
                if rel_dest not in changed_seen:
                    result.unchanged.append(rel_dest)
                    changed_seen[rel_dest] = False
                continue
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            dest_path.write_text(next_content, encoding="utf-8")
            if not changed_seen.get(rel_dest):
                if rel_dest not in result.changed:
                    result.changed.append(rel_dest)
                changed_seen[rel_dest] = True
            if rel_dest in result.unchanged:
                result.unchanged.remove(rel_dest)
    result.changed.sort()
    result.unchanged.sort()
    if result.changed:
        log(f"cross-context: updated {', '.join(result.changed)}")
    else:
        log("cross-context: context files already up to date")
    return result
