"""Candidate facts come from producers; evidence states never promote each other."""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import pytest

from scripts.release_capability_matrix import (
    ENTRIES,
    STATES,
    apply_receipts,
    consistency,
    generate,
    load_claims,
    make_receipt,
    native_facts,
    platform_cells,
)
from scripts.release_identity import _archive, _git, _write_files

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = ROOT / "tests/fixtures/managed-bootstrap.json"
CLAIMS = ROOT / "tests/fixtures/platform-table-claims.json"
PUBLIC_TABLES = ("README.md", "README.zh-TW.md", "scripts/build_product_site.py")


@pytest.fixture(scope="module")
def matrix(tmp_path_factory):
    candidate = _git(ROOT, "rev-parse", "HEAD").decode().strip()
    return generate(ROOT, candidate, scratch=tmp_path_factory.mktemp("matrix"))


def row(matrix, entry, capability, source_kind=None):
    return next(item for item in matrix["rows"] if item["entry"] == entry
                and item["capability"] == capability
                and (source_kind is None or item["source_kind"] == source_kind))


def test_server_facts_use_existing_bootstrap_golden(matrix):
    saved = json.loads(GOLDEN.read_text())["capabilities"]
    for variant in ("managed", "plain"):
        expected = deepcopy(saved)
        if variant == "plain":
            del expected["desktop_identity"]
            del expected["managed_installation"]
        actual = matrix["producers"]["server"][variant]
        assert actual["features"] == expected["features"]
        assert actual["artifacts"] == expected["artifacts"]
        assert actual["principal"] == {"actor": expected["actor"], "scopes": expected["scopes"]}
        assert actual["desktop_identity_present"] == ("desktop_identity" in expected)
        assert actual["managed_installation_present"] == ("managed_installation" in expected)
        assert actual["bootstrap_capabilities_equal"] is True


def test_placement_capability_is_scoped_to_the_configured_profile(matrix):
    for variant in ("managed", "plain"):
        assert matrix["producers"]["server"][variant]["features"]["session_placement"] == {
            "version": 1, "scope": "configured_profile", "focus": False}


def test_fixed_impact_capability_advertises_only_the_read(matrix):
    expected = {"version": 1, "read_only": True, "read": "pm_plan_impact_preview",
                "required_scopes": ["observe"], "max_bindings": 50, "max_subjects": 100,
                "max_candidate_rows": 1000, "max_bytes": 153600}
    for variant in ("managed", "plain"):
        assert matrix["producers"]["server"][variant]["features"]["pm_workspaces"]["plan_impact"] == expected


def test_roadmap_report_read_and_save_capabilities_are_distinct(matrix):
    from bat_agent_connector.pm_roadmap_reports import capabilities
    for variant in ('managed', 'plain'):
        features = matrix['producers']['server'][variant]['features']['pm_workspaces']
        assert features['roadmap_report'] == {**capabilities(), 'materialization': True}
        assert features['roadmap_report_materialization']['action'] == 'pm.roadmap.report.materialize'
        assert features['roadmap_report']['native_save'] is False


def public_tree(tmp_path):
    for name in PUBLIC_TABLES:
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, target)
    return tmp_path


def tree_cells(tree):
    return platform_cells({name: (tree / name).read_bytes() for name in PUBLIC_TABLES})


def test_platform_guard_detects_edited_cell(matrix, tmp_path):
    tree = public_tree(tmp_path)
    path = tree / "README.md"
    path.write_text(path.read_text().replace("NSIS, bundled central", "NSIS, edited central", 1))
    changed = {**matrix, "platform_cells": tree_cells(tree)}
    cell = next(c for c in changed["platform_cells"] if c["file"] == "README.md"
                and c["entry"] == "Windows x64" and c["column"] == "features")
    result = consistency(changed, json.loads(CLAIMS.read_text()))
    assert any(error["reason"] == "CELL_TEXT_CHANGED" and error["source"] == f'README.md:{cell["line"]}'
               and "must be re-reviewed" in error["message"] for error in result.get("review_errors", []))
    assert not any(check["source"] == f'README.md:{cell["line"]}' for check in result["checked"])


