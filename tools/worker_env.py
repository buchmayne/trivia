#!/usr/bin/env python3
"""Provision local-only trivia worker worktrees (Python 3.13+, Linux)."""

import argparse
from contextlib import ExitStack, contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import subprocess
import sys

CONTAINER = "trivia-dev-postgres14"
HOST, DB_PORT = "127.0.0.1", "5433"
DEFAULT_PYTHON = "3.13.18"
GATE_ROLE = "trivia_worker_gate"
SMOKE_TEST = "quiz.tests.test_api.GameViewSetTest.test_list_games"
GAME = "Game 1: Worker Smoke Trivia"
ID = re.compile(r"[a-z][a-z0-9_]{0,23}", re.ASCII)

# Generated in the already ignored pub_trivia/local_settings.py. Install the
# storage adapter before models/migrations import the explicit S3 storage class.
SETTINGS = """from .settings import *

if os.environ.get("TRIVIA_WORKER") != "1":
    raise RuntimeError("Use the worker_env launcher for local settings")

from django.core.files.storage import FileSystemStorage
from quiz import storage

MEDIA_ROOT = BASE_DIR / "env" / "media"
MEDIA_URL = "/media/"
AWS_CLOUDFRONT_DOMAIN = "/media"
ALLOWED_HOSTS = ["127.0.0.1", "localhost"]
CSRF_TRUSTED_ORIGINS = []
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}
storage.S3MediaStorage = FileSystemStorage
DATABASES["default"]["TEST"] = {"NAME": "test_" + DATABASES["default"]["NAME"]}
ROOT_URLCONF = "env.worker_urls"
"""

URLCONF = """from django.conf import settings
from django.conf.urls.static import static
from pub_trivia.urls import urlpatterns as app_urls

urlpatterns = [*app_urls, *static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)]
"""


class WorkerError(Exception):
    pass


def require(ok, message):
    if not ok:
        raise WorkerError(message)


def command(*args, cwd=None, env=None, capture=False):
    return subprocess.run(
        args, cwd=cwd, env=env, text=True, check=True, capture_output=capture
    ).stdout


def git(*args, cwd=None):
    return command("git", *args, cwd=cwd, env=local_env(), capture=True).strip()


def local_env():
    return {
        k: os.environ[k]
        for k in ("PATH", "HOME", "LANG", "LC_ALL", "TERM", "TZ")
        if k in os.environ
    }


def admin(container, sql=None, password=None, role=None):
    # Use the container's existing Unix-socket authentication, not its exposed TCP
    # port and not credentials from the main checkout. Do not echo server errors:
    # an externally configured server might include sensitive detail in them.
    args = [
        "podman",
        "--remote=false",
        "exec",
        "-i",
        container,
        "sh",
        "-c",
        'exec psql -X -w -qAt -v ON_ERROR_STOP=1 -h /var/run/postgresql -p 5432 -U "${POSTGRES_USER:-postgres}" -d postgres "$@"',
        "psql",
    ]
    if password is not None:
        args += ["-c", f"\\password {role}"]
        sql = f"{password}\n{password}\n"
    result = subprocess.run(args, input=sql, text=True, capture_output=True)
    require(
        result.returncode == 0,
        "PostgreSQL admin command failed; check local container/socket access (details withheld).",
    )
    return result.stdout.strip()


def check_container(expected=None):
    require(
        command(
            "podman",
            "--remote=false",
            "info",
            "--format",
            "{{.Host.Security.Rootless}}",
            capture=True,
        ).strip()
        == "true",
        "Refusing to use non-rootless Podman",
    )
    identity = command(
        "podman",
        "--remote=false",
        "inspect",
        "--type",
        "container",
        "--format",
        "{{.Id}}",
        CONTAINER,
        capture=True,
    ).strip()
    require(
        expected is None or expected == identity,
        "PostgreSQL container identity changed; recover manually",
    )
    require(re.fullmatch(r"[0-9a-f]{64}", identity), "Invalid container identity")
    require(
        command(
            "podman", "--remote=false", "port", identity, "5432/tcp", capture=True
        ).split()
        == [f"{HOST}:{DB_PORT}"],
        "Unexpected PostgreSQL port mapping; refusing to proceed",
    )
    return identity


