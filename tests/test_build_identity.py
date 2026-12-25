import importlib.util
import json
import shutil
import subprocess
import sys
import tarfile
import time
import zipfile
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from bat_agent_connector import __version__, build_identity
from bat_agent_connector.update_install import digest_files, package_files, verify_source_package
from bat_agent_connector.update_release import UpdateError
from tests.package_build import _build, _build_env, _command, _source_repo


@pytest.mark.parametrize("doc,source,commit", [
    ({"url": "https://example.invalid/repository", "vcs_info": {"vcs": "git", "commit_id": "a" * 40}}, "vcs", "a" * 40),
    (None, "package", None),
    ({"dir_info": {"editable": True}}, "package", None),
    ({"vcs_info": {"vcs": "git", "commit_id": "not a hash"}}, "vcs", None),
])
def test_installed_provenance(monkeypatch, doc, source, commit):
    monkeypatch.setattr(build_identity.metadata, "distribution", lambda name: SimpleNamespace(
        locate_file=lambda file: Path(build_identity.__file__).parent,
        read_text=lambda file: json.dumps(doc) if doc else None))
    # Even an installed Git distribution must never inspect/run Git in a checkout.
    import subprocess
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("runtime invoked a process"))
    assert build_identity._read_build_identity() == {"version": __version__, "commit": commit, "source": source}


@pytest.mark.parametrize("same_package", [True, False])
def test_provenance_belongs_to_running_package(monkeypatch, tmp_path, same_package):
    installed = tmp_path / "installed" / "bat_agent_connector"
    running = installed if same_package else tmp_path / "checkout" / "bat_agent_connector"
    installed.mkdir(parents=True)
    running.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(build_identity, "__file__", str(running / "build_identity.py"))
    monkeypatch.setattr(build_identity.metadata, "distribution", lambda name: SimpleNamespace(
        locate_file=lambda file: installed,
        read_text=lambda file: json.dumps({"vcs_info": {"vcs": "git", "commit_id": "a" * 40}})))
    assert build_identity._read_build_identity() == {
        "version": __version__, "commit": "a" * 40 if same_package else None,
        "source": "vcs" if same_package else "package"}


@pytest.mark.parametrize("value,valid", [
    ("a" * 40, True), ("a" * 64, True), ("a" * 7, False),
    ("a" * 41, False), ("a" * 63, False), ("a" * 65, False), ("A" * 40, False),
])
def test_one_full_commit_format(value, valid):
    assert build_identity._commit(value) == (value if valid else None)


def test_bundled_provenance(monkeypatch, tmp_path):
    monkeypatch.setattr(build_identity.sys, "frozen", True, raising=False)
    monkeypatch.setattr(build_identity, "__file__", str(tmp_path / "build_identity.py"))
    (tmp_path / "build-info.json").write_text(json.dumps({"commit": "b" * 40}))
    assert build_identity._read_build_identity() == {"version": __version__, "commit": "b" * 40, "source": "bundled"}
    (tmp_path / "build-info.json").unlink()
    assert build_identity._read_build_identity()["commit"] is None
    assert build_identity._read_build_identity()["source"] == "bundled"


def _installed_identity(artifact, directory, *, frozen=False, shadow=None, commit=None):
    """An offline, dependency-free install; the resolver itself only needs stdlib."""
    env = _build_env(directory, commit)
    target = directory / "installed"
    _command(["uv", "venv", "--python", sys.executable, "--no-python-downloads", str(target)],
             cwd=directory, env=env)
    python = target / "bin" / "python"
    started = time.perf_counter()
    _command(["uv", "pip", "install", "--python", str(python), "--offline", "--no-deps", str(artifact)],
             cwd=directory, env=env)
    if str(artifact).startswith("git+"):
        print(f"REAL VCS BUILD+INSTALL: {time.perf_counter() - started:.3f}s", flush=True)
    script = (
        "import json, subprocess, sys; "
        + (f"sys.path.insert(0, {str(shadow)!r}); " if shadow else "")
        + ("sys.frozen = True; " if frozen else "")
        + "from bat_agent_connector.build_identity import build_identity; "
        "subprocess.run = lambda *a, **kw: (_ for _ in ()).throw(AssertionError('runtime process')); "
        "print(json.dumps(build_identity()))"
    )
    # Isolated mode and an unrelated cwd keep the build checkout off sys.path.
    return json.loads(_command([str(python), "-I", "-c", script], cwd=directory, env=env))