def test_platform_guard_detects_claim_for_removed_cell(matrix, tmp_path):
    tree = public_tree(tmp_path)
    path = tree / "README.md"
    path.write_text("\n".join(line for line in path.read_text().splitlines() if not line.startswith("| Linux |")) + "\n")
    changed = {**matrix, "platform_cells": tree_cells(tree)}
    result = consistency(changed, json.loads(CLAIMS.read_text()))
    assert any(error["reason"] == "REVIEW_CELL_MISSING" and error["cell"]["file"] == "README.md"
               and error["cell"]["entry"] == "Linux" for error in result.get("review_errors", []))


def browser_probe(tmp_path, change=lambda bundle: bundle):
    # Python CI has Node but does not npm ci. Use only shipped candidate bytes;
    # the tool directory intentionally has no package.json or node_modules.
    candidate = _git(ROOT, "rev-parse", "HEAD").decode().strip()
    files = _archive(_git(ROOT, "archive", candidate))
    snapshot = tmp_path / "snapshot"
    name = "src/bat_agent_connector/dashboard/app.js"
    _write_files(snapshot, {name: change(files[name])})
    probe = tmp_path / "probe.mjs"
    shutil.copy2(ROOT / "scripts/capability_matrix_browser.mjs", probe)
    capabilities = tmp_path / "capabilities.json"
    # The existing golden is generated by ApiV1, including identity and build;
    # no partial or invented server response is supplied to the transport.
    capabilities.write_text(json.dumps(json.loads((ROOT / "tests/fixtures/managed-bootstrap.json").read_text())["capabilities"]))
    return subprocess.run([shutil.which("node"), str(probe), str(snapshot), str(capabilities)],
                          cwd=tmp_path, capture_output=True, text=True, timeout=30,
                          env={"PATH": "", "HOME": str(tmp_path)})


def test_browser_probe_needs_no_npm_install_or_host_configuration(tmp_path):
    result = browser_probe(tmp_path)
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout)
    assert output["native_desktop"] is False
    assert output["native_fleet_unavailable"] is True
    assert output["credential_vault_unavailable"] is True
    assert output["producer_response_unchanged"] is True


@pytest.mark.parametrize("old,new", [
    (b"\n// src/transport/index.ts\n", b"\n"),  # a probed module has no line of its own
    (b"\n// src/credential-refusals.js\n", b"\n// src/credential-refusals.js\n" * 2),  # its line is ambiguous
    (b"\n// ", b"\n//#region "),  # modules are marked in another way
])
def test_browser_probe_reports_no_fact_from_an_unexpected_bundle_layout(tmp_path, old, new):
    result = browser_probe(tmp_path, lambda bundle: bundle.replace(old, new))
    assert result.returncode != 0
    assert result.stdout == ""
    assert "BROWSER_PRODUCER_REGION_UNAVAILABLE" in result.stderr


def test_browser_has_no_native_fleet_or_vault(matrix):
    for capability in ("native_fleet", "credential_vault"):
        item = row(matrix, "Browser", capability, "web")
        assert item["availability"] is False
        assert item["evidence"]["coded"]["value"] is False
        assert item["evidence"]["running"]["value"] == "unknown"
    assert matrix["producers"]["web"]["central_request"] == {"method": "GET", "path": "/api/v1/capabilities"}
    assert matrix["producers"]["web"]["authenticated_request"] is True
    assert matrix["producers"]["web"]["producer_response_unchanged"] is True
    assert matrix["producers"]["web"]["producer"] == "shipped_browser_bundle"
    assert matrix["producers"]["web"]["native_desktop"] is False
    assert matrix["producers"]["web"]["native_fleet_unavailable"] is True
    assert matrix["producers"]["web"]["credential_vault_unavailable"] is True


def test_package_ci_only_supplies_its_own_state_and_row(matrix):
    selected = row(matrix, "Windows x64", "native_fleet")
    receipt = make_receipt("package_ci", matrix["candidate"], selected["id"], True, "fixture://ci/job")
    result = apply_receipts(matrix, [receipt])
    actual = row(result, "Windows x64", "native_fleet")
    assert actual["evidence"]["integration_tested"]["value"] is True
    for state in ("merged", "released", "installed", "running", "accepted", "operator"):
        assert actual["evidence"][state]["value"] == "unknown"
    assert row(result, "macOS arm64", "native_fleet")["evidence"]["integration_tested"]["value"] == "unknown"
    assert selected["evidence"]["integration_tested"]["value"] == "unknown"  # Pure reducer.


