"""Unit tests for the `frontend/node_modules` aggregator anchor (ci#1664).

The regression these pin down: `_anchor_node_modules` used to call
`symlink_to` unconditionally on a path that was already a symlink. Pointing at
a *different* target (a stale anchor or a symlink tracked inside an integration
repository) made `symlink_to` raise `FileExistsError`, and the `except OSError`
handler then raised `NameError` because it referenced a `log` name that was not
in scope. That aborted every full-profile release build.
"""

from __future__ import annotations

import os
import pathlib
import sys
import warnings

import pytest

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO_ROOT))

from openchat_integrations import frontend


def _make_layout(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    """Return (integration checkout dir, aggregator frontend root)."""
    frontend_root = tmp_path / "aggregator" / "frontend"
    (frontend_root / "node_modules").mkdir(parents=True)
    src = tmp_path / "integration" / "frontend"
    src.mkdir(parents=True)
    return src, frontend_root


def test_replaces_symlink_with_a_different_target(tmp_path: pathlib.Path) -> None:
    src, frontend_root = _make_layout(tmp_path)
    node_modules = src / "node_modules"
    # A stale/foreign symlink, e.g. a tracked one inside an integration repo.
    stale = tmp_path / "elsewhere" / "node_modules"
    stale.mkdir(parents=True)
    os.symlink(stale, node_modules)
    assert node_modules.is_symlink()

    messages: list[str] = []
    frontend._anchor_node_modules(src, frontend_root, messages.append)

    assert messages == []
    assert node_modules.is_symlink()
    expected = pathlib.Path(
        os.path.relpath(frontend_root / "node_modules", start=src)
    )
    assert node_modules.readlink() == expected
    # The anchor has to resolve into the aggregator tree.
    assert node_modules.resolve() == (frontend_root / "node_modules").resolve()


def test_matching_symlink_is_left_untouched(tmp_path: pathlib.Path) -> None:
    src, frontend_root = _make_layout(tmp_path)
    node_modules = src / "node_modules"
    rel = os.path.relpath(frontend_root / "node_modules", start=src)
    os.symlink(rel, node_modules)
    before = node_modules.lstat()

    frontend._anchor_node_modules(src, frontend_root, lambda _msg: None)

    after = node_modules.lstat()
    assert node_modules.readlink() == pathlib.Path(rel)
    # Idempotent: the link is not recreated.
    assert (before.st_ino, before.st_mtime_ns) == (after.st_ino, after.st_mtime_ns)


def test_real_node_modules_directory_wins(tmp_path: pathlib.Path) -> None:
    src, frontend_root = _make_layout(tmp_path)
    node_modules = src / "node_modules"
    node_modules.mkdir()
    (node_modules / "marker").write_text("local", encoding="utf-8")

    frontend._anchor_node_modules(src, frontend_root, lambda _msg: None)

    assert not node_modules.is_symlink()
    assert (node_modules / "marker").read_text(encoding="utf-8") == "local"


def test_creates_the_anchor_when_absent(tmp_path: pathlib.Path) -> None:
    src, frontend_root = _make_layout(tmp_path)

    frontend._anchor_node_modules(src, frontend_root, lambda _msg: None)

    node_modules = src / "node_modules"
    assert node_modules.is_symlink()
    assert node_modules.resolve() == (frontend_root / "node_modules").resolve()


def test_failure_without_a_logger_does_not_raise(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing anchor must warn, never raise `NameError` for a missing logger."""
    src, frontend_root = _make_layout(tmp_path)

    def boom(self: pathlib.Path, target: object, *args: object, **kwargs: object) -> None:
        raise OSError("symlink not supported here")

    monkeypatch.setattr(pathlib.Path, "symlink_to", boom)

    with pytest.warns(UserWarning, match="could not create node_modules anchor"):
        frontend._anchor_node_modules(src, frontend_root)

    assert not src.joinpath("node_modules").exists()


def test_unlink_failure_without_a_logger_does_not_raise(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing unlink of a mismatched symlink warns through `warnings`."""
    src, frontend_root = _make_layout(tmp_path)
    node_modules = src / "node_modules"
    os.symlink(tmp_path / "stale-target", node_modules)

    def boom(self: pathlib.Path, *args: object, **kwargs: object) -> None:
        raise OSError("permission denied")

    monkeypatch.setattr(pathlib.Path, "unlink", boom)

    with pytest.warns(UserWarning, match="could not replace node_modules anchor"):
        frontend._anchor_node_modules(src, frontend_root)

    # The mismatched link survives, but the build continues instead of aborting.
    assert node_modules.is_symlink()


def test_no_warning_escalation_when_logger_is_provided(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src, frontend_root = _make_layout(tmp_path)
    node_modules = src / "node_modules"
    os.symlink(tmp_path / "stale-target", node_modules)

    def boom(self: pathlib.Path, *args: object, **kwargs: object) -> None:
        raise OSError("permission denied")

    monkeypatch.setattr(pathlib.Path, "unlink", boom)

    messages: list[str] = []
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        frontend._anchor_node_modules(src, frontend_root, messages.append)

    assert len(messages) == 1
    assert "could not replace node_modules anchor" in messages[0]
