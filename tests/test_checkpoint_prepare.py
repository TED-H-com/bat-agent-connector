"""Checkpoint preparation: inherited Git state, the clone lock, and the isolated variant for Git on this computer."""
from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path

import pytest

from bat_agent_connector import checkpoints
from tests import test_checkpoints as producer
from tests.conftest import git_home_argv
from tests.test_checkpoints import LocalRunner, git, make_human, snapshot

daemon = producer.daemon
human = producer.human

SUFFIX = "0123456789ab"
# The SSH script before this change, rendered from fixed arguments: its bytes may differ only in the two lines below.
GOLDEN_ARGS = ("/srv/person/app", "/srv/managed/app-0a1b2c3d",
               "/srv/managed/app-0a1b2c3d/.bat-worktrees/batc-cp-0123456789ab", "batc/cp-0123456789ab", "a" * 40,
               "/srv/managed/app-0a1b2c3d.batc-tmp-0123456789ab")
GOLDEN = {False: "8d39ea4e773b2a0a068dc540ff27aed427b9ee55b7c58d66fe6bebef487b6761",
          True: "9d810973dca4834e482139575c4f38665659526fb7c6d345178afe6d5a3f1126"}
OLD_LOCK = ('if command -v flock >/dev/null 2>&1; then exec 9>"$dest.batc-lock"; flock -w 600 9 || '
            '{ echo "another prepare of $dest is still running" >&2; exit 75; }; fi')
NEW_LOCK = ('if command -v flock >/dev/null 2>&1; then test ! -L "$dest.batc-lock" || '
            '{ echo "lock path is a symbolic link: $dest.batc-lock" >&2; exit 3; }; exec 9>>"$dest.batc-lock"; '
            'flock -w 600 9 || { echo "another prepare of $dest is still running" >&2; exit 75; }; fi')
DROP_GIT_ENV = "for v in $(env | sed -n 's/^\\(GIT_[A-Za-z0-9_]*\\)=.*/\\1/p'); do unset \"$v\"; done"


@pytest.mark.parametrize("same_clone", [False, True])
def test_ssh_script_changes_only_the_lock_and_the_inherited_git_variables(same_clone):
    lines = checkpoints.prepare_script(*GOLDEN_ARGS, same_clone).split("\n")
    assert lines[1] == DROP_GIT_ENV and lines[4] == NEW_LOCK
    old = [*lines[:1], *lines[2:4], OLD_LOCK, *lines[5:]]
    assert hashlib.sha256("\n".join(old).encode()).hexdigest() == GOLDEN[same_clone]
    assert checkpoints.prepare_script(*GOLDEN_ARGS, same_clone, strict=False) == "\n".join(lines)
    strict = checkpoints.prepare_script(*GOLDEN_ARGS, same_clone, strict=True)
    assert "GIT_CONFIG_GLOBAL=/dev/null" in strict and "CHECKPOINT_FILTER_UNSUPPORTED" in strict
    assert "GIT_CONFIG_GLOBAL=/dev/null" not in "\n".join(lines)


def paths(tmp_path, human):
    managed = tmp_path / "managed"
    managed.mkdir(exist_ok=True)
    dest = Path(checkpoints.clone_path(str(managed), "test-host", str(human)))
    return dest, dest / f".bat-worktrees/batc-cp-{SUFFIX}", f"{dest}.batc-tmp-{SUFFIX}"


def hook(directory: Path, marker: Path, name: str = "post-checkout") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    program = directory / name
    program.write_text(f'#!/bin/sh\necho "{name} $*" >> "{marker}"\n' + ("exec cat\n" if name == "smudge" else ""))
    program.chmod(0o755)
    return program


async def test_inherited_git_variables_never_reach_the_person_repository(tmp_path, checkpoint_repo_seed):
    """A login shell or the Connector's own environment can carry GIT_DIR, GIT_INDEX_FILE or configuration."""
    human = make_human(tmp_path, checkpoint_repo_seed)
    before = snapshot(human)
    dest, worktree, staging = paths(tmp_path, human)
    head = git(human, "rev-parse", "HEAD")
    marker = tmp_path / "ran"
    hooks = tmp_path / "configured-hooks"
    hook(hooks, marker)
    script = checkpoints.prepare_script(str(human), str(dest), str(worktree), f"batc/cp-{SUFFIX}", head, staging)
    inherited = (f"GIT_DIR={human / '.git'}", f"GIT_INDEX_FILE={human / '.git' / 'index'}",
                 f"GIT_CONFIG_PARAMETERS='core.hookspath'='{hooks}'")
    argv = (*(git_home_argv() or ("env",)), *inherited, "sh", "-c", script)
    out = await checkpoints._run(argv, None)
    assert out.split("\n") == [head, "0"]
    assert snapshot(human) == before
    assert git(worktree, "rev-parse", "HEAD") == head and git(dest, "config", "--get", "batc.source") == str(human)
    assert not marker.exists()