def test_release_for_another_sha_does_not_count(matrix):
    item = matrix["rows"][0]
    other = ("a" if matrix["candidate"][0] != "a" else "b") * 40
    receipt = make_receipt("release", other, item["id"], True, "fixture://release")
    result = apply_receipts(matrix, [receipt])
    assert result["rows"][0]["evidence"]["released"]["value"] == "unknown"
    assert result["rejected_receipts"][0]["reason"] == "SUBJECT_DIFFERS"


def test_unknown_stays_unknown_and_all_subjects_are_candidate(matrix):
    assert {item["entry"] for item in matrix["rows"]} == set(ENTRIES)
    for item in matrix["rows"]:
        assert item["subject_sha"] == matrix["candidate"]
        for state, evidence in item["evidence"].items():
            assert evidence["subject_sha"] == matrix["candidate"]
            if state != "coded":
                assert evidence["value"] == "unknown"
                assert evidence["receipt_kind"] is None
    native = row(matrix, "macOS arm64", "native_status")
    assert native["evidence"]["coded"]["value"] == "unknown"
    assert native["evidence"]["coded"]["reason"] == "NATIVE_PRODUCER_UNAVAILABLE"
    assert native["availability"] == "unknown"


@pytest.mark.parametrize("kind,state", [
    ("merge", "merged"), ("integration", "integration_tested"), ("release", "released"),
    ("installation", "installed"), ("process", "running"), ("acceptance", "accepted"),
    ("operator_authorization", "operator"),
])
def test_each_state_requires_its_own_receipt(matrix, kind, state):
    target = matrix["rows"][0]
    receipt = make_receipt(kind, matrix["candidate"], target["id"], False, "fixture://explicit-observation")
    result = apply_receipts(matrix, [receipt])
    assert result["rows"][0]["evidence"][state]["value"] is False
    for other in STATES:
        if other not in {"coded", state}:
            assert result["rows"][0]["evidence"][other]["value"] == "unknown"


def test_malformed_or_conflicting_receipts_cannot_promote_state(matrix):
    target = matrix["rows"][0]
    receipt = make_receipt("package_ci", matrix["candidate"], target["id"], True, "fixture://ci")
    malicious = {**receipt, "installed": True, "operator": True}
    result = apply_receipts(matrix, [malicious])
    assert result["rejected_receipts"][0]["reason"] == "RECEIPT_INVALID"
    assert result["rows"][0]["evidence"]["integration_tested"]["value"] == "unknown"
    result = apply_receipts(matrix, [receipt, {**receipt, "value": False}])
    assert result["rows"][0]["evidence"]["integration_tested"]["value"] == "unknown"
    assert result["rows"][0]["evidence"]["integration_tested"]["reason"] == "CONFLICTING_RECEIPTS"
    assert apply_receipts(matrix, [{**receipt, "kind": {}}])["rejected_receipts"][0]["reason"] == "RECEIPT_INVALID"


def test_source_gates_prove_code_only(matrix):
    assert row(matrix, "Windows x64", "native_fleet")["evidence"]["coded"]["value"] is True
    for entry in ("macOS arm64", "macOS x64", "Linux"):
        item = row(matrix, entry, "native_fleet")
        assert item["evidence"]["coded"]["value"] is False
        assert item["availability"] == "unknown"  # No native runtime producer ran.
    assert row(matrix, "Linux", "credential_vault")["evidence"]["coded"]["value"] is False
    for entry in ("Windows x64", "macOS arm64", "macOS x64"):
        assert row(matrix, entry, "credential_vault")["evidence"]["coded"]["value"] is True


def test_native_ipc_registration_is_coded_but_not_a_runtime_observation(matrix):
    for entry in ENTRIES[1:]:
        for command in ("native_status", "native_files_status", "desktop_update", "managed_control"):
            item = row(matrix, entry, "ipc." + command, "native")
            assert item["evidence"]["coded"]["value"] is True
            assert item["evidence"]["coded"]["reason"] == "IPC_REGISTERED"
            assert item["availability"] == "unknown"
            assert item["evidence"]["running"]["value"] == "unknown"