def test_offline_wheel_keeps_candidate_commit(clean_wheel, tmp_path):
    directory, repo, head, wheel = clean_wheel
    assert _installed_identity(wheel, tmp_path) == {
        "version": __version__, "commit": head, "source": "package"}
    with zipfile.ZipFile(wheel) as archive:
        assert archive.namelist().count("bat_agent_connector/skill/build-info.json") == 1
        assert json.loads(archive.read("bat_agent_connector/skill/build-info.json")) == {"commit": head}
        assert archive.read("bat_agent_connector/skill/SKILL.md") == (
            repo / "skills/bat-agent-connector/SKILL.md"
        ).read_bytes()
    assert not (repo / "src/bat_agent_connector/build-info.json").exists()
    assert _command(["git", "status", "--porcelain"], cwd=repo, env=_build_env(directory)) == ""


def test_loaded_wheel_snapshot_keeps_embedded_provenance_after_metadata_changes(clean_wheel, tmp_path):
    _, _, head, wheel = clean_wheel
    assert _installed_identity(wheel, tmp_path)["commit"] == head
    # Mutate only a real hook-produced file after import, before the first call.
    # The resolver must read it afresh; the loaded identity must keep its snapshot.
    script = """
import json
from pathlib import Path
from bat_agent_connector import build_identity as identity
Path(identity.__file__).with_name('skill').joinpath('build-info.json').write_text(json.dumps({'commit': None}))
print(json.dumps({'loaded': identity.build_identity(), 'read': identity._read_build_identity()}))
"""
    observed = json.loads(_command([str(tmp_path / "installed/bin/python"), "-I", "-c", script],
                                  cwd=tmp_path, env=_build_env(tmp_path)))
    assert observed["loaded"] == {"version": __version__, "commit": head, "source": "package"}
    assert observed["read"] == {"version": __version__, "commit": None, "source": "package"}


@pytest.mark.parametrize("tamper", [None, "wrong-commit", "null", "malformed", "extra-field", "extra-file", "source-file", "symlink"])
def test_update_source_verification_accepts_only_producer_provenance(clean_wheel, tmp_path, tamper):
    _, repo, head, wheel = clean_wheel
    assert _installed_identity(wheel, tmp_path)["commit"] == head
    package = next((tmp_path / "installed/lib").glob("python*/site-packages/bat_agent_connector"))
    info = package / "skill/build-info.json"
    original_files = package_files(package)
    assert "build-info.json" not in original_files
    # Mutate a real hook-produced record only for rejection cases; no metadata
    # fixture stands in for the producer.
    if tamper == "wrong-commit":
        doc = json.loads(info.read_text())
        doc["commit"] = "0" * 40
        info.write_text(json.dumps(doc))
    elif tamper == "null":
        info.write_text(json.dumps({"commit": None}))
    elif tamper == "malformed":
        info.write_text("{")
    elif tamper == "extra-field":
        doc = json.loads(info.read_text())
        doc["unexpected"] = True
        info.write_text(json.dumps(doc))
    elif tamper == "extra-file":
        (package / "unexpected.json").write_text("{}")
    elif tamper == "source-file":
        with (package / "__init__.py").open("a") as stream:
            stream.write("\n# Changed after installation\n")
    elif tamper == "symlink":
        target = tmp_path / "original-build-info.json"
        info.rename(target)
        info.symlink_to(target)
    if tamper in {"wrong-commit", "null", "malformed", "extra-field"}:
        assert digest_files(package_files(package)) == digest_files(original_files)
    if tamper is None:
        verify_source_package(repo / "src/bat_agent_connector", package, head)
    else:
        code = "installed_identity_mismatch" if tamper in {"wrong-commit", "null", "malformed", "extra-field"} else (
            "package_symlink_refused" if tamper == "symlink" else "installed_source_mismatch")
        with pytest.raises(UpdateError, match=code):
            verify_source_package(repo / "src/bat_agent_connector", package, head)


