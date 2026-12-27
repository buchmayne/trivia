# Local development worktrees

Run `python3.13 tools/worker_env.py` from a checkout of this repository. It provisions sibling worktrees without changing the current branch. No `sudo`, production `.env`, production database dump, or cloud credentials are needed.

## Prerequisites

- Linux with a private `/run/user/<uid>` directory, Git, uv **0.13.5 or later**, and an installed Python **3.13.18**. Use `--python 3.13.<patch>` to select another installed patch release. The bootstrap uses `uv sync --locked`; it does not install interpreters or update `uv.lock`. Use only trusted base commits: checkout, dependency setup, and Django commands can execute code from that commit.
- The existing rootless `trivia-dev-postgres14` container must publish `5432/tcp` only at `127.0.0.1:5433`. Its existing PostgreSQL superuser must be accessible over the container's Unix socket. The similarly configured Compose service cannot use the same port at the same time. The bootstrap does not start or reconfigure either service.
- **The shared container needs the worker-specific PostgreSQL 14 policy below.** A default shared configuration is not sufficient: revoking `PUBLIC` on new worker databases protects those databases but does not protect existing databases from worker logins. The bootstrap does not edit authentication rules or change existing database grants. If the TCP access checks fail, it disables the new login, does not migrate or seed, and retains the manifest for cleanup.

### One-time PostgreSQL 14 policy (local administrator)

This policy is installed on the current `trivia-dev-postgres14` container. For a replacement cluster, create `trivia_worker_gate` as an otherwise unprivileged `NOLOGIN NOINHERIT` role with no role memberships or object grants. Back up the active `pg_hba.conf` and put this block **before** the general rules:

```text
local trivia_worker_gate +trivia_worker_gate reject
local sameuser,samerole +trivia_worker_gate scram-sha-256
local all +trivia_worker_gate reject
host trivia_worker_gate +trivia_worker_gate all reject
host sameuser,samerole +trivia_worker_gate all scram-sha-256
host all +trivia_worker_gate all reject
```

Validate `pg_hba_file_rules` and reload PostgreSQL; a restart is not needed. The block only matches members of `trivia_worker_gate`. `sameuser` matches the worker's development database, and `samerole` matches its test database through a per-worker `NOLOGIN` role named after that database. The database owner is still the worker login, which has no inherited role privileges and no ability to create databases or roles. Don't grant gate or test-role membership to unrelated logins. The explicit gate-name reject prevents gate membership from granting access to a database named `trivia_worker_gate`.

The access checks use the worker's credentials on the published TCP endpoint. They do not make this a sandbox for untrusted code or for a user who already controls rootless Podman or can read another checkout as the same OS user.

## Create and use a worker

```sh
BASE=$(git rev-parse HEAD)
python3.13 tools/worker_env.py create alice --base "$BASE" --port 8101
python3.13 tools/worker_env.py create bob   --base "$BASE" --port 8102
python3.13 tools/worker_env.py verify alice
python3.13 tools/worker_env.py test alice --smoke
python3.13 tools/worker_env.py run alice
# After the launcher reports a successful bind, in a separate terminal:
curl --fail http://127.0.0.1:8101/health/
```

Without `--base`, the bootstrap uses `HEAD` of the checkout you invoked it from. Each worker edits in the reported worktree (e.g. `../trivia-workers/alice`) on `worker/alice`. Port claims are scoped to this Git repository's worktree registry; the bind probe is not a reservation and other processes or clones can still claim a port. Django's successful bind, not a bare health response, identifies the server. To change the port, stop the worker's commands and run `python3.13 tools/worker_env.py set-port alice --port 8103`.

Use the launcher for Django commands rather than running `manage.py` with the default settings:

```sh
python3.13 tools/worker_env.py migrate alice
python3.13 tools/worker_env.py seed alice
python3.13 tools/worker_env.py test alice quiz.tests.test_api
python3.13 tools/worker_env.py test alice  # full Django test suite
# Optional local AI Drafts handoff (requires an eligible staff reviewer):
python3.13 tools/worker_env.py stage-ai-draft alice --reviewer alice /path/to/bundle.zip
python3.13 tools/worker_env.py stage-ai-draft alice --reviewer alice --variant-of 5 /path/to/variant.zip
```

See the [AI Drafts bundle and review workflow](../docs/AI_DRAFTS.md).

The launcher uses the worker's `.venv` and private `.env` without inheriting app credentials. It injects the configured port from the manifest. Local settings serve uploads under `/media/` from the worktree, use in-memory cache and console email, and scope Django's process home and temporary files to the worktree. Don't run live imports, deployment commands, or use credentials from another checkout. Use separate browser contexts for concurrent workers because cookies aren't scoped by port.

Each worker gets an unprivileged role that owns its development database (`trivia_w_alice`) and test database (`test_trivia_w_alice`). Both start from PostgreSQL `template0`. Tests use serial `--keepdb` mode, so workers don't need `CREATEDB`. Django may warn that it cannot use the maintenance `postgres` database and fall back to the worker development database for test setup. Test runs for different workers can overlap; runs targeting the same worker's test database are locked. The smoke fixture is synthetic: one example game, round, and question, with no remote media. The existing `seed_db` command skips nonempty quiz data; the launcher never forces it.

## Cleanup and recovery

Stop `run` with Ctrl-C first. Save uncommitted changes and any ignored data you want to keep, such as local uploads. Run removal from a different checkout:

```sh
python3.13 tools/worker_env.py destroy alice --yes
```

The command checks the worktree's Git linkage, ownership marker and identity, and the PostgreSQL cluster, object identities and ownership markers before removing anything. It refuses dirty or locked worktrees, replacement resources, and active database clients; it does not force-disconnect clients. It retains `worker/alice` for review. If appropriate, delete the branch separately with `git branch -d worker/alice`. The shared gate role, container, volume and other databases are not removed. Bootstrap instances on this host coordinate their lifecycle operations; do not replace or rename managed resources out of band while a command is running.

The private, credential-free manifest is in the common Git directory at `trivia-worker-envs/<id>.json`. The journal records intent before creation and removal. If cleanup stops, retry `destroy --yes` to finish removing identifiable resources. If creation is interrupted before an ownership marker can be recorded, the launcher refuses to guess who owns the resource; reconcile it manually. The same applies to legacy manifests without identities and to replaced containers or clusters. Never delete resources based only on a name or prefix.

Run the launcher safety tests with `python3.13 -m unittest tools.test_worker_env`. These tests do not need Podman or PostgreSQL.