def test_unrecognised_native_gate_is_unknown_not_another_platforms_fact():
    candidate = _git(ROOT, "rev-parse", "HEAD").decode().strip()
    files = _archive(_git(ROOT, "archive", candidate))
    path = "desktop/src-tauri/src/credentials.rs"
    files[path] = files[path].replace(b"#[cfg(windows)]\nmod windows {", b"#[cfg(any())]\nmod windows {")
    facts = native_facts(files)
    assert facts["Windows x64"]["credential_vault"]["coded"] == "unknown"
    assert facts["macOS arm64"]["credential_vault"]["coded"] is True


def test_server_declaration_versions_do_not_become_readiness(matrix):
    item = row(matrix, "Browser", "pm_workspaces", "server")
    assert item["declaration"]["version"] == 1
    assert item["declaration"]["runner"] is False
    assert item["availability"] == "unknown"
    assert item["evidence"]["running"]["value"] == "unknown"


def test_table_claims_are_reviewed_bytes_not_prose_guesses(matrix):
    # An explicit interpretation binds to text, not the commit or moving line.
    # New/changed prose is unchecked; no keyword parser turns wording into support.
    cells = matrix["platform_cells"]
    browser = next(cell for cell in cells if cell["entry"] == "Browser" and cell["column"] == "boundary")
    record = next(r for r in load_claims() if all(r[k] == browser[k] for k in ("file", "entry", "column")))
    result = consistency(matrix, [record])
    assert not result["mismatches"]
    assert result["checked"][0]["result"] == "matches"
    wrong = {**record, "claims": [{"entry": "Browser", "capability": "native_fleet", "expected": True}]}
    assert consistency(matrix, [wrong])["mismatches"][0]["reason"] == "CODED_CLAIM_DIFFERS"
    missing = {**record, "claims": [{"entry": "Browser", "capability": "not-declared", "expected": True}]}
    assert consistency(matrix, [missing])["mismatches"][0]["reason"] == "CODED_ROW_MISSING"
    changed = deepcopy(matrix)
    changed["platform_cells"] = [{**cell, "text": "Edited platform prose"} for cell in cells]
    assert consistency(changed, [record])["unchecked"]
    assert not consistency(changed, [record])["checked"]


def test_both_readmes_and_site_are_inventoried_and_missing_table_is_unchecked(matrix):
    records = load_claims()

    def key(cell):
        return tuple(cell[k] for k in ("file", "entry", "column"))

    assert {key(cell) for cell in matrix["platform_cells"]} == {key(record) for record in records}
    assert len(matrix["platform_cells"]) == len(records)
    assert {cell["file"] for cell in matrix["platform_cells"]} == {
        "README.md", "README.zh-TW.md", "scripts/build_product_site.py"}
    missing = {**matrix, "platform_cells": []}
    assert {item["source"] for item in consistency(missing)["unchecked"]
            if item["reason"] == "PLATFORM_TABLE_UNAVAILABLE"} == set(PUBLIC_TABLES)


def test_platform_table_claims_are_current(matrix):
    # CI checks its checkout; local pre-commit runs also catch edited prose.
    current = {**matrix, "platform_cells": tree_cells(ROOT)}
    result = consistency(current, load_claims())
    assert not result["review_errors"], "\n".join(issue["message"] for issue in result["review_errors"])
    assert not result["mismatches"], result["mismatches"]
    assert len(result["checked"]) == sum(len(record["claims"]) for record in load_claims())
    assert {item["reason"] for item in result["unchecked"]} == {record["unchecked_reason"] for record in load_claims()}


@pytest.mark.parametrize("entry,capability", [("Browser", "native_fleet"), ("Browser", "credential_vault"),
                                               ("macOS arm64", "native_fleet"), ("macOS x64", "native_fleet")])
def test_guard_requires_both_public_boundaries(matrix, entry, capability):
    records = load_claims()
    for record in records:
        if record["file"] == "README.md" and record["column"] == "boundary":
            record["claims"] = [c for c in record["claims"] if (c["entry"], c["capability"]) != (entry, capability)]
    result = consistency(matrix, records)
    assert any(error["reason"] == "BOUNDARY_REVIEW_MISSING" and error["cell"]["entry"] == entry
               and error["capability"] == capability for error in result["review_errors"])