@pytest.mark.parametrize("mode,override", [
    ("dirty", None), ("override", "HEAD"), ("malformed", "not-a-commit"),
    ("too-long", "b" * 64), ("no-git", None), ("archive-override", "b" * 40),
    ("staged", None), ("deleted", None), ("dirty-override", "b" * 40),
    ("uv-marker", None), ("nonempty-marker", None), ("extra-with-marker", None),
    ("untracked-package", None), ("untracked-other", None), ("ignored", None),
])
def test_wheel_build_commit_sources(tmp_path, mode, override):
    repo, head = _source_repo(tmp_path, mode)
    if mode == "override":
        override = head.upper()  # A valid, matching override is normalized.
    if mode in {"dirty", "staged", "dirty-override"}:
        with (repo / "README.md").open("a") as stream:
            stream.write("\nA tracked change after the candidate commit.\n")
    if mode == "staged":
        _command(["git", "add", "README.md"], cwd=repo, env=_build_env(tmp_path))
    if mode == "deleted":
        (repo / "src/bat_agent_connector/cli.py").unlink()
    if mode in {"uv-marker", "nonempty-marker", "extra-with-marker"}:
        (repo / ".ok").write_bytes(b"extra" if mode == "nonempty-marker" else b"")
        if mode == "extra-with-marker":
            (repo / "other").touch()
    if mode in {"untracked-package", "untracked-other", "ignored"}:
        relative = {"untracked-package": "src/bat_agent_connector/untracked.py",
                    "untracked-other": "untracked.txt", "ignored": "__pycache__/fixture.pyc"}[mode]
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture\n")
    if mode in {"no-git", "archive-override"}:
        shutil.rmtree(repo / ".git")
    wheel = _build(repo, tmp_path, commit=override)
    expected = {"dirty": None, "staged": None, "deleted": None, "dirty-override": None,
                "untracked-package": None, "untracked-other": None,
                "nonempty-marker": None, "extra-with-marker": None,
                "no-git": None, "override": head,
                "archive-override": "b" * 40}.get(mode, head)
    assert _installed_identity(wheel, tmp_path) == {
        "version": __version__, "commit": expected, "source": "package"}


def test_clean_checkout_rejects_mismatching_override(tmp_path):
    repo, head = _source_repo(tmp_path, "mismatching candidate override")
    override = "b" * 40 if head != "b" * 40 else "c" * 40
    wheel = _build(repo, tmp_path, commit=override)
    with zipfile.ZipFile(wheel) as archive:
        assert json.loads(archive.read("bat_agent_connector/skill/build-info.json")) == {"commit": None}
    assert _installed_identity(wheel, tmp_path) == {
        "version": __version__, "commit": None, "source": "package"}


@pytest.mark.parametrize("dirty", [False, True])
def test_editable_install_keeps_source_and_package_resolution(tmp_path, dirty):
    repo, _ = _source_repo(tmp_path, f"editable dirty={dirty}")
    if dirty:
        with (repo / "README.md").open("a") as stream:
            stream.write("\nAn existing local edit.\n")
    env = _build_env(tmp_path)
    before_status = _command(["git", "status", "--porcelain"], cwd=repo, env=env)

    def source_files():
        # Normal Python import caches are not source or provenance writes.
        return {str(path.relative_to(repo)): path.read_bytes() for path in repo.rglob("*")
                if path.is_file() and ".git" not in path.relative_to(repo).parts
                and "__pycache__" not in path.parts}

    before_files = source_files()
    target = tmp_path / "editable-env"
    _command(["uv", "venv", "--python", sys.executable, "--no-python-downloads", str(target)],
             cwd=tmp_path, env=env)
    python = target / "bin" / "python"
    _command(["uv", "pip", "install", "--python", str(python), "--offline", "--no-deps",
              "--editable", str(repo)], cwd=tmp_path, env=env)
    script = """
import json
import subprocess
import sysconfig
from importlib import metadata
from pathlib import Path
import bat_agent_connector
from bat_agent_connector.build_identity import build_identity
subprocess.run = lambda *a, **kw: (_ for _ in ()).throw(AssertionError('runtime process'))
site = Path(sysconfig.get_path('purelib'))
package = site / 'bat_agent_connector'
distribution = metadata.distribution('bat-agent-connector')
print(json.dumps({
    'identity': build_identity(),
    'import_path': str(Path(bat_agent_connector.__file__).resolve()),
    'distribution_package': str(Path(distribution.locate_file('bat_agent_connector')).resolve()),
    'site_package': str(package),
    'package_files': sorted(str(p.relative_to(site)) for p in package.rglob('*')),
    'package_directory_exists': package.exists(),
    'direct_url': json.loads(distribution.read_text('direct_url.json')),
    'pth_files': {p.name: p.read_text() for p in site.glob('*bat_agent_connector*.pth')},
}))
"""
    facts = json.loads(_command([str(python), "-I", "-c", script], cwd=tmp_path, env=env))
    facts["status_before"] = before_status
    facts["status_after"] = _command(["git", "status", "--porcelain"], cwd=repo, env=env)
    facts["bytecode_caches"] = sorted(str(p.relative_to(repo)) for p in repo.rglob("__pycache__"))
    print("REAL EDITABLE " + json.dumps(facts, sort_keys=True), flush=True)
    assert facts["identity"] == {"version": __version__, "commit": None, "source": "package"}
    assert facts["import_path"] == str(repo / "src/bat_agent_connector/__init__.py")
    assert facts["distribution_package"] != str(repo / "src/bat_agent_connector")
    assert facts["direct_url"]["dir_info"]["editable"] is True
    assert facts["status_after"] == before_status == ("M README.md" if dirty else "")
    assert source_files() == before_files
    assert not (repo / "src/bat_agent_connector/build-info.json").exists()
    assert facts["package_files"] == []
    assert facts["package_directory_exists"] is False