@pytest.mark.parametrize("kind", ["file", "symlink"])
async def test_clone_lock_is_never_truncated_and_never_follows_a_link(tmp_path, checkpoint_repo_seed, kind):
    human = make_human(tmp_path, checkpoint_repo_seed)
    dest, worktree, staging = paths(tmp_path, human)
    lock = Path(f"{dest}.batc-lock")
    outside = tmp_path / "outside.txt"
    outside.write_text("unrelated content\n")
    if kind == "symlink":
        lock.symlink_to(outside)
    else:
        lock.write_text("earlier lock holder\n")
    head = git(human, "rev-parse", "HEAD")
    script = checkpoints.prepare_script(str(human), str(dest), str(worktree), f"batc/cp-{SUFFIX}", head, staging)
    if kind == "symlink":
        with pytest.raises(checkpoints.GitCommandFailed, match="symbolic link"):
            await LocalRunner().run("test-host", script)
        assert not dest.exists() and lock.is_symlink()
    else:
        assert (await LocalRunner().run("test-host", script)).split("\n") == [head, "0"]
        assert lock.read_text() == "earlier lock holder\n"
    assert outside.read_text() == "unrelated content\n"


async def test_isolated_preparation_requires_flock(tmp_path, checkpoint_repo_seed):
    human = make_human(tmp_path, checkpoint_repo_seed)
    dest, worktree, staging = paths(tmp_path, human)
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("env", "sed", "dirname", "mkdir", "git", "grep", "mv", "tr", "wc"):
        (tools / name).symlink_to(shutil.which(name))
    head = git(human, "rev-parse", "HEAD")
    script = checkpoints.prepare_script(str(human), str(dest), str(worktree), f"batc/cp-{SUFFIX}", head, staging,
                                        strict=True)
    with pytest.raises(checkpoints.GitCommandFailed, match="flock is required"):
        await checkpoints._run(("env", "-i", f"HOME={tmp_path}", f"PATH={tools}", "/bin/sh", "-c", script), None)
    assert not dest.exists() and not Path(staging).exists()


class ComputerRunner(LocalRunner):
    """The fixture shell runner, with the frozen binding of a host whose Git runs on this computer."""

    def execution_binding(self, host):
        return {"transport": "local"}


@pytest.mark.parametrize("program", ["hook", "template", "fsmonitor", "filter"])
async def test_isolated_preparation_runs_no_configured_program(daemon, human, mock, tmp_path, program):
    marker = tmp_path / "ran"
    if program == "filter":  # Git LFS and similar tools are configured as filters named in .gitattributes
        (human / ".gitattributes").write_text("*.txt filter=probe\n")
        git(human, "add", ".gitattributes")
        git(human, "-c", "user.name=dev", "-c", "user.email=dev@example.invalid", "commit", "-q", "-m", "attributes")
    cp = await producer.make_checkpoint(daemon)
    before = snapshot(human)
    configs = {
        "hook": f"[core]\n\thooksPath = {hook(tmp_path / 'hooks', marker).parent}\n",
        "template": f"[init]\n\ttemplateDir = {hook(tmp_path / 'template' / 'hooks', marker).parent.parent}\n",
        "fsmonitor": f"[core]\n\tfsmonitor = {hook(tmp_path / 'fsmonitor', marker, 'query')}\n",
        "filter": f"[filter \"probe\"]\n\tsmudge = {hook(tmp_path / 'filter', marker, 'smudge')}\n\tclean = cat\n",
    }
    account = Path(os.environ["GIT_CONFIG_GLOBAL"])
    runner = ComputerRunner()
    daemon.ops.context["git_runner"] = runner
    account.write_text(configs[program])
    try:
        op = await producer.run(daemon, "checkpoint.continue", {"checkpoint_id": cp["checkpoint_id"]},
                                {"instructions": "Continue from this version"})
    finally:
        account.write_text("")
    assert not marker.exists(), marker.read_text()
    assert snapshot(human) == before
    prepared = [script for script in runner.scripts if "worktree add --quiet" in script]
    assert prepared and all("GIT_CONFIG_GLOBAL=/dev/null" in script for script in prepared)
    if program == "filter":
        assert op["status"] == "failed" and op["error_code"] == "CHECKPOINT_FILTER_UNSUPPORTED", op
        assert "placeholder files" in op["status_reason"]
        assert not list((tmp_path / "managed").glob("*/.bat-worktrees/batc-cp-*"))
    else:
        assert op["status"] == "succeeded", (op["error_code"], op["status_reason"])


async def test_ssh_host_preparation_keeps_the_account_configuration(daemon, human, mock):
    cp = await producer.make_checkpoint(daemon)
    runner = daemon.ops.context["git_runner"]
    op = await producer.run(daemon, "checkpoint.continue", {"checkpoint_id": cp["checkpoint_id"]},
                            {"instructions": "Continue from this version"})
    assert op["status"] == "succeeded", (op["error_code"], op["status_reason"])
    prepared = [script for script in runner.scripts if "worktree add --quiet" in script]
    assert prepared and not any("GIT_CONFIG_GLOBAL=/dev/null" in script for script in prepared)