def test_new_cell_requires_review(matrix, tmp_path):
    tree = public_tree(tmp_path)
    path = tree / "README.md"
    source = path.read_text()
    original = next(line for line in source.splitlines() if line.startswith("| Browser |"))
    path.write_text(source.replace(original, original + "\n| Preview entry | Shared UI | Unreviewed |", 1))
    changed = {**matrix, "platform_cells": tree_cells(tree)}
    cell = next(c for c in changed["platform_cells"] if c["entry"] == "Preview entry")
    result = consistency(changed, load_claims())
    assert any(e["reason"] == "CELL_REVIEW_MISSING" and e["source"] == f'README.md:{cell["line"]}'
               and "must be re-reviewed" in e["message"] for e in result["review_errors"])


def test_duplicate_platform_cell_requires_review(matrix, tmp_path):
    tree = public_tree(tmp_path)
    path = tree / "README.md"
    original = next(line for line in path.read_text().splitlines() if line.startswith("| Browser |"))
    path.write_text(path.read_text().replace(original, original + "\n" + original, 1))
    changed = {**matrix, "platform_cells": tree_cells(tree)}
    result = consistency(changed, load_claims())
    assert any(e["reason"] == "PLATFORM_CELL_DUPLICATE" and "must be re-reviewed" in e["message"]
               for e in result["review_errors"])
    assert not any(check["cell"]["file"] == "README.md" and check["cell"]["entry"] == "Browser"
                   for check in result["checked"])


def test_line_moves_do_not_unbind_review(matrix, tmp_path):
    tree = public_tree(tmp_path)
    for name in PUBLIC_TABLES:
        path = tree / name
        path.write_text("\n\n" + path.read_text())
    changed = {**matrix, "platform_cells": tree_cells(tree)}
    result = consistency(changed, load_claims())
    assert not result["review_errors"]
    assert not result["mismatches"]
    assert len(result["checked"]) == len(matrix["consistency"]["checked"])


@pytest.mark.parametrize("override", [False, True])
def test_cli_defaults_to_committed_claims_and_allows_draft_override(matrix, tmp_path, override):
    output = tmp_path / "matrix.json"
    command = ["-m", "scripts.generate_capability_matrix", "--candidate", matrix["candidate"], "--output", str(output)]
    if override:
        records = load_claims()
        records[0]["text_sha256"] = "0" * 64
        draft = tmp_path / "draft.json"
        draft.write_text(json.dumps(records))
        command += ["--claims", str(draft)]
    result = subprocess.run([sys.executable, *command], cwd=ROOT, capture_output=True, text=True, timeout=90)
    assert result.returncode == (1 if override else 0), result.stdout + result.stderr
    generated = json.loads(output.read_text())
    raw = draft.read_bytes() if override else _git(ROOT, "show", f'{matrix["candidate"]}:tests/fixtures/platform-table-claims.json')
    assert generated["claims"] == {"source": "draft" if override else "candidate", "sha256": hashlib.sha256(raw).hexdigest()}
    actual = generated["consistency"]
    if override:
        assert any(error["reason"] == "CELL_TEXT_CHANGED" for error in actual["review_errors"])
        assert all(error["message"] in result.stderr for error in actual["review_errors"])
    else:
        assert not actual["review_errors"] and not actual["mismatches"]
        assert len(actual["checked"]) == sum(len(record["claims"]) for record in load_claims())


