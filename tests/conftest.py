from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

import pytest

from bat_agent_connector import api_auth, controller_authority, registry
from bat_agent_connector.config import parse_config
from bat_agent_connector.fleet import Fleet
from bat_agent_connector.task_journal import Journal
from tests.mockbat import TOKEN, MockBat


@pytest.fixture(scope="session")
def clean_wheel(tmp_path_factory):
    # The publication seed runs a fixed baseline product against this tests
    # package. Keep newer-product build imports inside the requested fixture.
    from tests.package_build import build_clean_wheel

    return build_clean_wheel(tmp_path_factory)


@pytest.fixture(autouse=True)
def isolated_dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("BATC_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("BATC_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("BATC_TEST_TOKEN", TOKEN)
    monkeypatch.delenv("BATC_DEVICE_ID", raising=False)
    git_config = tmp_path.parent / f".gitconfig-{tmp_path.name}"
    git_config.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(git_config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    # Autouse setup precedes other per-test fixtures, so this teardown runs
    # after their servers, journals and worktrees have been closed. Retention
    # alone only removes passing tmp_paths; failed tests must release large state too.
    try:
        yield tmp_path
    finally:
        git_config.unlink(missing_ok=True)
        shutil.rmtree(git_config.with_name(git_config.name + ".home"), ignore_errors=True)
        shutil.rmtree(tmp_path, ignore_errors=True)


def git_home_argv() -> tuple[str, ...]:
    """An ``env`` prefix whose HOME holds only this test's Git configuration.

    Host scripts drop inherited ``GIT_*`` variables, so ``GIT_CONFIG_GLOBAL`` no longer reaches their Git;
    the user's own Git configuration must not reach it either.
    """
    config = os.environ.get("GIT_CONFIG_GLOBAL")
    if not config:
        return ()
    home = Path(config).with_name(Path(config).name + ".home")
    if not home.is_dir():
        (home / ".config").mkdir(parents=True)
        (home / ".gitconfig").symlink_to(config)
    return ("env", f"HOME={home}", f"XDG_CONFIG_HOME={home / '.config'}")


@pytest.fixture(autouse=True)
def local_git_isolation(isolated_dirs, monkeypatch):
    """Git on this computer starts with an empty readiness cache and reads only this test's Git configuration.

    The production environment keeps the Connector's HOME, so scripts would otherwise read the user's own
    configuration. A test that removes ``GIT_CONFIG_GLOBAL`` to manage the account configuration itself (through
    ``XDG_CONFIG_HOME``) still gets this test's HOME. Returns the production environment builder for tests of the
    allowlist itself.
    """
    from bat_agent_connector import local_git

    monkeypatch.setattr(local_git, "_CACHE", {})
    production = local_git.environment
    own_home = dict(item.split("=", 1) for item in git_home_argv()[1:])["HOME"]
    def environment(source=None):
        home = dict(item.split("=", 1) for item in git_home_argv()[1:]) or {"HOME": own_home}
        return {**production(source), **home}
    monkeypatch.setattr(local_git, "environment", environment)
    return production


@pytest.fixture
async def mock():
    m = MockBat()
    await m.start()
    yield m
    await m.stop()


def make_config(
    mock: MockBat, *, writes=False, orchestrate=False, tabs=False, fingerprint=None, safety=None, **host_extra
):
    host = {
        "url": mock.url,
        "fingerprint": fingerprint or mock.fingerprint,
        "token_ref": "env:BATC_TEST_TOKEN",
        "writes": writes,
        "orchestrate": orchestrate,
        "orchestrate_register_tabs": tabs,
        "orchestrate_max_sessions": 2,
        **host_extra,
    }
    return parse_config({"hosts": {"h1": host}, "safety": safety or {"write_min_interval_s": 60}})


@contextmanager
def controller_scope(journal, principal=None):
    """Explicit authenticated test caller; never infer identity from Fleet.actor."""
    principal = principal or api_auth.Principal("test-operator", frozenset(api_auth.SCOPES))
    value = controller_authority.binding(journal.db, principal)
    with controller_authority.use(value, journal):
        yield value


@pytest.fixture
def controller_context(tmp_path):
    """Opt-in authority backed by a real durable server identity, without legacy adoption."""
    # Journal must create its own private directory: pytest's existing Windows
    # temporary directory need not have the current-user owner/private DACL.
    journal = Journal(tmp_path / "test-controller" / "journal.db")
    try:
        with controller_scope(journal) as value:
            yield journal, value
    finally:
        journal.close()


@pytest.fixture
def fleet_factory(mock, controller_context):
    fleets = []

    def make(**kw):
        read_only = kw.pop("read_only", False)
        f = Fleet(make_config(mock, **kw), read_only=read_only, idle_timeout=0, actor="test")
        fleets.append(f)
        return f

    yield make


def adopt(session_id: str, *, host: str = "h1", cwd: str = "/srv/demo", authority=None,
          journal=None, **fields) -> None:
    """Record a mock session as one the connector created (registry creation record, start acknowledged).

    Pair it with ``managed_roots`` covering ``cwd`` (or a connector worktree ``cwd``) so the policy lets
    write tools drive it; without that the session stays a legacy boundary. The caller must
    activate controller_scope/controller_context or supply authority (and journal for PM membership).
    This helper only creates new proven fixture records; it never stamps raw legacy rows."""
    if authority is not None:
        with controller_authority.use(authority, journal):
            return adopt(session_id, host=host, cwd=cwd, **fields)
    registry.reserve(host, {"session_id": session_id, "cwd": cwd, "origin_cwd": fields.pop("origin_cwd", cwd),
                            **fields}, 32)
    registry.update(host, session_id, status="active")


@pytest.fixture(scope="session")
def checkpoint_repo_seed(tmp_path_factory, request):
    """Build the common two-commit history once; copies keep independent Git state."""
    repo = tmp_path_factory.mktemp("checkpoint-seed")
    request.addfinalizer(lambda: shutil.rmtree(repo, ignore_errors=True))

    return build_checkpoint_repo(repo)


def build_checkpoint_repo(repo):
    """Also support standalone desktop fixtures that run outside pytest."""
    repo = Path(repo)
    repo.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=repo.parent, prefix=".git-cfg-") as cfg_dir:
        git_config = Path(cfg_dir) / "gitconfig"
        git_config.write_text("")
        env = {
            **os.environ,
            "GIT_CONFIG_GLOBAL": str(git_config),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "dev",
            "GIT_AUTHOR_EMAIL": "dev@example.invalid",
            "GIT_COMMITTER_NAME": "dev",
            "GIT_COMMITTER_EMAIL": "dev@example.invalid",
        }

        def git(*args):
            subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=env)

        git("init", "--template=", "-q", "-b", "main")
        git("config", "user.email", "dev@example.invalid")
        git("config", "user.name", "dev")
        git("remote", "add", "origin", "https://github.example/o/r.git")
        for i in (1, 2):
            (repo / "notes.txt").write_text(f"v{i}\n")
            git("add", "notes.txt")
            git("commit", "-q", "-m", f"step {i}")
        # Consolidate six loose objects before copying this repository many times.
        git("repack", "-ad")
    return repo
