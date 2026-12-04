"""Git credential discovery for private integration repositories.

Local development runs the manager both on the host and inside the one-shot
``integration-sync`` container that the dev compose starts before backend and
frontend. That container has no credentials of its own, so before any private
clone it mirrors what CI does on the runner: make git authenticate with the
token (or forwarded SSH agent) the developer already uses.

Credentials are discovered in this order when the host home is mounted (the dev
compose mounts it read-only at ``/host-home`` via ``OPENCHAT_HOST_HOME``):

1. GitHub: ``GITHUB_TOKEN`` / ``GH_TOKEN`` environment variables, a token in the
   host's ``gh`` config (``~/.config/gh/hosts.yml``), or a token in the host's
   ``.git-credentials`` store.
2. Forgejo (git.msgmate.io): ``OPEN_CHAT_FORGEJO_POST_TOKEN`` /
   ``FORGEJO_TOKEN`` environment variables, or a ``git.msgmate.io`` entry in the
   host's ``.git-credentials`` store.
3. A forwarded SSH agent (``SSH_AUTH_SOCK``) with the host's ``~/.ssh``.

Both hosts may be configured at once: since ci#1207 the development
repositories live on ``git.msgmate.io`` while GitHub stays the mirror/backup
path, so a token for one does not imply the other and the rewrites are
independent.

The rewrites are injected through git's ``GIT_CONFIG_{COUNT,KEY_n,VALUE_n}``
environment variables, which every ``git`` subprocess inherits. Nothing is
written to any ``.gitconfig``, so running the manager on the host never mutates
the developer's git configuration.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Iterable, List, Optional, Tuple


def _host_home() -> Optional[Path]:
    """The mounted host home, or ``None`` when not running in the dev container."""
    override = os.environ.get("OPENCHAT_HOST_HOME")
    if override:
        return Path(override)
    return None


def _token_from_env() -> Optional[str]:
    for name in ("GITHUB_TOKEN", "GH_TOKEN"):
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    return None


def _forgejo_token_from_env() -> Optional[str]:
    """The Forgejo token the open-chat core and its sandboxes already carry."""
    for name in ("OPEN_CHAT_FORGEJO_POST_TOKEN", "FORGEJO_TOKEN"):
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    return None


def _token_from_gh_config(home: Path) -> Optional[str]:
    path = home / ".config" / "gh" / "hosts.yml"
    if not path.exists():
        return None
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in lines:
        match = re.match(r"\s*oauth_token:\s*(\S+)\s*$", line)
        if match:
            return match.group(1)
    return None


def _token_from_credentials(home: Path, host: str = "github.com") -> Optional[str]:
    path = home / ".git-credentials"
    if not path.exists():
        return None
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    pattern = re.compile(
        r"https://[^:/@]+:([^@]+)@" + re.escape(host) + r"/?$"
    )
    for line in lines:
        match = pattern.match(line.strip())
        if match:
            return match.group(1)
    return None


def _ssh_agent_available() -> bool:
    socket = os.environ.get("SSH_AUTH_SOCK")
    if not socket or not Path(socket).exists():
        return False
    if shutil.which("ssh-add") is None:
        return False
    result = subprocess.run(
        ["ssh-add", "-l"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return result.returncode == 0


def _inject_rewrites(rewrites: List[Tuple[str, str]]) -> None:
    """Publish ``(key, value)`` rewrite pairs to every git subprocess.

    git reads ``GIT_CONFIG_COUNT`` entries numbered ``0..COUNT-1``; both hosts
    are configured independently so one token does not shadow the other.

    ``GIT_CONFIG_*`` entries take precedence over the global config, and for
    ``url.<base>.insteadOf`` git uses the FIRST matching rule, so a stray global
    rewrite for the same URL would win over ours. ``neutralize`` therefore
    removes conflicting global rewrites for each host we authenticate, because
    appending is not enough (ci#1207).
    """
    os.environ["GIT_CONFIG_COUNT"] = str(len(rewrites))
    for index, (key, value) in enumerate(rewrites):
        os.environ[f"GIT_CONFIG_KEY_{index}"] = key
        os.environ[f"GIT_CONFIG_VALUE_{index}"] = value


def _rewrite_targets_host(value: str, host: str) -> bool:
    """True when an ``insteadOf`` *value* (a URL prefix) points at ``host``.

    ``actions/checkout`` stores the host in several shapes depending on how it
    authenticated:

      https://git.msgmate.io
      https://git.msgmate.io/
      git@git.msgmate.io:                 (scp-style SSH)
      ssh://git@git.msgmate.io/           (ssh URL)

    Comparing the bare https prefix alone (the old behaviour) missed the SSH
    forms, so checkout's ``url.git@git.msgmate.io:.insteadOf
    https://git.msgmate.io/`` survived, won git's first-match rule and forced
    every private clone onto SSH -- which the runner has no key for, giving
    ``remote: User permission denied`` / ``403`` (ci#1207). Normalise each form
    down to the host before comparing.
    """
    want = host.rstrip("/").lower()
    if want.startswith("https://"):
        want = want[len("https://"):]
    want = want.rstrip("/").lower()

    target = value.strip().lower().rstrip("/")
    if target.startswith("https://"):
        target = target[len("https://"):]
    elif target.startswith("ssh://"):
        target = target[len("ssh://"):]
        # drop any ``user@`` in the authority
        if "@" in target.split("/", 1)[0]:
            target = target.split("@", 1)[1]
    elif "://" not in target:
        # scp-style ``git@host:`` or ``git@host:path``
        head = target.split("/", 1)[0]
        if "@" in head:
            target = target.split("@", 1)[1]
        target = target.split(":", 1)[0]
    return target == want


def _neutralize_rewrites(hosts: Iterable[str], log=print) -> None:
    """Drop global ``url.<anything>.insteadOf <host>`` rules that would win.

    ``actions/checkout`` installs ``url.git@git.msgmate.io:.insteadOf
    https://git.msgmate.io/`` for submodule fetches. git applies the first
    matching rule, so an unauthenticated SSH rewrite silently defeats the token
    rewrite installed here and every private clone fails with ``403`` /
    ``Permission denied (publickey)`` (ci#1207). Removing them makes the
    authenticated rewrite the only candidate.
    """
    for host in hosts:
        want = host.rstrip("/")
        want_header = want[len("https://"):] if want.startswith("https://") else want
        # `actions/checkout` writes its SSH rewrite in TWO scopes: the global
        # config *and*, via `git submodule foreach --local`, the local config of
        # every submodule. Cleaning only `--global` leaves the per-submodule
        # rules in place, and git's first-match rule still resolves
        # `https://git.msgmate.io/...` to `git@git.msgmate.io:` -- so the clone
        # goes over SSH, the runner has no key, and Forgejo answers
        # `remote: User permission denied` / `403` (ci#1207). Sweep both scopes.
        for scope in (["--global"], ["--local"]):
            try:
                listed = subprocess.run(
                    ["git", "config", *scope, "--get-regexp",
                     r"^url\..*\.insteadof$"],
                    capture_output=True, text=True, timeout=20,
                )
            except (OSError, subprocess.SubprocessError):
                continue
            for line in (listed.stdout or "").splitlines():
                parts = line.split(None, 1)
                if len(parts) != 2:
                    continue
                key, value = parts[0], parts[1].strip()
                if not _rewrite_targets_host(value, want):
                    continue
                # Only remove rewrites that redirect to an UNAUTHENTICATED target.
                # An ``url.https://oauth2:<token>@host/`` rule is a correct
                # credential rewrite (possibly left by an earlier step);
                # removing it would delete the very thing we need and the clone
                # then falls through to the unauthenticated rules (ci#1207
                # regression).
                base = key[len("url."):-len(".insteadof")] if key.startswith("url.") else key
                if base.lower().startswith("https://") and "@" in base.split("/", 3)[2]:
                    continue
                # Only drop rewrites that redirect to something other than an
                # https URL carrying a credential; ours is never global.
                subprocess.run(["git", "config", *scope, "--unset-all", key],
                               capture_output=True, timeout=20)
                log(f"credentials: removed {scope[0].lstrip('-')} rewrite {key} -> {value}")

        # actions/checkout also installs, in the GLOBAL config,
        #   http.https://<host>/.extraheader AUTHORIZATION: basic <checkout token>
        # which replays that token as basic auth against Forgejo. Forgejo answers
        # "User permission denied" (403) even when the URL rewrite is correct, so
        # it must go before our rewrite can take effect (ci#1207).
        for key in (f"http.{want}/.extraheader", f"http.{want}.extraheader"):
            try:
                got = subprocess.run(
                    ["git", "config", "--global", "--get-all", key],
                    capture_output=True, text=True, timeout=20,
                )
            except (OSError, subprocess.SubprocessError):
                continue
            if got.returncode == 0:
                subprocess.run(["git", "config", "--global", "--unset-all", key],
                               capture_output=True, timeout=20)
                log(f"credentials: removed global extraheader for {want}")

        # The same `--local` rules also sit inside each submodule's own config
        # (`git submodule foreach --recursive` is how checkout wrote them), and
        # they are invisible to `git config --local` run from the superproject.
        # Sweep every submodule too (ci#1207).
        try:
            # `git submodule foreach` runs its argument through a shell, so the
            # whole command has to be one string.
            swept = subprocess.run(
                ["git", "submodule", "foreach", "--recursive",
                 f"git config --local --unset-all 'url.https://{want_header}/.insteadOf'"],
                capture_output=True, text=True, timeout=60,
            )
        except (OSError, subprocess.SubprocessError):
            swept = None
        if swept is not None and swept.returncode == 0:
            log(f"credentials: swept per-submodule rewrites for {want}")


def _github_rewrite(token: str) -> Tuple[str, str]:
    return (
        f"url.https://x-access-token:{token}@github.com/.insteadOf",
        "https://github.com/",
    )


def _forgejo_rewrite(token: str) -> Tuple[str, str]:
    # Forgejo accepts the token as the https basic-auth password (the same
    # form the development workspaces use, cf. the forgejo-development-migration
    # config delta); a bare ``Authorization: token`` header is API-only.
    return (
        f"url.https://oauth2:{token}@git.msgmate.io/.insteadOf",
        "https://git.msgmate.io/",
    )


def _configure_ssh(log) -> None:
    _inject_rewrites([("url.git@github.com:.insteadOf", "https://github.com/")])
    os.environ.setdefault("GIT_SSH_COMMAND", "ssh -o StrictHostKeyChecking=accept-new")
    log("credentials: using forwarded SSH agent for git@github.com")


def configure(log=print) -> bool:
    """Best-effort: make private git clones authenticate in this environment.

    GitHub and Forgejo are configured independently: the monorepo's development
    remotes live on git.msgmate.io while GitHub is the mirror/backup path, so
    each token only rewrites its own host.

    Returns ``True`` when at least one credential source was configured. On the
    host the system git client already works, so this is a no-op outside the
    container unless a token is explicitly exported.
    """
    rewrites: List[Tuple[str, str]] = []
    hosts: List[str] = []

    github = _token_from_env()
    forgejo = _forgejo_token_from_env()
    home = _host_home()
    if home is not None:
        github = github or _token_from_gh_config(home) or _token_from_credentials(home)
        forgejo = forgejo or _token_from_credentials(home, "git.msgmate.io")

    if github:
        rewrites.append(_github_rewrite(github))
        hosts.append("https://github.com")
    if forgejo:
        rewrites.append(_forgejo_rewrite(forgejo))
        hosts.append("https://git.msgmate.io")

    if rewrites:
        _neutralize_rewrites(hosts, log)
        _inject_rewrites(rewrites)
        log(f"credentials: using token for {', '.join(hosts)}")
        return True

    if home is not None and _ssh_agent_available():
        _configure_ssh(log)
        return True

    if home is not None:
        log(
            "credentials: no GitHub/Forgejo token or SSH agent found; private "
            "integrations will fail to clone (set GITHUB_TOKEN/GH_TOKEN, or "
            "OPEN_CHAT_FORGEJO_POST_TOKEN/FORGEJO_TOKEN for git.msgmate.io)"
        )
    return False