@pytest.mark.parametrize("dirty", [False, True])
def test_sdist_preserves_provenance_without_borrowing_an_enclosing_checkout(tmp_path, dirty):
    repo, head = _source_repo(tmp_path, f"sdist dirty={dirty}")
    if dirty:
        (repo / "README.md").write_text("Changed tracked content\n")
    sdist = _build(repo, tmp_path, "sdist")
    with tarfile.open(sdist) as archive:
        names = archive.getnames()
        assert sum(name.endswith("src/bat_agent_connector/build-info.json") for name in names) == 1
        assert any(name.endswith("hatch_build.py") for name in names)
        assert any(name.endswith("skills/bat-agent-connector/SKILL.md") for name in names)
        info = next(name for name in names if name.endswith("src/bat_agent_connector/build-info.json"))
        sdist_commit = json.loads(archive.extractfile(info).read())["commit"]
    # First exercise the real frontend's sdist extraction, then extract the same
    # producer archive under an unrelated Git checkout. Neither may relabel it.
    wheel = _build(sdist, tmp_path)
    with zipfile.ZipFile(wheel) as archive:
        assert "bat_agent_connector/build-info.json" not in archive.namelist()
        assert json.loads(archive.read("bat_agent_connector/skill/build-info.json"))["commit"] == sdist_commit
        assert archive.read("bat_agent_connector/skill/SKILL.md") == (
            repo / "skills/bat-agent-connector/SKILL.md"
        ).read_bytes()
        from_sdist = set(archive.namelist())
    direct_output = tmp_path / "direct-build"
    direct_output.mkdir()
    direct_wheel = _build(repo, direct_output)
    with zipfile.ZipFile(direct_wheel) as archive:
        assert set(archive.namelist()) == from_sdist
    assert _installed_identity(wheel, tmp_path) == {
        "version": __version__, "commit": None if dirty else head, "source": "package"}
    foreign = tmp_path / "foreign-checkout"
    foreign.mkdir()
    (foreign / "marker").write_text("Unrelated repository\n")
    env = _build_env(tmp_path)
    for args in (["git", "init", "-q"], ["git", "add", "marker"],
                 ["git", "-c", "user.name=Build Fixture", "-c", "user.email=build@example.invalid",
                  "commit", "-qm", "unrelated candidate"]):
        _command(args, cwd=foreign, env=env)
    with tarfile.open(sdist) as archive:
        # Owned producer output only; require regular files/directories contained
        # in the extraction root on both supported Python versions.
        for member in archive.getmembers():
            assert member.isfile() or member.isdir()
            assert (foreign / member.name).resolve().is_relative_to(foreign.resolve())
        archive.extractall(foreign, **({"filter": "data"} if hasattr(tarfile, "data_filter") else {}))
    extracted = next(foreign.glob("bat_agent_connector-*"))
    nested = tmp_path / "nested-build"
    nested.mkdir()
    nested_wheel = _build(extracted, nested)
    assert _installed_identity(nested_wheel, nested) == {
        "version": __version__, "commit": None if dirty else head, "source": "package"}


