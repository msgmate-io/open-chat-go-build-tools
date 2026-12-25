"""Git credential discovery for private integration repositories.

Local development runs the manager both on the host and inside the one-shot
``integration-sync`` container that the dev compose starts before backend and
frontend. That container has no credentials of its own, so before any private
clone it mirrors what CI does on the runner: make git authenticate with the
token (or forwarded SSH agent) the developer already uses.

Credentials are discovered in this order when the host home is mounted (the dev
compose mounts it read-only at ``/host-home`` via ``OPENCHAT_HOST_HOME``):

1. Forgejo (git.msgmate.io): ``OPEN_CHAT_FORGEJO_POST_TOKEN`` /
   ``FORGEJO_TOKEN`` environment variables, or a ``git.msgmate.io`` entry in the
   host's ``.git-credentials`` store.
2. A forwarded SSH agent (``SSH_AUTH_SOCK``) with the host's ``~/.ssh``.

Every integration and client module now declares a ``git.msgmate.io/<org>/...``
module path (ci#1892), so only the Forgejo host needs credentials: the GitHub
token discovery and the git ``url.*.insteadOf`` rewrites that used to paper over
the old ``github.com/msgmate-io/...`` module paths are gone. Nothing is written
to any ``.gitconfig``; the Forgejo token is exported into the environment of the
subprocesses this process spawns, and ``GOPRIVATE``/``GONOSUMDB`` are set so the
Go toolchain talks to the private host directly.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Optional, Sequence, Tuple


def _host_home() -> Optional[Path]:
    """The mounted host home, or ``None`` when not running in the dev container."""
    override = os.environ.get("OPENCHAT_HOST_HOME")
    if override:
        return Path(override)
    return None


def _forgejo_token_from_env() -> Optional[str]:
    """The Forgejo token the open-chat core and its sandboxes already carry."""
    for name in ("OPEN_CHAT_FORGEJO_POST_TOKEN", "FORGEJO_TOKEN"):
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    return None


def _token_from_credentials(home: Path, host: str = "git.msgmate.io") -> Optional[str]:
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


FORGEJO_HOST = "git.msgmate.io"
GO_PRIVATE_HOSTS = "git.msgmate.io,git.msgmate.io/open-chat/*,git.msgmate.io/msgmate-io/*"


def _write_helper_script(directory: Path) -> Path:
    """Write a git credential helper that answers only ``git.msgmate.io``.

    ci#1892: the modules live on ``git.msgmate.io`` with matching module paths,
    so a credential helper - not a ``url.*.insteadOf`` rewrite - is all git
    needs. The token is read from a 0600 file, never placed in a URL or in any
    git config.
    """
    script = directory / "git-credential-forgejo.sh"
    script.write_text(
        "#!/bin/sh\n"
        "[ \"${1:-}\" = get ] || exit 0\n"
        "host=\"\"\n"
        "while IFS= read -r line; do\n"
        "  case \"$line\" in host=*) host=\"${line#host=}\" ;; esac\n"
        "done\n"
        "[ \"$host\" = \"" + FORGEJO_HOST + "\" ] || exit 0\n"
        "token=\"$(cat \"$FORGEJO_TOKEN_FILE\" 2>/dev/null)\"\n"
        "[ -n \"$token\" ] && printf 'username=oauth2\\npassword=%s\\n' \"$token\"\n"
        "exit 0\n",
        encoding="utf-8",
    )
    script.chmod(0o700)
    return script


def _configure_forgejo_token(token: str, log) -> bool:
    """Install the Forgejo credential helper and export the token for children."""
    directory = Path(tempfile.mkdtemp(prefix="openchat-forgejo-cred-"))
    token_file = directory / "token"
    token_file.write_text(token, encoding="utf-8")
    token_file.chmod(0o600)
    helper = _write_helper_script(directory)

    os.environ["FORGEJO_TOKEN"] = token
    os.environ["FORGEJO_TOKEN_FILE"] = str(token_file)
    os.environ["GIT_TERMINAL_PROMPT"] = "0"
    # Scoped to the Forgejo host only, so a global ``credential.helper`` for
    # another host is left untouched.
    os.environ["GIT_CONFIG_COUNT"] = "1"
    os.environ["GIT_CONFIG_KEY_0"] = f"credential.https://{FORGEJO_HOST}.helper"
    os.environ["GIT_CONFIG_VALUE_0"] = f"!{helper}"
    _export_go_private_host()
    log(f"Forgejo credentials: credential helper configured for {FORGEJO_HOST}")
    return True


def _export_go_private_host() -> None:
    """Mark git.msgmate.io private for the Go toolchain.

    This is ordinary Go configuration for a private module host - it is not a
    rewrite trick: ``GOPRIVATE`` keeps the toolchain from consulting the public
    checksum database / proxy for modules that now declare ``git.msgmate.io``
    module paths (ci#1892).
    """
    for name, extra in (
        ("GOPRIVATE", GO_PRIVATE_HOSTS),
        ("GONOSUMDB", GO_PRIVATE_HOSTS),
        ("GONOSUMCHECK", GO_PRIVATE_HOSTS),
    ):
        current = (os.environ.get(name) or "").strip()
        entries = [e for e in current.split(",") if e]
        if FORGEJO_HOST not in entries:
            entries.insert(0, FORGEJO_HOST)
        if name != "GOPRIVATE" and extra not in entries:
            entries.append(extra)
        # keep it simple and ordered, de-duplicated
        seen = []
        for entry in entries:
            if entry not in seen:
                seen.append(entry)
        os.environ[name] = ",".join(seen)


def _configure_ssh(log) -> bool:
    """Fall back to the forwarded SSH agent when no HTTPS token is available."""
    os.environ["GIT_SSH_COMMAND"] = (
        "ssh -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=/dev/null"
    )
    _export_go_private_host()
    log("git credentials: using the forwarded SSH agent for git.msgmate.io")
    return True


def configure(log=print) -> bool:
    """Make ``git.msgmate.io`` clones work and return whether anything was set.

    ci#1892 removed the git ``url.*.insteadOf`` injection/neutralisation and the
    GitHub-token discovery: every module now declares a ``git.msgmate.io/...``
    module path that matches its repository, so only the Forgejo credentials
    are needed.
    """
    log("Git credentials (ci#1892): Forgejo-only, no url.*.insteadOf rewrites")

    token = _forgejo_token_from_env()
    if not token:
        home = _host_home()
        if home is not None:
            token = _token_from_credentials(home)
    if token:
        return _configure_forgejo_token(token, log)

    if _ssh_agent_available():
        return _configure_ssh(log)

    _export_go_private_host()
    log(
        "git credentials: no Forgejo token (OPEN_CHAT_FORGEJO_POST_TOKEN/"
        "FORGEJO_TOKEN or ~/.git-credentials) and no SSH agent; "
        "private git.msgmate.io clones may fail"
    )
    return False
