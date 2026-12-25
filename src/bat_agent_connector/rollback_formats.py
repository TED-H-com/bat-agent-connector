"""Recognize the original reader formats without rewriting a journal or receipt."""
from __future__ import annotations

import json
import math
import os
import re
from pathlib import Path

from . import api_auth, platform_files
from .update_install import digest_files, package_files
from .update_release import REPOSITORY

# The last release before explicit reader declarations. Both identifiers must
# match the verified package, including its original compatibility declaration.
LEGACY_READER = ("617348b8f0841cdb5558942c006aaeaaa8ebd361",
                 "8fee815825cfc84f9bfdb46caedefa40e16151dc00cc4319d44c99aa2e81006d")
FORMATS = {"credentials": [1], "receipts": [1]}


def reader_formats(doc, commit, digest):
    if "reader_formats" in doc:
        return doc["reader_formats"]
    if (commit, digest) == LEGACY_READER:
        return FORMATS
    return {}


def _schema(db, name, names):
    columns = db.execute(f"PRAGMA table_xinfo({name})").fetchall()  # noqa: S608
    return tuple(row[1] for row in columns) == names and all(row[6] == 0 for row in columns)


def _timestamp(value):
    return isinstance(value, (int, float)) and math.isfinite(value)


def _hash(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)


def credential_layout(db, counts):
    """Inspect only the private snapshot. Never include row values in evidence."""
    if sum(counts.values()) > 100000:
        return False
    if not _schema(db, "api_principals", ("token_hash", "actor", "scopes", "label", "created_at",
                                           "expires_at", "revoked_at")):
        return False
    if not _schema(db, "capabilities", ("token_hash", "task_id", "scope", "command_id", "expires_at")):
        return False
    try:
        for digest, actor, raw, label, created, expires, revoked in db.execute("SELECT * FROM api_principals"):
            if not (_hash(digest) and isinstance(actor, str) and api_auth._ACTOR_RE.fullmatch(actor)
                    and actor != api_auth.ADMIN_ACTOR and isinstance(raw, str) and len(raw) <= 4096
                    and (label is None or isinstance(label, str)) and _timestamp(created)
                    and all(x is None or _timestamp(x) for x in (expires, revoked))):
                return False
            scopes = json.loads(raw)
            if not isinstance(scopes, list) or not scopes or not all(x in api_auth.SCOPES for x in scopes):
                return False
        for digest, task, scope, command, expires in db.execute("SELECT * FROM capabilities"):
            if not (_hash(digest) and isinstance(task, str) and task and _timestamp(expires)):
                return False
            if not ((scope == "task" and command is None) or
                    (scope == "reconcile" and isinstance(command, str) and command)):
                return False
    except (ValueError, TypeError, RecursionError):
        return False
    return True


def valid_admin(path):
    try:
        return bool(re.fullmatch(rb"[a-zA-Z0-9_-]{64}", platform_files.read_private(path, max_bytes=64)))
    except (OSError, ValueError):
        return False


def _unique(pairs):
    doc = dict(pairs)
    if len(doc) != len(pairs):
        raise ValueError("duplicate receipt field")
    return doc


def recognized_receipt(record, path):
    """Match a historical enrollment to the exact frozen deployment it names."""
    from .installer import COMMANDS, source_digest

    try:
        doc = json.loads(platform_files.read_private(path, max_bytes=65536), object_pairs_hook=_unique)
        release, proof = record["release"], record["proof"]
        package = Path(proof["package"])
        if not package.is_relative_to(path.parent / "tools/bat-agent-connector/lib"):
            return False
        if package.resolve() != package.absolute() or digest_files(package_files(package)) != proof["files"]:
            return False
        expected = {
            "release": {"repository": REPOSITORY + ".git", "commit": release["commit"],
                        "package_version": release["version"], "canonical_sha256": release["skill_sha256"]},
            "build_identity": {"version": release["version"], "commit": release["commit"], "source": "vcs"},
            "installed_proof": {"package_path": str(package), "python_source_sha256": source_digest(package),
                                "packaged_workflow_sha256": release["skill_sha256"]},
            "entrypoints": {name: str((path.parent / "bin" / name).resolve(strict=True)) for name in COMMANDS},
        }
        return doc == expected
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        return False


def receipts(versions, supported):
    seen = unknown = 0
    for item in versions.values():
        path = Path(item["root"]) / "rollout-receipt.json"
        try:
            os.lstat(path)
        except FileNotFoundError:
            continue
        seen += 1
        if 1 not in supported or not recognized_receipt(item, path):
            unknown += 1
    return seen, unknown