def test_frozen_resolver_does_not_read_wheel_skill_metadata(clean_wheel, tmp_path):
    _, _, head, wheel = clean_wheel
    assert _installed_identity(wheel, tmp_path, frozen=True) == {
        "version": __version__, "commit": None, "source": "bundled"}


def test_sdist_cannot_be_relabelled_by_a_different_override(clean_wheel, tmp_path):
    _, repo, _, _ = clean_wheel
    sdist = _build(repo, tmp_path, "sdist")
    wheel = _build(sdist, tmp_path, commit="b" * 40)
    assert _installed_identity(wheel, tmp_path) == {
        "version": __version__, "commit": None, "source": "package"}


def test_embedded_identity_cannot_identify_a_different_copy(clean_wheel, tmp_path):
    _, _, _, wheel = clean_wheel
    shadow = tmp_path / "different-copy"
    with zipfile.ZipFile(wheel) as archive:
        for name in archive.namelist():
            if name.startswith("bat_agent_connector/"):
                archive.extract(name, shadow)
    # The other copy has real embedded metadata too. The installed distribution
    # (whose dist-info is deliberately not copied) still must not identify code
    # imported from that different package path.
    assert _installed_identity(wheel, tmp_path, shadow=shadow) == {
        "version": __version__, "commit": None, "source": "package"}


@pytest.mark.parametrize("conflict", [False, True])
def test_real_vcs_install_reconciles_embedded_identity(tmp_path, conflict):
    repo, head = _source_repo(tmp_path, f"VCS conflict={conflict}")
    source_commit = head
    if conflict:
        # Preserve a real producer's sdist provenance in a later Git snapshot.
        # This creates two known, different identities without hand-written
        # metadata or relying on the now-rejected checkout override mismatch.
        sdist = _build(repo, tmp_path, "sdist")
        with tarfile.open(sdist) as archive:
            prefix = archive.getnames()[0].split("/")[0]
            for relative in ("PKG-INFO", "src/bat_agent_connector/build-info.json"):
                (repo / relative).write_bytes(archive.extractfile(f"{prefix}/{relative}").read())
        env = _build_env(tmp_path)
        _command(["git", "add", "PKG-INFO", "src/bat_agent_connector/build-info.json"], cwd=repo, env=env)
        _command(["git", "-c", "user.name=Build Fixture", "-c", "user.email=build@example.invalid",
                  "commit", "-qm", "version the producer's sdist export"], cwd=repo, env=env)
        head = _command(["git", "rev-parse", "HEAD"], cwd=repo, env=env)
        assert head != source_commit
    # uv, not the fixture, writes PEP 610 direct_url.json. Any embedded metadata
    # must likewise come from the actual Hatch build, including the conflict.
    identity = _installed_identity(f"git+{repo.as_uri()}@{head}", tmp_path)
    site = next((tmp_path / "installed/lib").glob("python*/site-packages"))
    assert json.loads((site / "bat_agent_connector/skill/build-info.json").read_text()) == {"commit": source_commit}
    direct_url = next(site.glob("bat_agent_connector-*.dist-info/direct_url.json"))
    assert json.loads(direct_url.read_text())["vcs_info"]["commit_id"] == head
    assert identity == {"version": __version__, "commit": None if conflict else head, "source": "vcs"}


def test_loaded_identity_returns_copies_and_keeps_its_original_provenance(monkeypatch):
    original = build_identity.build_identity()
    monkeypatch.setattr(build_identity, "_read_build_identity", lambda: pytest.fail("read installation after startup"))
    changed = build_identity.build_identity()
    changed.update(version="999.0.0", commit="a" * 40, source="vcs")
    assert build_identity.build_identity() == original