def cluster_id(container):
    identity = admin(container, "SELECT system_identifier FROM pg_control_system();")
    require(re.fullmatch(r"[0-9]+", identity), "Cannot identify PostgreSQL cluster")
    return identity


def free_port(port):
    with socket.socket() as sock:
        try:
            sock.bind((HOST, port))
        except OSError as exc:
            raise WorkerError(
                f"Port probe failed for {HOST}:{port}: {exc.strerror}"
            ) from exc


def private_dir(path):
    info = path.lstat()
    require(
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.getuid()
        and info.st_mode & 0o077 == 0,
        f"Expected caller-owned private directory: {path}",
    )


@contextmanager
def private_file(path, flags, mode):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, mode) as stream:
        info = os.fstat(stream.fileno())
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.getuid()
            and info.st_mode & 0o077 == 0
            and info.st_nlink == 1,
            f"Expected caller-owned private regular file: {path}",
        )
        yield stream


def private_read(path):
    with private_file(path, os.O_RDONLY, "r") as stream:
        return stream.read()


def private_write(path, content):
    with private_file(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, "w") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())


def sync_dir(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def save(registry, worker):
    path = registry / f"{worker['id']}.json"
    temp = registry / f".{worker['id']}.{secrets.token_hex(8)}.tmp"
    try:
        private_write(temp, json.dumps(worker, indent=2) + "\n")
        temp.replace(path)
        sync_dir(registry)
    finally:
        temp.unlink(missing_ok=True)


@contextmanager
def lock(path, exclusive=True, wait=True):
    with private_file(path, os.O_CREAT | os.O_RDWR, "r+") as stream:
        flags = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        try:
            fcntl.flock(stream, flags | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError as exc:
            raise WorkerError(
                "Worker is in use; stop its active command first"
            ) from exc
        yield


def fixture():
    def row(model, pk, **fields):
        return {"model": f"quiz.{model}", "pk": pk, "fields": fields}

    return [
        row("questiontype", 1, name="Multiple Choice"),
        row("questionround", 1, name="Warm-up", round_number=1),
        row(
            "game",
            1,
            name=GAME,
            game_number=1,
            subtitle="Worker Smoke Trivia",
            created_at="2026-01-01T00:00:00Z",
            is_example_game=True,
        ),
        row(
            "question",
            1,
            game=1,
            question_type=1,
            game_round=1,
            question_number=1,
            text="What is two plus two?",
            answer_bank="Three\nFour\nFive",
            created_at="2026-01-01T00:00:00Z",
        ),
        row("answer", 1, question=1, text="Four", display_order=1),
    ]


def db_names(worker):
    name = f"trivia_w_{worker['id']}"
    return name, f"test_{name}"


def project_env(worker):
    root = Path(worker["path"])
    env_path = root / ".env"
    pairs = dict(line.split("=", 1) for line in private_read(env_path).splitlines())
    require(
        all(
            re.fullmatch(r"[0-9a-f]{64}", pairs.get(key, ""))
            for key in ("DB_PASSWORD", "SECRET_KEY")
        ),
        "Worker .env has invalid generated credentials",
    )
    dev, _ = db_names(worker)
    expected = dict(
        DB_HOST=HOST,
        DB_PORT=DB_PORT,
        DB_NAME=dev,
        DB_USER=dev,
    )
    require(
        all(pairs.get(k) == v for k, v in expected.items()),
        "Worker .env does not match its manifest",
    )
    return dict(
        local_env(),
        **expected,
        DEV_PORT=str(worker["port"]),
        DB_PASSWORD=pairs["DB_PASSWORD"],
        SECRET_KEY=pairs["SECRET_KEY"],
        HOME=str(root / "env/home"),
        TMPDIR=str(root / "env/tmp"),
        DEBUG="True",
        EMAIL_BACKEND="django.core.mail.backends.console.EmailBackend",
        DJANGO_SETTINGS_MODULE="pub_trivia.local_settings",
        PYTHON_DOTENV_DISABLED="1",
        AWS_EC2_METADATA_DISABLED="true",
        AWS_CONFIG_FILE="/dev/null",
        AWS_SHARED_CREDENTIALS_FILE="/dev/null",
        TRIVIA_WORKER="1",
    )


def manage(worker, *args):
    root = Path(worker["path"])
    command(
        str(root / ".venv/bin/python"),
        "manage.py",
        *args,
        cwd=root,
        env=project_env(worker),
    )


ACCESS_PROBE = """
import os
import sys
from contextlib import closing
import psycopg2

def connect(name, password=None, sslmode='prefer'):
    return closing(psycopg2.connect(host=os.environ['DB_HOST'], port=os.environ['DB_PORT'],
        user=os.environ['DB_USER'], dbname=name, connect_timeout=3, sslmode=sslmode,
        password=password or os.environ['DB_PASSWORD']))

def deny(name, password, reasons, sslmode='prefer'):
    try:
        with connect(name, password, sslmode):
            pass
    except psycopg2.OperationalError as exc:
        if any(reason in str(exc) for reason in reasons):
            return
        sys.exit('Could not verify PostgreSQL access policy (unexpected connection error)')
    sys.exit('PostgreSQL access policy is too permissive; refusing to use worker databases')

def inspect():
    dev = os.environ['DB_NAME']
    test = 'test_' + dev
    for name, expected_oid in zip((dev, test), sys.argv[1:3], strict=True):
        with connect(name) as conn, conn.cursor() as cursor:
            cursor.execute('SELECT oid, current_user, inet_server_addr() IS NOT NULL '
                           'FROM pg_database WHERE datname = current_database()')
            if cursor.fetchone() != (int(expected_oid), os.environ['DB_USER'], True):
                sys.exit('Unexpected PostgreSQL TCP database identity')
            cursor.execute('SELECT rolcreatedb OR rolcreaterole OR rolsuper OR rolreplication '
                           'OR rolbypassrls OR rolinherit FROM pg_roles WHERE rolname=current_user')
            if cursor.fetchone() != (False,):
                sys.exit('Worker role has unexpected PostgreSQL privileges')
            cursor.execute('SELECT r.rolname, m.admin_option, r.rolcanlogin OR r.rolsuper OR r.rolcreatedb '
                           'OR r.rolreplication OR r.rolcreaterole OR r.rolbypassrls OR EXISTS '
                           '(SELECT FROM pg_auth_members WHERE member=r.oid) '
                           'FROM pg_auth_members m JOIN pg_roles r ON r.oid=m.roleid '
                           'WHERE m.member = (SELECT oid FROM pg_roles WHERE rolname=current_user)')
            if set(cursor.fetchall()) != {(test, False, False), (sys.argv[3], False, False)}:
                sys.exit('Worker has unexpected PostgreSQL role memberships')
            cursor.execute('SELECT datname FROM pg_database WHERE datallowconn '
                           'AND datname NOT IN (%s, %s)', (dev, test))
            others = [row[0] for row in cursor.fetchall()]
        auth_denials = ('password authentication failed', 'no pg_hba.conf entry',
                        'pg_hba.conf rejects connection')
        deny(name, 'intentionally-invalid', auth_denials, 'disable')
        deny(name, 'intentionally-invalid', (*auth_denials, 'server does not support SSL'), 'require')
    reasons = ('permission denied for database', 'no pg_hba.conf entry',
               'pg_hba.conf rejects connection')
    for name in others:
        deny(name, None, reasons, 'disable')
        deny(name, None, (*reasons, 'server does not support SSL'), 'require')

try:
    inspect()
except psycopg2.Error:
    sys.exit('Could not verify the worker PostgreSQL connection (details withheld)')
"""


def access_probe(worker):
    root = Path(worker["path"])
    dev, test = db_names(worker)
    try:
        command(
            str(root / ".venv/bin/python"),
            "-c",
            ACCESS_PROBE,
            *(worker["resources"][name]["identity"] for name in (dev, test)),
            GATE_ROLE,
            cwd=root,
            env=project_env(worker),
        )
    except subprocess.CalledProcessError:
        raise WorkerError(
            "Worker database access verification failed; see the setup guide"
        ) from None


def verify(worker):
    root = Path(worker["path"])
    for path in (".env", ".venv", "env", "pub_trivia/local_settings.py"):
        git("check-ignore", path, cwd=root)
    require(
        git("branch", "--show-current", cwd=root) == worker["branch"],
        "Unexpected worker branch",
    )
    manage(worker, "check")
    manage(worker, "migrate", "--check")
    manage(
        worker,
        "shell",
        "-c",
        f"""
from django.db import connection
from django.core.files.storage import FileSystemStorage
from quiz.models import Game, Question
import sys
assert sys.version.split()[0] == {worker['python']!r}
cfg = connection.settings_dict
assert cfg['TEST']['NAME'] == 'test_' + cfg['NAME']
assert isinstance(Question._meta.get_field('question_image').storage, FileSystemStorage)
assert Game.objects.filter(name={GAME!r}, questions__isnull=False).exists(), 'Smoke seed is missing'
print('Verified Python, database identity, test database, DB isolation, local storage and seed')
""",
    )


def worktree_entries(repo):
    return [
        dict(field.partition(" ")[::2] for field in record.split("\0"))
        for record in git("worktree", "list", "--porcelain", "-z", cwd=repo).split(
            "\0\0"
        )
        if record
    ]


def worker_path(primary, worker_id):
    return primary.parent / f"{primary.name}-workers" / worker_id


def load(registry, primary, worker_id):
    data = json.loads(private_read(registry / f"{worker_id}.json"))
    require(
        isinstance(data, dict)
        and data.get("version") == 3
        and data.get("id") == worker_id,
        "Unsupported worker manifest; reconcile manually without automatic deletion",
    )
    dev, test = db_names(data)
    require(
        data.get("path") == str(worker_path(primary, worker_id))
        and data.get("branch") == f"worker/{worker_id}"
        and type(data.get("port")) is int
        and 1024 <= data["port"] <= 65535
        and type(data.get("ready")) is bool
        and all(
            re.fullmatch(pattern, data.get(key, ""))
            for key, pattern in {
                "container": r"[0-9a-f]{64}",
                "cluster": r"[0-9]+",
                "token": r"[0-9a-f]{64}",
                "ref": r"[0-9a-f]{40,64}",
                "python": r"3\.13\.\d+",
            }.items()
        ),
        "Invalid worker manifest",
    )
    resources = data.get("resources")
    require(
        isinstance(resources, dict)
        and resources.keys() <= {"worktree", "role", "test_role", dev, test},
        "Invalid resource registry",
    )
    for key, record in resources.items():
        require(
            isinstance(record, dict)
            and record.get("phase") in {"creating", "present", "deleting"},
            "Invalid resource phase",
        )
        ident = record.get("identity")
        require(
            (ident is None and record["phase"] == "creating")
            or isinstance(ident, str)
            and re.fullmatch(
                r"[0-9]+:[0-9]+:[0-9]+:[0-9]+" if key == "worktree" else r"[0-9]+",
                ident,
            ),
            "Invalid resource identity",
        )
    if data["ready"]:
        require(
            resources.keys() == {"worktree", "role", "test_role", dev, test}
            and all(x["phase"] == "present" for x in resources.values()),
            "Ready worker has incomplete resource records",
        )
    return data


def journal(registry, worker, name, phase, identity=None):
    worker["resources"][name] = dict(phase=phase, identity=identity)
    save(registry, worker)


def marker(worker):
    return f"trivia-worker:{worker['token']}"


def worktree_identity(repo, worker, *, stamp=False, teardown=False):
    path = Path(worker["path"])
    entry = next(
        (x for x in worktree_entries(repo) if x["worktree"] == str(path)), None
    )
    if entry is None and not os.path.lexists(path):
        return None
    require(
        entry and not path.is_symlink() and path.resolve() == path and path.is_dir(),
        "Unexpected worktree path or registration; recover manually",
    )
    require(
        entry.get("branch") == f"refs/heads/{worker['branch']}"
        and "prunable" not in entry,
        "Unexpected worktree branch or stale registration",
    )
    if teardown:
        require(
            "locked" not in entry, "Worktree is Git-locked; unlock it before cleanup"
        )
        require(
            not git("status", "--porcelain", "--untracked-files=all", cwd=path),
            "Worktree has uncommitted or untracked changes; save them before cleanup",
        )
    require(
        (path / ".git").is_file() and not (path / ".git").is_symlink(),
        "Not a linked Git worktree",
    )
    admin_dir = Path(git("rev-parse", "--absolute-git-dir", cwd=path)).resolve()
    common = Path(
        git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=repo)
    ).resolve()
    require(
        admin_dir.parent == common / "worktrees"
        and Path((admin_dir / "gitdir").read_text().strip()).resolve() == path / ".git",
        "Unexpected Git worktree linkage",
    )
    stamp_path = admin_dir / "trivia-worker-owner"
    if stamp:
        private_write(stamp_path, marker(worker))
        sync_dir(admin_dir)
    require(
        os.path.lexists(stamp_path) and private_read(stamp_path) == marker(worker),
        "Worktree ownership marker missing or different; recover manually",
    )
    checkout, metadata = path.stat(), admin_dir.stat()
    return f"{checkout.st_dev}:{checkout.st_ino}:{metadata.st_dev}:{metadata.st_ino}"


def db_identity(worker, name, *, idle=False):
    dev, test = db_names(worker)
    if name in ("role", "test_role"):
        role = dev if name == "role" else test
        sql = f"SELECT oid, shobj_description(oid, 'pg_authid') FROM pg_roles WHERE rolname='{role}';"
    else:
        sql = (
            f"SELECT d.oid, shobj_description(d.oid, 'pg_database'), r.oid, "
            f"(SELECT count(*) FROM pg_stat_activity WHERE datid=d.oid) + "
            f"(SELECT count(*) FROM pg_prepared_xacts WHERE database=d.datname) + "
            f"(SELECT count(*) FROM pg_replication_slots WHERE datoid=d.oid) "
            f"FROM pg_database d LEFT JOIN pg_roles r ON r.oid=d.datdba WHERE d.datname='{name}';"
        )
    result = admin(worker["container"], sql)
    if not result:
        return None
    oid, stamp, *extra = result.split("|")
    require(
        stamp == marker(worker) and re.fullmatch(r"[0-9]+", oid),
        f"{name}: PostgreSQL ownership marker mismatch",
    )
    if name not in ("role", "test_role"):
        role_oid = worker["resources"].get("role", {}).get("identity") or db_identity(
            worker, "role"
        )
        require(extra[0] == role_oid, f"{name}: PostgreSQL database owner changed")
        require(
            not idle or extra[1] == "0",
            f"{name}: active clients, prepared transactions, or replication slots block cleanup",
        )
    return oid


def postgres_lock(stack, container):
    runtime = Path(f"/run/user/{os.getuid()}")
    private_dir(runtime)
    stack.enter_context(lock(runtime / f"trivia-worker-{container}.lock"))


def select_port(registry, primary, port, own=None):
    require(1024 <= port <= 65535, "Choose a port between 1024 and 65535")
    for state in registry.glob("*.json"):
        require(ID.fullmatch(state.stem), "Unexpected worker manifest name")
        if state.stem != own:
            require(
                load(registry, primary, state.stem)["port"] != port,
                "Port belongs to another worker",
            )
    free_port(port)


def create(stack, registry, repo, primary, args):
    path = worker_path(primary, args.id)
    branch = f"worker/{args.id}"
    ref = git(
        "rev-parse", "--verify", "--end-of-options", f"{args.base}^{{commit}}", cwd=repo
    )
    require(
        re.fullmatch(r"3\.13\.\d+", args.python),
        "Specify an exact Python 3.13 patch version",
    )
    select_port(registry, primary, args.port)
    require(
        not path.exists() and not path.is_symlink(),
        f"Worktree path already exists: {path}",
    )
    require(not path.parent.is_symlink(), "Worker directory must not be a symlink")
    require(
        not git("branch", "--list", branch, cwd=repo),
        f"Branch already exists: {branch}",
    )
    identity = check_container()
    postgres_lock(stack, identity)
    require(
        admin(identity, "SELECT rolsuper FROM pg_roles WHERE rolname=current_user;")
        == "t",
        "Existing local PostgreSQL administrator must already be a superuser",
    )
    worker = dict(
        version=3,
        id=args.id,
        path=str(path),
        branch=branch,
        ref=ref,
        port=args.port,
        container=identity,
        python=args.python,
        cluster=cluster_id(identity),
        token=secrets.token_hex(32),
        resources={},
        ready=False,
    )
    dev, test = db_names(worker)
    require(
        not admin(
            identity,
            f"SELECT 1 FROM pg_roles WHERE rolname IN ('{dev}', '{test}'); SELECT 1 FROM pg_database WHERE datname IN ('{dev}', '{test}');",
        ),
        "Database or role collision; refusing to adopt existing resources",
    )
    require(
        admin(
            identity,
            f"SELECT NOT (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole "
            f"OR rolreplication OR rolbypassrls OR EXISTS (SELECT FROM pg_auth_members WHERE member=pg_roles.oid)) "
            f"FROM pg_roles WHERE rolname='{GATE_ROLE}';",
        )
        == "t",
        "Restricted worker HBA gate role is not configured; see the setup guide",
    )
    interpreter = command(
        "uv",
        "python",
        "find",
        "--system",
        "--no-python-downloads",
        args.python,
        cwd=repo,
        env=local_env(),
        capture=True,
    ).strip()
    save(registry, worker)

    path.parent.mkdir(mode=0o700, exist_ok=True)
    parent = path.parent.lstat()
    require(
        stat.S_ISDIR(parent.st_mode)
        and parent.st_uid == os.getuid()
        and parent.st_mode & 0o022 == 0,
        "Worker parent must be a caller-owned directory not writable by others",
    )
    journal(registry, worker, "worktree", "creating")
    git("worktree", "add", "-b", branch, str(path), ref, cwd=repo)
    journal(
        registry,
        worker,
        "worktree",
        "present",
        worktree_identity(repo, worker, stamp=True),
    )
    for name in (".env", ".venv", "env", "pub_trivia/local_settings.py"):
        git("check-ignore", f"{name}/" if name == "env" else name, cwd=path)
        require(
            not (path / name).exists() and not (path / name).is_symlink(),
            f"Unexpected existing path: {name}",
        )
    command(
        "uv",
        "sync",
        "--locked",
        "--no-python-downloads",
        "--python",
        interpreter,
        cwd=path,
        env=local_env(),
    )
    password = secrets.token_hex(32)
    owner = marker(worker)
    journal(registry, worker, "role", "creating")
    admin(
        identity,
        f"BEGIN; CREATE ROLE {dev} NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION; "
        f"COMMENT ON ROLE {dev} IS '{owner}'; COMMIT;",
    )
    journal(registry, worker, "role", "present", db_identity(worker, "role"))
    journal(registry, worker, "test_role", "creating")
    admin(
        identity,
        f"BEGIN; CREATE ROLE {test} NOLOGIN NOINHERIT; COMMENT ON ROLE {test} IS '{owner}'; COMMIT;",
    )
    journal(registry, worker, "test_role", "present", db_identity(worker, "test_role"))
    admin(identity, f"GRANT {GATE_ROLE}, {test} TO {dev};")
    admin(identity, password=password, role=dev)
    for database in (dev, test):
        journal(registry, worker, database, "creating")
        admin(
            identity,
            f"CREATE DATABASE {database} OWNER {dev} TEMPLATE template0 ALLOW_CONNECTIONS false;\n"
            f"BEGIN; COMMENT ON DATABASE {database} IS '{owner}'; REVOKE ALL ON DATABASE {database} FROM PUBLIC; "
            f"ALTER DATABASE {database} ALLOW_CONNECTIONS true; COMMIT;",
        )
        journal(registry, worker, database, "present", db_identity(worker, database))
    admin(identity, f"ALTER ROLE {dev} LOGIN;")
    private_write(
        path / ".env",
        f"DB_HOST={HOST}\nDB_PORT={DB_PORT}\nDB_NAME={dev}\nDB_USER={dev}\n"
        f"DB_PASSWORD={password}\nSECRET_KEY={secrets.token_hex(32)}\n",
    )
    private_write(path / "pub_trivia/local_settings.py", SETTINGS)
    (path / "env").mkdir(mode=0o700)
    for folder in ("home", "tmp"):
        (path / "env" / folder).mkdir(mode=0o700)
    private_write(path / "env/__init__.py", "")
    private_write(path / "env/worker_urls.py", URLCONF)
    seed = path / "env/worker-seed.json"
    private_write(seed, json.dumps(fixture()))
    try:
        access_probe(worker)
    except (WorkerError, OSError, KeyboardInterrupt):
        admin(identity, f"ALTER ROLE {dev} NOLOGIN;")
        raise WorkerError(
            "Worker database access could not be verified; login disabled. See the setup guide."
        ) from None
    manage(worker, "migrate", "--noinput")
    manage(worker, "seed_db", "--fixture", "env/worker-seed.json")
    verify(worker)
    worker["ready"] = True
    save(registry, worker)
    print(f"Ready: {path} ({branch}), http://{HOST}:{args.port}/")


def validate_resources(repo, worker, *, teardown=False):
    identities = {}
    for name, record in worker["resources"].items():
        actual = (
            worktree_identity(repo, worker, teardown=teardown)
            if name == "worktree"
            else db_identity(worker, name, idle=teardown)
        )
        expected = record["identity"]
        require(
            actual == expected
            or (teardown and record["phase"] == "creating")
            or (teardown and actual is None and record["phase"] == "deleting"),
            f"{name}: recorded resource identity changed; recover manually",
        )
        identities[name] = actual
    return identities


def check_cluster(worker):
    container = check_container(worker["container"])
    require(
        cluster_id(container) == worker["cluster"],
        "PostgreSQL cluster identity changed; recover manually",
    )
    return container


def destroy(stack, registry, repo, worker, confirmed):
    require(
        confirmed,
        "Pass --yes to delete this worker's databases and local checkout; the branch is kept",
    )
    resources = worker["resources"]
    dev, test = db_names(worker)
    container = worker["container"]
    if resources.keys() - {"worktree"}:
        postgres_lock(stack, check_cluster(worker))
    identities = validate_resources(repo, worker, teardown=True)
    for role in ("role", "test_role"):
        role_oid = identities.get(role)
        if not role_oid:
            continue
        database_oids = (
            ",".join(identities[name] for name in (dev, test) if identities.get(name))
            or "0"
        )
        require(
            not admin(
                container,
                f"SELECT 1 FROM pg_shdepend WHERE refclassid='pg_authid'::regclass AND refobjid={role_oid} "
                f"AND NOT ((dbid<>0 AND dbid IN ({database_oids})) OR (dbid=0 AND classid='pg_database'::regclass "
                f"AND objid IN ({database_oids}))) LIMIT 1;",
            ),
            "Worker role has dependencies outside its databases; recover manually",
        )
    worker["ready"] = False
    save(registry, worker)
    try:
        # Non-forced Git removal first, after validating every target. In case Git
        # refuses removal for a reason we could not preflight, preserve the data.
        for name in ("worktree", test, dev, "role", "test_role"):
            if name not in resources:
                continue
            expected = identities[name]
            if expected is not None:
                journal(registry, worker, name, "deleting", expected)
                if name == "worktree":
                    require(
                        worktree_identity(repo, worker, teardown=True) == expected,
                        "Worktree changed during cleanup",
                    )
                    git("worktree", "remove", worker["path"], cwd=repo)
                else:
                    require(
                        db_identity(worker, name, idle=True) == expected,
                        f"{name}: changed during cleanup",
                    )
                    admin(
                        container,
                        (
                            f"DROP ROLE {dev};"
                            if name == "role"
                            else (
                                f"DROP ROLE {test};"
                                if name == "test_role"
                                else f"DROP DATABASE {name};"
                            )
                        ),
                    )
            del resources[name]
            save(registry, worker)
    except (Exception, KeyboardInterrupt):
        print(
            f"Cleanup incomplete. Remaining recorded resources: {', '.join(resources) or '(none)'}. See the manifest before retrying.",
            file=sys.stderr,
        )
        raise
    (registry / f"{worker['id']}.json").unlink()
    sync_dir(registry)
    print(f"Removed worker {worker['id']}; branch {worker['branch']} kept")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    for name in (
        "create",
        "verify",
        "run",
        "test",
        "migrate",
        "seed",
        "stage-ai-draft",
        "set-port",
        "destroy",
    ):
        p = sub.add_parser(name)
        p.add_argument("id")
        if name == "create":
            p.add_argument("--base", default="HEAD")
            p.add_argument("--python", default=DEFAULT_PYTHON)
        if name in ("create", "set-port"):
            p.add_argument("--port", type=int, required=True)
        if name == "test":
            p.add_argument("labels", nargs="*")
            p.add_argument("--smoke", action="store_true")
        if name == "stage-ai-draft":
            p.add_argument("bundle", type=Path)
            p.add_argument("--reviewer", required=True)
            p.add_argument("--variant-of", type=int, metavar="DRAFT_ID")
        if name == "destroy":
            p.add_argument("--yes", action="store_true")
    args = parser.parse_args()
    require(ID.fullmatch(args.id), "Worker ID must match [a-z][a-z0-9_]{0,23}")
    repo = Path(git("rev-parse", "--show-toplevel")).resolve()
    common = Path(
        git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=repo)
    ).resolve()
    script_common = Path(
        git(
            "rev-parse",
            "--path-format=absolute",
            "--git-common-dir",
            cwd=Path(__file__).resolve().parent,
        )
    ).resolve()
    require(
        common == script_common, "Run the launcher from a checkout of this repository"
    )
    primary = Path(worktree_entries(repo)[0]["worktree"]).resolve()
    registry = common / "trivia-worker-envs"
    registry.mkdir(mode=0o700, exist_ok=True)
    private_dir(registry)
    state = registry / f"{args.id}.json"
    with ExitStack() as stack:
        changes = ("create", "destroy", "set-port")
        if args.action in changes:
            stack.enter_context(lock(registry / "v2-registry.lock"))
        stack.enter_context(
            lock(
                registry / f"v2-{args.id}.lock",
                exclusive=args.action in changes,
                wait=False,
            )
        )
        if args.action in ("run", "migrate", "seed"):
            stack.enter_context(lock(registry / f"v2-{args.id}.dev.lock", wait=False))
        if args.action == "test":
            stack.enter_context(lock(registry / f"v2-{args.id}.test.lock", wait=False))
        if args.action == "create":
            require(
                not os.path.lexists(state),
                "Worker already registered; verify or destroy it before creating it again",
            )
            try:
                create(stack, registry, repo, primary, args)
            except (Exception, KeyboardInterrupt):
                if state.exists():
                    print(
                        f"Provisioning interrupted; recorded resources in {state}. Review, then use destroy --yes to clean up.",
                        file=sys.stderr,
                    )
                raise
            return
        require(os.path.lexists(state), "Unknown worker")
        worker = load(registry, primary, args.id)
        if args.action == "destroy":
            require(
                Path(worker["path"]) != repo, "Run destroy from a different checkout"
            )
            destroy(stack, registry, repo, worker, args.yes)
            return
        require(
            worker["ready"], "Worker is not ready; inspect its manifest before cleanup"
        )
        if args.action == "set-port":
            select_port(registry, primary, args.port, own=args.id)
            worker["port"] = args.port
            save(registry, worker)
            print(f"Worker {args.id} port: {args.port}")
            return
        check_cluster(worker)
        validate_resources(repo, worker)
        access_probe(worker)
        if args.action == "verify":
            verify(worker)
        elif args.action == "run":
            free_port(worker["port"])
            manage(worker, "runserver", f"{HOST}:{worker['port']}", "--noreload")
        elif args.action == "test":
            require(
                not (args.smoke and args.labels),
                "Use --smoke or explicit test labels, not both",
            )
            require(
                all(re.fullmatch(r"[\w.]+", label) for label in args.labels),
                "Only dotted Django test labels are accepted",
            )
            manage(
                worker,
                "test",
                "--keepdb",
                "--parallel",
                "1",
                *([SMOKE_TEST] if args.smoke else args.labels),
            )
        elif args.action == "migrate":
            manage(worker, "migrate", "--noinput")
        elif args.action == "stage-ai-draft":
            manage(
                worker,
                "stage_ai_draft",
                str(args.bundle.absolute()),
                f"--reviewer={args.reviewer}",
                *(
                    [f"--variant-of={args.variant_of}"]
                    if args.variant_of is not None
                    else []
                ),
            )
        else:
            require(
                (Path(worker["path"]) / "env/worker-seed.json").is_file(),
                "Worker fixture is missing",
            )
            manage(worker, "seed_db", "--fixture", "env/worker-seed.json")


if __name__ == "__main__":
    try:
        main()
    except (
        WorkerError,
        OSError,
        ValueError,
        KeyError,
        subprocess.CalledProcessError,
    ) as exc:
        # A subprocess error may show commands, but secrets are never arguments.
        sys.exit(f"worker-env: {exc}")
    except KeyboardInterrupt:
        sys.exit(130)
