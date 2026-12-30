# Open-Chat build tools

Build-time tooling for the [Open-Chat](https://github.com/msgmate-io/open-chat-go)
project. Currently this ships the **integration manager** (`openchat-integrations`),
which reads `integrations.yaml` from the Open-Chat repository root and:

- fetches integration sources on demand (no git submodules required),
- generates the Go workspace (`backend/go.work`), the side-effect imports and
  the build tags for the selected profile,
- links integration-owned Vike frontend packages and exports their prerendered
  pages into the integrations' embedded `frontend_assets`,
- materializes profile-scoped private repositories and symlinks (`profile
  setup`) so the public repository stays free of private source,
- initializes cross-context development documentation (`AGENTS.md`,
  `CLAUDE.md`, `DEVELOPMENT.md`) from the base guide and the selected
  integrations' `DEVELOPMENT.md` files during `prepare` (best-effort and
  idempotent; disable with `--skip-cross-context` or
  `OPENCHAT_SKIP_CROSS_CONTEXT=1`).

## Install

Install into a local virtual environment from upstream:

```bash
python3 -m venv .venv
.venv/bin/pip install "git+https://github.com/msgmate-io/open-chat-go-build-tools.git"
.venv/bin/openchat-integrations list --profile core-only
```

Or, when working inside a checkout that vendors this repo (e.g. as the
`development/build-tools` submodule of `open-chat-go`), install the pinned copy:

```bash
.venv/bin/pip install ./development/build-tools
```

The package is pure Python and only requires `PyYAML` (declared as a
dependency). `python3 -m openchat_integrations` works as an alternative to the
`openchat-integrations` console script.

## Usage

Run from the Open-Chat repository root (or pass `--repo-root`):

```bash
openchat-integrations list    --profile core-only
openchat-integrations setup   --profile full        # repos + symlinks + private manifest
openchat-integrations sync    --profile full        # fetch checkouts + write lock
openchat-integrations resolve --profile full        # go.work + imports_gen + tags
openchat-integrations frontend --profile full       # link integration Vike packages/pages
openchat-integrations export  --profile full --dist-dir frontend/dist/client
openchat-integrations prepare --profile full        # sync + resolve + frontend + context
openchat-integrations cross-context --profile full  # (re)build AGENTS.md / CLAUDE.md / DEVELOPMENT.md
openchat-integrations check   --profile full        # validate lock + checkouts + pages
openchat-integrations dev --integration git --path ../my-git-integration-fork

# Developer helper scripts bundled with the manager:
openchat-integrations build-static-frontend
openchat-integrations fix-dev-permissions
openchat-integrations bump-backend-version
openchat-integrations commit-and-push-subrepos
openchat-integrations refresh-docs-snapshots
openchat-integrations update-go-client
openchat-integrations update-python-client
openchat-integrations update-python-client-docs
```

Every command triggers `setup` automatically when the profile's marker is
missing or stale; `--no-setup` skips it and `setup --force-setup` re-runs it.

## Profiles and profile setup

Public profiles live in `integrations.yaml`; private integrations and the
private profiles live in a private manifest fragment inside the private `ci`
repository. `profile_setup.yaml` declares, per profile, the extra repositories
and symlinks that `setup` materializes:

| Profile | Integrations | Extra repos |
| --- | --- | --- |
| `core-only` | public core | – |
| `default` | core + selected private | private manifest fragment (sparse) |
| `full` | every integration | private manifest fragment (sparse) |
| `full-ci` | every integration | full private CI tooling + Helm chart |
| `full-android` | every integration | private manifest fragment + mobile client |

- The private fragment (`integrations.private.yaml`) and its lockfile are read
  from a sparse checkout of `openchat/` in the `ci` repository and mirrored into
  `.integrations/private/` (gitignored). The public `integrations.lock.json`
  never contains private pins.
- A single extra repo can be materialized without a profile:
  `openchat-integrations setup --repo llm_coding_agents`.

Select a profile with `INTEGRATION_PROFILE`, `--profile`, or the manifest's
`default_profile`.

## Notes

- `sync --frozen` checks out the commits pinned in `integrations.lock.json`
  instead of the manifest `ref`. CI and release builds use `--frozen`.
- `resolve` regenerates `backend/go.work`,
  `backend/integrations/externalintegrations/imports_gen.go` and the build tags.
- `dev` writes a local override to the gitignored `integrations.local.yaml`;
  `OPENCHAT_INTEGRATION_<ID>_PATH=/path/to/checkout` also works.
- Private integrations (`private: true`) require authenticated git access to
  `git.msgmate.io`. The manager configures git from the credentials it can find,
  so a developer whose system git client is already authenticated usually needs
  no extra setup. Since ci#1892 every integration and client module declares a
  `git.msgmate.io/<org>/<repo>` module path that matches its repository, so only
  the Forgejo host needs credentials:
  - `OPEN_CHAT_FORGEJO_POST_TOKEN` / `FORGEJO_TOKEN` in the environment,
  - a `git.msgmate.io` entry in the host's `~/.git-credentials`,
  - a forwarded SSH agent (`SSH_AUTH_SOCK`).
  The dev compose mounts the host home read-only at `/host-home` and forwards
  the SSH agent into the `integration-sync` container for exactly this purpose
  (`OPENCHAT_HOST_HOME`). A token that lives in a keyring should be put in
  `.env` as `FORGEJO_TOKEN`.
  When a token is available the manager installs a git credential helper scoped
  to `https://git.msgmate.io` for the git subprocesses it spawns and exports
  `GOPRIVATE`/`GONOSUMDB` for the private host. It never rewrites the developer's
  `~/.gitconfig`, and the git `url.*.insteadOf` rewrite and the GitHub token
  discovery that existed only for the old `github.com/msgmate-io` module paths
  are gone.

## License

AGPL-3.0-or-later. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