def test_unknown_loaded_commit_stays_unknown_when_metadata_later_appears(monkeypatch):
    distribution = SimpleNamespace(
        locate_file=lambda file: Path(build_identity.__file__).parent,
        read_text=lambda file: None)
    monkeypatch.setattr(build_identity.metadata, "distribution", lambda name: distribution)
    spec = importlib.util.spec_from_file_location("bat_agent_connector._identity_fixture", build_identity.__file__)
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    original = loaded.build_identity()
    assert original == {"version": __version__, "commit": None, "source": "package"}
    distribution.read_text = lambda file: json.dumps({"vcs_info": {"vcs": "git", "commit_id": "a" * 40}})
    assert loaded._read_build_identity()["commit"] == "a" * 40
    assert loaded.build_identity() == original


@pytest.mark.parametrize("relative", ["skill/build-info.json", "__init__.py"])
def test_mutable_installs_do_not_share_files_with_each_other_or_the_cache(clean_wheel, tmp_path, relative):
    _, _, head, wheel = clean_wheel
    expected = {"version": __version__, "commit": head, "source": "package"}
    environments = []
    for name in ("first", "second"):
        directory = tmp_path / name
        directory.mkdir()
        assert _installed_identity(wheel, directory) == expected
        environments.append(next((directory / "installed/lib").glob("python*/site-packages/bat_agent_connector")))
    first, second = (package / relative for package in environments)
    original = first.read_bytes()
    assert first.stat().st_nlink == second.stat().st_nlink == 1
    assert not first.samefile(second)
    # Mutate real producer output exactly as the snapshot/tamper cases do.
    first.write_bytes(b'{"commit": null}' if relative == "skill/build-info.json" else original + b"\n# changed\n")
    assert second.read_bytes() == original
    third = tmp_path / "third"
    third.mkdir()
    assert _installed_identity(wheel, third) == expected
    installed = next((third / "installed/lib").glob("python*/site-packages/bat_agent_connector"))
    assert (installed / relative).read_bytes() == original


def test_update_source_verification_tolerates_legacy_location(clean_wheel, tmp_path):
    _, repo, head, wheel = clean_wheel
    with zipfile.ZipFile(wheel) as archive:
        archive.extractall(tmp_path)
    package = tmp_path / "bat_agent_connector"
    (package / "skill/build-info.json").rename(package / "build-info.json")
    verify_source_package(repo / "src/bat_agent_connector", package, head)
    (package / "build-info.json").write_text(json.dumps({"commit": None}))
    with pytest.raises(UpdateError, match="installed_identity_mismatch"):
        verify_source_package(repo / "src/bat_agent_connector", package, head)


