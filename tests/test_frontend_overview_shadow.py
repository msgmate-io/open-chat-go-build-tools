"""Unit tests for the generic integration overview shadowing guard.

A root ``frontend/pages/+Page.tsx`` mounted at ``/integrations/<name>/`` (the
default mount) shadows the aggregator's shared IntegrationOverviewView route.
The build tooling warns when it links such an integration so the regression
(ci#1684) is visible at build time instead of silently replacing the overview.
"""

from __future__ import annotations

import pathlib
import sys

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO_ROOT))

from openchat_integrations import frontend
from openchat_integrations.manifest import FrontendMount


def _layout(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    frontend_root = tmp_path / "aggregator" / "frontend"
    (frontend_root / "pages" / "integrations").mkdir(parents=True)
    src = tmp_path / "integration" / "frontend" / "pages"
    src.mkdir(parents=True)
    return src, frontend_root


def test_warns_when_integration_ships_root_page(tmp_path: pathlib.Path) -> None:
    src, frontend_root = _layout(tmp_path)
    (src / "+Page.tsx").write_text("export default function Page() { return null; }\n")

    messages: list[str] = []
    frontend._warn_on_generic_overview_shadow(
        "tui", FrontendMount("pages", "integrations/tui"), src, frontend_root, messages.append
    )

    assert len(messages) == 1
    assert "integration tui ships root page(s) +Page.tsx" in messages[0]
    assert "shadows the aggregator's generic integration overview" in messages[0]
    assert "/integrations/tui/" in messages[0]


def test_no_warning_for_subpages_only(tmp_path: pathlib.Path) -> None:
    src, frontend_root = _layout(tmp_path)
    (src / "sessions").mkdir()
    (src / "sessions" / "+Page.tsx").write_text("export default function Page() { return null; }\n")

    messages: list[str] = []
    frontend._warn_on_generic_overview_shadow(
        "tui", FrontendMount("pages", "integrations/tui"), src, frontend_root, messages.append
    )

    assert messages == []


def test_no_warning_for_non_integration_mount(tmp_path: pathlib.Path) -> None:
    src, frontend_root = _layout(tmp_path)
    (src / "+Page.tsx").write_text("export default function Page() { return null; }\n")

    messages: list[str] = []
    frontend._warn_on_generic_overview_shadow(
        "account_management",
        FrontendMount("pages", "sign-up"),
        src,
        frontend_root,
        messages.append,
    )

    assert messages == []
