"""The developer helper scripts live in build-tools and are exposed via the CLI."""

from __future__ import annotations

import pathlib
import subprocess
import sys
import unittest

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO_ROOT))

from openchat_integrations import cli  # noqa: E402


class DevScriptsTests(unittest.TestCase):
    def test_all_moved_scripts_are_bundled(self) -> None:
        script_dir = _REPO_ROOT / "openchat_integrations" / "devscripts"
        expected = {
            "build_static_frontend.sh",
            "fix_dev_permissions.sh",
            "bump_backend_version.sh",
            "commit_and_push_subrepos.sh",
            "refresh_docs_snapshots.py",
            "update_oc_go_client_base.py",
            "update_oc_python_client_base.py",
            "update_python_client_docs.py",
        }
        for name in expected:
            self.assertTrue((script_dir / name).is_file(), f"missing bundled script {name}")

    def test_cli_exposes_the_moved_commands(self) -> None:
        parser = cli.build_parser()
        help_text = parser.format_help()
        for command in (
            "build-static-frontend",
            "fix-dev-permissions",
            "bump-backend-version",
            "commit-and-push-subrepos",
            "refresh-docs-snapshots",
            "update-go-client",
            "update-python-client",
            "update-python-client-docs",
        ):
            self.assertIn(command, help_text)

    def test_bump_backend_version_command_updates_version_file(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "integrations.yaml").write_text("version: 1\n", encoding="utf-8")
            version_file = root / "backend" / "api" / "metrics" / "handler.go"
            version_file.parent.mkdir(parents=True)
            version_file.write_text('package metrics\nvar VERSION = "1.2.3"\n', encoding="utf-8")
            rc = cli.main(["bump-backend-version", "--repo-root", str(root)])
            self.assertEqual(rc, 0)
            self.assertIn('var VERSION = "1.2.4"', version_file.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