def _load_hook(monkeypatch):
    if importlib.util.find_spec("hatchling") is None:
        interface = ModuleType("hatchling.builders.hooks.plugin.interface")
        interface.BuildHookInterface = object
        for name, module in (
            ("hatchling", ModuleType("hatchling")),
            ("hatchling.builders", ModuleType("hatchling.builders")),
            ("hatchling.builders.hooks", ModuleType("hatchling.builders.hooks")),
            ("hatchling.builders.hooks.plugin", ModuleType("hatchling.builders.hooks.plugin")),
            ("hatchling.builders.hooks.plugin.interface", interface),
        ):
            monkeypatch.setitem(sys.modules, name, module)
    path = Path(__file__).resolve().parents[1] / "hatch_build.py"
    spec = importlib.util.spec_from_file_location("test_hatch_build_hook", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_managed_runtime_builder():
    path = Path(__file__).resolve().parents[1] / "desktop/scripts/build-managed-runtime.py"
    spec = importlib.util.spec_from_file_location("test_managed_runtime_builder", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("mode", [
    "clean",
    "tracked-change",
    "untracked",
    "untracked-hidden",
    "ignored",
    "ignored-hidden",
    "override-equal",
    "override-different",
    "not-a-checkout",
    "not-a-checkout-override",
])
def test_managed_runtime_build_commit_parity_with_hook(tmp_path, monkeypatch, mode):
    for key in ("BATC_BUILD_COMMIT", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        monkeypatch.delenv(key, raising=False)
    hook = _load_hook(monkeypatch)
    builder = _load_managed_runtime_builder()
    repo, head = _source_repo(tmp_path, mode)
    other = "b" * 40 if head != "b" * 40 else "c" * 40
    if mode in {"untracked-hidden", "ignored-hidden"}:
        _command(["git", "-C", str(repo), "config", "status.showUntrackedFiles", "no"],
                 cwd=tmp_path, env=_build_env(tmp_path))
    if mode == "tracked-change":
        with (repo / "README.md").open("a") as stream:
            stream.write("\nTracked change.\n")
    elif mode in {"untracked", "untracked-hidden"}:
        (repo / "untracked.txt").write_text("untracked\n")
    elif mode in {"ignored", "ignored-hidden"}:
        cache = repo / "__pycache__"
        cache.mkdir()
        (cache / ("x.pyc" if mode == "ignored-hidden" else "fixture.pyc")).write_text("ignored\n")
    elif mode == "override-equal":
        monkeypatch.setenv("BATC_BUILD_COMMIT", head)
    elif mode == "override-different":
        monkeypatch.setenv("BATC_BUILD_COMMIT", other)
    elif mode in {"not-a-checkout", "not-a-checkout-override"}:
        shutil.rmtree(repo / ".git")
        if mode == "not-a-checkout-override":
            monkeypatch.setenv("BATC_BUILD_COMMIT", other)
    expected = {
        "clean": head,
        "ignored": head,
        "ignored-hidden": head,
        "override-equal": head,
        "not-a-checkout-override": other,
    }.get(mode)
    builder_commit = builder._build_commit(repo)
    hook_commit = hook._build_commit(repo)
    assert builder_commit == hook_commit == expected


def test_managed_runtime_build_commit_format_rules_and_outputs(tmp_path, monkeypatch):
    for key in ("BATC_BUILD_COMMIT", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        monkeypatch.delenv(key, raising=False)
    builder = _load_managed_runtime_builder()
    repo, head = _source_repo(tmp_path, "managed-runtime-format")
    build_dir = repo / "build" / "managed-runtime"
    output_dir = repo / "desktop" / "managed-runtime"
    real_run = subprocess.run

    def fake_run(args, **kwargs):
        if len(args) >= 3 and args[1:3] == ["-m", "PyInstaller"]:
            executable = "batc-managed-runtime" + (".exe" if sys.platform == "win32" else "")
            dist = build_dir / "dist"
            dist.mkdir(parents=True, exist_ok=True)
            (dist / executable).write_bytes(b"fixture runtime\n")
            return SimpleNamespace(returncode=0)
        return real_run(args, **kwargs)

    monkeypatch.setattr(builder, "ROOT", repo)
    monkeypatch.setattr(builder, "BUILD", build_dir)
    monkeypatch.setattr(builder, "OUTPUT", output_dir)
    monkeypatch.setattr(builder, "importlib", SimpleNamespace(
        metadata=SimpleNamespace(version=lambda name: "6.22.3" if name == "pyinstaller" else __version__)))
    monkeypatch.setattr(builder, "subprocess", SimpleNamespace(
        run=fake_run, CalledProcessError=subprocess.CalledProcessError))

    monkeypatch.setenv("BATC_BUILD_COMMIT", head.upper())
    with pytest.raises(ValueError, match="BATC_BUILD_COMMIT must be a full commit hash"):
        builder._build_commit(repo)
    with pytest.raises(SystemExit, match="BATC_BUILD_COMMIT must be a full commit hash"):
        builder.main()

    monkeypatch.setenv("BATC_BUILD_COMMIT", "b" * 64)
    assert builder._build_commit(repo) is None

    monkeypatch.delenv("BATC_BUILD_COMMIT", raising=False)
    builder.main()
    assert json.loads((build_dir / "build-info.json").read_text()) == {"commit": head}
    assert json.loads((output_dir / "manifest.json").read_text())["build_commit"] == head

    (repo / "untracked.txt").write_text("untracked\n")
    monkeypatch.setenv("BATC_BUILD_COMMIT", head)
    builder.main()
    assert json.loads((build_dir / "build-info.json").read_text()) == {"commit": None}
    assert json.loads((output_dir / "manifest.json").read_text())["build_commit"] is None

    shutil.rmtree(repo / ".git")
    monkeypatch.setenv("BATC_BUILD_COMMIT", "b" * 64)
    assert builder._build_commit(repo) == "b" * 64
