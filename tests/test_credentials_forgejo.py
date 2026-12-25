"""Unit tests for the Forgejo-only git credential setup (ci#1892).

The git ``url.*.insteadOf`` injection/neutralisation and the GitHub token
discovery were removed with the module-path refactor: every module now declares
a ``git.msgmate.io/<org>/<repo>`` module path that matches its repository, so git
only needs credentials for that single host. These tests pin the replacement:

* a credential helper scoped to ``https://git.msgmate.io`` (never a rewrite),
* no ``insteadOf`` key injected at all, and no token inside a git config value,
* ``GOPRIVATE``/``GONOSUMDB`` naming ``git.msgmate.io`` for the Go toolchain,
* the removed helpers stay removed.

stdlib-only (``unittest``) so it runs without pytest::

    python3 -m unittest discover -s tests -t .
"""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO_ROOT))

from openchat_integrations import credentials  # noqa: E402

HOST = "git.msgmate.io"

_ENV = (
    "FORGEJO_TOKEN",
    "OPEN_CHAT_FORGEJO_POST_TOKEN",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "FORGEJO_TOKEN_FILE",
    "GIT_SSH_COMMAND",
    "GOPRIVATE",
    "GONOSUMDB",
    "GONOSUMCHECK",
    "OPENCHAT_HOST_HOME",
    "SSH_AUTH_SOCK",
    "HOME",
) + tuple(
    f"GIT_CONFIG_{kind}_{index}"
    for index in range(4)
    for kind in ("KEY", "VALUE")
)


def _injected() -> dict:
    """The git config entries configure() injected through GIT_CONFIG_*."""
    try:
        count = int(os.environ.get("GIT_CONFIG_COUNT", "0"))
    except ValueError:
        count = 0
    return {
        os.environ[f"GIT_CONFIG_KEY_{index}"]: os.environ[
            f"GIT_CONFIG_VALUE_{index}"
        ]
        for index in range(count)
    }


class ConfigureTest(unittest.TestCase):
    def setUp(self) -> None:
        self._saved = {name: os.environ.get(name) for name in _ENV}
        for name in _ENV:
            os.environ.pop(name, None)
        os.environ["GIT_CONFIG_COUNT"] = "0"
        self._home = pathlib.Path(tempfile.mkdtemp(prefix="openchat-cred-test-"))
        os.environ["OPENCHAT_HOST_HOME"] = str(self._home)
        os.environ["HOME"] = str(self._home)

    def tearDown(self) -> None:
        for name, value in self._saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        shutil.rmtree(self._home, ignore_errors=True)

    def test_forgejo_token_installs_a_credential_helper_not_a_rewrite(self) -> None:
        os.environ["FORGEJO_TOKEN"] = "forgejo-token"
        self.assertTrue(credentials.configure(lambda _msg: None))

        injected = _injected()
        self.assertEqual(list(injected), [f"credential.https://{HOST}.helper"])
        self.assertTrue(injected[f"credential.https://{HOST}.helper"].startswith("!"))
        self.assertNotIn("insteadof", " ".join(injected).lower())
        self.assertNotIn("forgejo-token", " ".join(injected.values()))

    def test_github_tokens_are_not_discovered_any_more(self) -> None:
        os.environ["GITHUB_TOKEN"] = "gh-token"
        os.environ["GH_TOKEN"] = "gh-token"
        self.assertFalse(credentials.configure(lambda _msg: None))
        self.assertEqual(_injected(), {})
        self.assertNotIn("github.com", os.environ.get("GOPRIVATE", ""))

    def test_credential_store_lookup_is_forgejo_only(self) -> None:
        store = self._home / ".git-credentials"
        store.write_text(
            "https://x-access-token:gh-token@github.com\n", encoding="utf-8"
        )
        self.assertIsNone(credentials._token_from_credentials(self._home))
        store.write_text(f"https://oauth2:forgejo-token@{HOST}\n", encoding="utf-8")
        self.assertEqual(
            credentials._token_from_credentials(self._home), "forgejo-token"
        )

    def test_go_private_names_the_private_host(self) -> None:
        os.environ["FORGEJO_TOKEN"] = "forgejo-token"
        os.environ["GOPRIVATE"] = "example.com/private"
        credentials.configure(lambda _msg: None)
        entries = os.environ["GOPRIVATE"].split(",")
        self.assertEqual(entries[0], HOST)
        self.assertIn("example.com/private", entries)
        self.assertIn(HOST, os.environ["GONOSUMDB"].split(","))

    def test_ssh_agent_fallback_never_rewrites_hosts(self) -> None:
        credentials._ssh_agent_available = lambda: True  # type: ignore[assignment]
        try:
            self.assertTrue(credentials.configure(lambda _msg: None))
        finally:
            del credentials._ssh_agent_available  # type: ignore[attr-defined]
        self.assertEqual(_injected(), {})

    def test_configure_returns_a_bool(self) -> None:
        self.assertIs(credentials.configure(lambda _msg: None), False)
        os.environ["FORGEJO_TOKEN"] = "forgejo-token"
        self.assertIs(credentials.configure(lambda _msg: None), True)


class NoRewriteShimTest(unittest.TestCase):
    def test_removed_helpers_stay_removed(self) -> None:
        for name in (
            "_inject_rewrites",
            "_neutralize_rewrites",
            "_rewrite_targets_host",
            "_forgejo_rewrite",
            "_github_rewrite",
            "_token_from_env",
            "_token_from_gh_config",
        ):
            self.assertFalse(
                hasattr(credentials, name), f"ci#1892 removed credentials.{name}"
            )


class CredentialHelperScriptTest(unittest.TestCase):
    def test_helper_answers_only_for_the_forgejo_host(self) -> None:
        if shutil.which("sh") is None:
            self.skipTest("sh not installed")
        directory = pathlib.Path(tempfile.mkdtemp(prefix="openchat-cred-helper-"))
        try:
            token_file = directory / "token"
            token_file.write_text("forgejo-token", encoding="utf-8")
            helper = credentials._write_helper_script(directory)
            env = dict(os.environ, FORGEJO_TOKEN_FILE=str(token_file))

            def ask(host: str) -> str:
                return subprocess.run(
                    [str(helper), "get"],
                    input=f"protocol=https\nhost={host}\n\n",
                    capture_output=True,
                    text=True,
                    check=False,
                    env=env,
                ).stdout

            self.assertIn("password=forgejo-token", ask(HOST))
            self.assertEqual(ask("github.com"), "")
        finally:
            shutil.rmtree(directory, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
