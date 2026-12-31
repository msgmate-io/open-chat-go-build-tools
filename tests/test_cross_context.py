"""Tests for automatic cross-context development documentation initialization."""

from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO_ROOT))

from openchat_integrations import cross_context
from openchat_integrations.manifest import Manifest


def _repo(tmp_path: pathlib.Path, integrations: list[str], profiles: dict[str, list[str]]) -> pathlib.Path:
    root = tmp_path / "repo"
    (root / "backend").mkdir(parents=True)
    (root / "development").mkdir(parents=True)
    (root / "development/README.md").write_text("# Core guide\n\nBase context.\n", encoding="utf-8")
    manifest_lines = [
        "version: 1",
        "default_profile: core-only",
        "profiles:",
    ]
    for name, ids in profiles.items():
        if not ids:
            manifest_lines.append(f"  {name}: []")
            continue
        manifest_lines.append(f"  {name}:")
        for integ in ids:
            manifest_lines.append(f"    - {integ}")
    manifest_lines.append("integrations:")
    for integ in integrations:
        rel = f"clients/integrations/{integ}_integration"
        manifest_lines += [
            f"  {integ}:",
            f"    module: example/{integ}",
            f"    import: example/{integ}",
            f"    source: local",
            f"    path: {rel}",
            "    private: false",
        ]
        (root / rel).mkdir(parents=True, exist_ok=True)
        (root / rel / "DEVELOPMENT.md").write_text(f"# {integ} integration\n", encoding="utf-8")
    (root / "integrations.yaml").write_text("\n".join(manifest_lines) + "\n", encoding="utf-8")
    return root


class CrossContextTests(unittest.TestCase):
    def test_init_populates_profile_specific_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = _repo(pathlib.Path(tmp), ["alpha", "beta"], {"core-only": [], "with-alpha": ["alpha"], "with-both": ["alpha", "beta"]})
            manifest = Manifest.load(root)
            result = cross_context.init_cross_context(manifest, ["alpha"], log=lambda _m: None)
            self.assertIn("AGENTS.md", result.changed)
            self.assertIn("CLAUDE.md", result.changed)
            agents = (root / "AGENTS.md").read_text(encoding="utf-8")
            development = (root / "DEVELOPMENT.md").read_text(encoding="utf-8")
            self.assertIn("Base context.", agents)
            self.assertIn("# alpha integration", agents)
            self.assertIn("# alpha integration", development)
            self.assertNotIn("# beta integration", agents)
            self.assertNotIn("# beta integration", development)
            second = cross_context.init_cross_context(manifest, ["alpha"], log=lambda _m: None)
            self.assertEqual(second.changed, [])
            self.assertEqual((root / "AGENTS.md").read_text(encoding="utf-8").count("# alpha integration"), 1)
            both = cross_context.init_cross_context(manifest, ["alpha", "beta"], log=lambda _m: None)
            self.assertTrue("DEVELOPMENT.md" in both.changed or "AGENTS.md" in both.changed)
            agents_both = (root / "AGENTS.md").read_text(encoding="utf-8")
            dev_both = (root / "DEVELOPMENT.md").read_text(encoding="utf-8")
            self.assertIn("# alpha integration", agents_both)
            self.assertIn("# beta integration", agents_both)
            self.assertIn("# alpha integration", dev_both)
            self.assertIn("# beta integration", dev_both)

    def test_core_only_profile_creates_agent_context_from_base(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = _repo(pathlib.Path(tmp), ["alpha"], {"core-only": [], "with-alpha": ["alpha"]})
            manifest = Manifest.load(root)
            cross_context.init_cross_context(manifest, [], log=lambda _m: None)
            agents = (root / "AGENTS.md").read_text(encoding="utf-8")
            claude = (root / "CLAUDE.md").read_text(encoding="utf-8")
            self.assertIn("Base context.", agents)
            self.assertIn("Base context.", claude)
            self.assertNotIn("# alpha integration", agents)
            self.assertEqual((root / "DEVELOPMENT.md").read_text(encoding="utf-8"), "<!-- cross-context:begin source=development/README.md -->\n# Core guide\n\nBase context.\n<!-- cross-context:end source=development/README.md -->\n")

    def test_switch_profile_prunes_stale_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = _repo(
                pathlib.Path(tmp),
                ["alpha", "beta"],
                {"with-alpha": ["alpha"], "with-both": ["alpha", "beta"]},
            )
            (root / "AGENTS.md").write_text("PERSONAL CONTEXT\n", encoding="utf-8")
            manifest = Manifest.load(root)
            cross_context.init_cross_context(manifest, ["alpha", "beta"], log=lambda _m: None)
            for name in ("AGENTS.md", "CLAUDE.md", "DEVELOPMENT.md"):
                content = (root / name).read_text(encoding="utf-8")
                self.assertIn("# beta integration", content)
            result = cross_context.init_cross_context(manifest, ["alpha"], log=lambda _m: None)
            self.assertIn("AGENTS.md", result.changed)
            self.assertIn("CLAUDE.md", result.changed)
            for name in ("AGENTS.md", "CLAUDE.md", "DEVELOPMENT.md"):
                content = (root / name).read_text(encoding="utf-8")
                self.assertNotIn("# beta integration", content)
                self.assertNotIn("beta_integration/DEVELOPMENT.md", content)
                self.assertIn("Base context.", content)
                self.assertIn("# alpha integration", content)
                self.assertNotIn("\n\n\n", content)
            self.assertTrue((root / "AGENTS.md").read_text(encoding="utf-8").startswith("PERSONAL CONTEXT\n"))
            second = cross_context.init_cross_context(manifest, ["alpha"], log=lambda _m: None)
            self.assertEqual(second.changed, [])

    def test_missing_integration_development_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = _repo(pathlib.Path(tmp), ["alpha"], {"core-only": ["alpha"]})
            (root / "clients/integrations/alpha_integration/DEVELOPMENT.md").unlink()
            manifest = Manifest.load(root)
            result = cross_context.init_cross_context(manifest, ["alpha"], log=lambda _m: None)
            self.assertIn("AGENTS.md", result.changed)
            self.assertNotIn("# alpha integration", (root / "AGENTS.md").read_text(encoding="utf-8"))

    def test_explicit_config_sources_and_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = _repo(pathlib.Path(tmp), ["alpha"], {"core-only": ["alpha"]})
            (root / "EXTRA.md").write_text("Extra context\n", encoding="utf-8")
            (root / "open-chat.yaml").write_text(
                """bootstrap:
  cross_context:
    sources:
      - source: "./EXTRA.md"
        mode: "append"
        dest:
          - "./AGENTS.md"
""",
                encoding="utf-8",
            )
            manifest = Manifest.load(root)
            cross_context.init_cross_context(manifest, ["alpha"], log=lambda _m: None)
            content = (root / "AGENTS.md").read_text(encoding="utf-8")
            self.assertIn("Base context.", content)
            self.assertIn("Extra context", content)
            self.assertIn("# alpha integration", content)

    def test_escape_and_missing_sources_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = _repo(pathlib.Path(tmp), ["alpha"], {"core-only": ["alpha"]})
            manifest = Manifest.load(root)
            _ = manifest
            with self.assertRaises(cross_context.CrossContextError):
                cross_context._resolve_within_root(root, "../outside.md")
            with self.assertRaises(cross_context.CrossContextError):
                cross_context._expand_source(root, "./missing.md")


if __name__ == "__main__":
    unittest.main()