def test_cli_has_no_second_golden_generator():
    result = subprocess.run([sys.executable, "-m", "scripts.generate_capability_matrix", "--help"],
                            cwd=ROOT, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert "--producer-golden" not in result.stdout


def test_candidate_parser_is_shared_and_dirty_files_do_not_supply_facts(matrix, tmp_path):
    with pytest.raises(ValueError):
        generate(ROOT, "not-a-sha", scratch=tmp_path)
    assert matrix["source"] == "git_objects"
    assert matrix["producers"]["web"]["native_desktop"] is False


def test_dirty_candidate_checkout_cannot_supply_producer_facts(matrix, tmp_path):
    # A real temporary Git source, not a monkeypatched file reader. Only the
    # working copy is changed after committing the real producer source.
    source = tmp_path / "checkout"
    source.mkdir()
    _write_files(source, _archive(_git(ROOT, "archive", matrix["candidate"])))
    _git(source, "init", "-q")
    _git(source, "add", ".")
    _git(source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "candidate")
    candidate = _git(source, "rev-parse", "HEAD").decode().strip()
    (source / "desktop/src/transport/index.ts").write_text("invalid dirty source")
    (source / "src/bat_agent_connector/api_v1.py").write_text("invalid dirty source")
    result = generate(source, candidate, scratch=tmp_path / "probe")
    assert result["producers"] == matrix["producers"]
    assert all(item["subject_sha"] == candidate for item in result["rows"])
    assert not result["consistency"]["review_errors"]  # Same reviewed text at another real commit.


def claims_candidate(matrix, tmp_path, raw):
    source = tmp_path / "checkout"
    source.mkdir()
    _write_files(source, _archive(_git(ROOT, "archive", matrix["candidate"])))
    path = source / "tests/fixtures/platform-table-claims.json"
    if raw is None:
        path.unlink()
    else:
        path.write_bytes(raw)
    _git(source, "init", "-q")
    _git(source, "add", ".")
    _git(source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "candidate claims")
    candidate = _git(source, "rev-parse", "HEAD").decode().strip()
    # A later, uncommitted review must not replace the named commit's evidence.
    path.write_bytes(CLAIMS.read_bytes())
    return source, candidate


def test_default_claims_come_from_candidate_git_objects(matrix, tmp_path):
    committed = load_claims()
    committed[0]["claims"][0]["expected"] = False
    raw = (json.dumps(committed, indent=2) + "\n").encode()
    source, candidate = claims_candidate(matrix, tmp_path, raw)
    result = generate(source, candidate, scratch=tmp_path / "probe")
    assert result["consistency"]["mismatches"], "committed interpretation must not be replaced by later working-tree claims"
    assert result["consistency"] == consistency(result, committed)
    assert result["claims"] == {"source": "candidate", "sha256": hashlib.sha256(raw).hexdigest()}
    output = tmp_path / "cli.json"
    reply = subprocess.run([sys.executable, "-m", "scripts.generate_capability_matrix", "--source", str(source),
                            "--candidate", candidate, "--output", str(output)],
                           cwd=ROOT, capture_output=True, text=True, timeout=90)
    assert reply.returncode == 1, reply.stdout + reply.stderr
    assert json.loads(output.read_text())["claims"] == result["claims"]
    assert json.loads(output.read_text())["consistency"] == result["consistency"]


@pytest.mark.parametrize("raw,reason", [
    (None, "CLAIMS_FILE_MISSING"),
    (b"{", "CLAIMS_FILE_INVALID"),
    (b"{}", "CLAIMS_FILE_INVALID"),
    (b"\xff", "CLAIMS_FILE_INVALID"),
])
def test_candidate_without_readable_claims_fails_every_cell(matrix, tmp_path, raw, reason):
    source, candidate = claims_candidate(matrix, tmp_path, raw)
    result = generate(source, candidate, scratch=tmp_path / "probe")
    assert not result["consistency"]["checked"], "missing/invalid candidate claims must not fall back to the working tree"
    assert result["claims"] == {"source": "candidate", "sha256": hashlib.sha256(raw).hexdigest() if raw is not None else None,
                                "reason": reason}
    errors = result["consistency"]["review_errors"]
    assert any(issue["reason"] == reason for issue in errors)
    for cell in result["platform_cells"]:
        assert any(issue["reason"] == "CELL_REVIEW_MISSING"
                   and issue["cell"] == {k: cell[k] for k in ("file", "entry", "column")} for issue in errors)


@pytest.mark.parametrize("file", PUBLIC_TABLES)
@pytest.mark.parametrize("reason", ["CELL_TEXT_CHANGED", "CELL_REVIEW_MISSING"])
def test_guard_message_has_current_cell_text_and_digest(matrix, file, reason):
    cell = next(c for c in matrix["platform_cells"] if c["file"] == file and c["column"] == "features")
    records = load_claims()
    record = next(r for r in records if all(r[k] == cell[k] for k in ("file", "entry", "column")))
    if reason == "CELL_TEXT_CHANGED":
        record["text_sha256"] = "0" * 64
    else:
        records.remove(record)
    issue = next(e for e in consistency(matrix, records)["review_errors"] if e["reason"] == reason)
    text = cell["text"]
    raw = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False, separators=(",", ":"))
    digest = hashlib.sha256(raw.encode()).hexdigest()
    assert issue["current_text"] == text
    assert issue["text_sha256"] == digest
    assert json.dumps(text, ensure_ascii=False) in issue["message"]
    assert digest in issue["message"]
