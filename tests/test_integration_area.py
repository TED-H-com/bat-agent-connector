"""Integration area scripts: SSH bytes unchanged; on this computer one script at a time per area, across processes."""
from __future__ import annotations

import fcntl
import hashlib
import os
from types import SimpleNamespace

import pytest

from bat_agent_connector import checkpoints, host_git, integration
from bat_agent_connector import pr_publication_host as publication
from bat_agent_connector.config import parse_config
from tests.conftest import git_home_argv

BASE = {"url": "wss://127.0.0.1:9876/", "fingerprint": "aa" * 32, "token_ref": "env:FIXTURE_TOKEN"}
OP = "op_" + "1" * 32
DIGEST = "d" * 64
# Rendered before the area lock existed, from the arguments below.
GOLDEN = {
    "prelude": "4deaeb4db00080f9077cb7be19951f4e063e26b851a31f8ce70bcf1f75e123eb",
    "create": "ae767af10ec012e33787f4632bc621dc8a2e1e24e2a29618a49e436c96eecafb",
    "push": "7e9991c34a232117628008f789c81f4a87b4f7ea643302c9811d4a5108fe3d4c",
    "readback": "27273c13408e93c5b118d223e47a7366b441b11769abbdd5dcc03122678fd74e",
    "publication_readback": "519170c0bb3ac8cef4e8e8aa2d78ba89d2e0b9b432ecefb3fdc00edf054edf14",
    "publication_prepare_head": "7a02a696a3516d8949d52eae4c9f9e3963706591d3b8f0450d1a084995a28e69",
}


def area_for(mode, root="/srv/managed"):
    cfg = parse_config({"hosts": {"h1": {**BASE, "git": mode, "managed_roots": [str(root)]}},
                        "github": {"token_ref": "env:FIXTURE_GH", "repos": [{"repository": "o/r", "integrate": {
                            "hosts": ["h1"], "remote_url": "https://github.com/o/r.git"}}]}})
    runner = host_git.HostGitRunner(cfg, {"h1": "h1-bat"} if mode == "ssh" else {})
    ops = SimpleNamespace(context={"fleet": SimpleNamespace(config=cfg), "git_runner": runner})
    return integration.Area(ops, cfg.github.repos["o/r"], "h1")


def scripts(area):
    return {
        "prelude": area.prelude("check", "1" * 12, "feature-1"),
        "create": area.create(),
        "push": integration.push_script(area, "1" * 12, "feature-1", "b" * 40, "c" * 40),
        "readback": integration.readback_script(area, "1" * 12, "feature-1", "b" * 40, "c" * 40),
        "publication_readback": publication.readback(area, OP, DIGEST),
        "publication_prepare_head": publication._prefix(area, "publication-prepare", OP, DIGEST) + area.create(),
    }


def test_ssh_area_scripts_are_unchanged():
    area = area_for("ssh")
    assert area.local is False
    rendered = scripts(area)
    assert {name: hashlib.sha256(text.encode()).hexdigest() for name, text in rendered.items()} == GOLDEN
    assert not any("batc-area.lock" in text or "8>&-" in text for text in rendered.values())


def test_local_area_scripts_lock_the_area_and_keep_the_lock_from_git():
    area = area_for("local")
    assert area.local is True
    rendered = scripts(area)
    assert all(text.count('"$@" 8>&-; }') == 2 for name, text in rendered.items() if name != "create")
    assert rendered["readback"].count("area_busy=running\n") == 1
    assert rendered["publication_readback"].count("area_busy=unresolved\n") == 1
    assert "area_busy=" not in rendered["push"]


async def run(script):
    return await checkpoints._run((*git_home_argv(), "sh", "-c", script), None)


@pytest.fixture
def local_area(tmp_path):
    root = tmp_path / "managed"
    root.mkdir()
    area = area_for("local", os.path.realpath(root))
    return area


async def test_another_process_holding_the_area_blocks_every_script(local_area, monkeypatch):
    area = local_area
    out = await run(area.prelude("preview-prepare", "1" * 12, "feature-1") + area.create())
    assert out.startswith("gitver ")
    monkeypatch.setattr(integration, "AREA_LOCK_WAIT_S", 0)
    lock = os.path.join(area.path, "repo.git", "batc-area.lock")
    check = area.prelude("check", "2" * 12, "feature-1") + "ident\necho checked\n"
    fd = os.open(lock, os.O_WRONLY | os.O_APPEND)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with pytest.raises(checkpoints.GitCommandFailed, match="still running"):
            await run(check)
        readback = integration.readback_script(area, "3" * 12, "feature-1", "b" * 40, "c" * 40)
        assert await run(readback) == "running"
        assert await run(publication.readback(area, OP, DIGEST)) == "unresolved"
    finally:
        os.close(fd)
    assert await run(check) == "checked"


async def test_area_lock_that_is_a_link_is_refused(local_area, tmp_path):
    area = local_area
    await run(area.prelude("preview-prepare", "1" * 12, "feature-1") + area.create())
    outside = tmp_path / "outside.txt"
    outside.write_text("unrelated content\n")
    lock = os.path.join(area.path, "repo.git", "batc-area.lock")
    os.unlink(lock)
    os.symlink(outside, lock)
    assert await run(area.prelude("check", "2" * 12, "feature-1") + "ident\necho checked\n") == (
        "error CLONE_CONFIG_TAMPERED links")
    assert outside.read_text() == "unrelated content\n"
