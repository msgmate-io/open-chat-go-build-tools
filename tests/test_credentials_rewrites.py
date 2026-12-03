"""Unit tests for the Forgejo/GitHub credential rewrite neutralisation (ci#1207).

The regression these pin down: `actions/checkout` installs its submodule
credential rewrite as an **SSH** target

    url.git@git.msgmate.io:.insteadOf = https://git.msgmate.io/

git applies the *first* matching `insteadOf` rule, so if that unauthenticated
SSH rewrite survives, every private clone is forced onto SSH. The CI runner has
no forwarded key for git.msgmate.io, so Forgejo answers

    remote: User permission denied
    fatal: ... The requested URL returned error: 403

Neutralisation therefore has to recognise the host in **every** shape checkout
can write it (https, https with trailing slash, scp-style, ssh URL), not only
the bare https prefix.
"""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys

import pytest

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO_ROOT))

from openchat_integrations import credentials  # noqa: E402

HOST = "https://git.msgmate.io"


def _git_env(home: pathlib.Path) -> dict:
    """Environment for the probe git calls: real PATH, scratch global config."""
    env = dict(os.environ)
    env["HOME"] = str(home)
    # Pin the global scope explicitly so the probe never reads or writes the
    # developer's real ~/.gitconfig.
    env["GIT_CONFIG_GLOBAL"] = str(home / ".gitconfig")
    for key in list(env):
        if key.startswith("GIT_CONFIG_"):
            env.pop(key)
    env["GIT_CONFIG_GLOBAL"] = str(home / ".gitconfig")
    return env


@pytest.mark.parametrize(
    "value",
    [
        "https://git.msgmate.io",
        "https://git.msgmate.io/",
        "git@git.msgmate.io:",
        "git@git.msgmate.io:open-chat/",
        "ssh://git@git.msgmate.io/",
    ],
)
def test_matches_every_checkout_host_shape(value: str) -> None:
    assert credentials._rewrite_targets_host(value, HOST) is True


@pytest.mark.parametrize(
    "value",
    [
        "https://github.com",
        "https://github.com/",
        "git@github.com:",
        "https://example.com/git.msgmate.io",
    ],
)
def test_does_not_match_other_hosts(value: str) -> None:
    assert credentials._rewrite_targets_host(value, HOST) is False


def _git_config(home: pathlib.Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "config", "--global", *args],
        capture_output=True,
        text=True,
        check=False,
        env=_git_env(home),
    )


def _rewrite_keys(home: pathlib.Path) -> list[str]:
    """The `url.<base>` keys currently installed in the scratch global config.

    ``git config --get-regexp`` prints ``<key> <value>``; the *key* is the URL
    the rewrite redirects to and the value is the replaced prefix, which is the
    same for every rule. Assertions therefore inspect the keys.
    """
    listed = subprocess.run(
        ["git", "config", "--global", "--get-regexp", r"^url\..*\.insteadof$"],
        capture_output=True,
        text=True,
        check=False,
        env=_git_env(home),
    )
    keys = []
    for line in (listed.stdout or "").splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2:
            keys.append(parts[0])
    return keys


def test_neutralize_drops_checkout_ssh_rewrite(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Isolate the global scope *first*: `_neutralize_rewrites` shells out to
    # `git config --global`, which resolves the global file from $HOME /
    # GIT_CONFIG_GLOBAL in the ambient environment.
    for key in list(os.environ):
        if key.startswith("GIT_CONFIG_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / ".gitconfig"))

    # Reproduce what actions/checkout leaves in the global config.
    _git_config(tmp_path, "--add", "url.git@git.msgmate.io:.insteadOf", HOST + "/")
    _git_config(
        tmp_path,
        "--add",
        "url.https://oauth2:GOOD@git.msgmate.io/.insteadOf",
        HOST + "/",
    )

    credentials._neutralize_rewrites([HOST], log=lambda *_: None)

    keys = _rewrite_keys(tmp_path)
    assert "url.git@git.msgmate.io:.insteadof" not in keys, (
        "the unauthenticated checkout SSH rewrite must be removed so it cannot "
        "win git's first-match rule and force private clones onto SSH"
    )
    assert any("oauth2:good@" in k.lower() and "git.msgmate.io" in k for k in keys), (
        "a credential-bearing https rewrite must be preserved; removing it would "
        "fall the clone back through to the unauthenticated rules"
    )
