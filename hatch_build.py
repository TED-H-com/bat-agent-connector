"""Embed source attribution at build time; never ask Git at runtime."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


def _commit(value):
    return value.lower() if isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{40}", value) else None


def _git(root, *args):
    git = shutil.which("git")
    if git is None:
        raise FileNotFoundError("Git unavailable")
    return subprocess.run(  # noqa: S603 -- fixed Git subcommands, no shell
        [git, "-C", str(root), *args], check=True, capture_output=True, text=True,
    ).stdout.strip()


def _matching_commit(original, override):
    return original if override is None or override == original else None


def _build_commit(root):
    override = _commit(os.environ.get("BATC_BUILD_COMMIT"))
    if (root / "PKG-INFO").is_file():
        # An sdist belongs to its original candidate, even when extracted inside
        # another checkout. Neither that checkout nor an override can relabel it.
        try:
            doc = json.loads((root / "src/bat_agent_connector/build-info.json").read_text(encoding="utf-8"))
            original = _commit(doc.get("commit"))
        except (OSError, ValueError, TypeError, AttributeError):
            return None
        return _matching_commit(original, override)

    try:
        checkout = Path(_git(root, "rev-parse", "--show-toplevel")).resolve() == root
        if checkout:
            # A candidate SHA must never label modified or untracked inputs, including
            # when supplied explicitly by the packaging environment.
            # uv writes an empty .ok file at the root of its Git checkouts.
            # Accept only that untracked marker, never a staged or modified file.
            status = _git(root, "status", "--porcelain", "--untracked-files=normal")
            marker = root / ".ok"
            if status and not (status == "?? .ok" and not marker.is_symlink()
                               and marker.is_file() and marker.stat().st_size == 0):
                return None
            return _matching_commit(_commit(_git(root, "rev-parse", "HEAD")), override)
    except (OSError, subprocess.CalledProcessError):
        if (root / ".git").exists():
            return None  # A checkout whose cleanliness cannot be proved.
    return override


class BuildProvenanceHook(BuildHookInterface):
    def initialize(self, version, build_data):
        if version == "editable":
            return  # Imports use src/; do not create a second partial package.
        root = Path(self.root).resolve()
        # Stage in the build output, never in the source package, so no
        # provenance is left there for a later, different candidate.
        self._staging = TemporaryDirectory(prefix=".batc-provenance-", dir=self.directory)
        info = Path(self._staging.name) / "build-info.json"
        info.write_text(json.dumps({"commit": _build_commit(root)}) + "\n", encoding="utf-8")
        # Wheels carry provenance under skill/, which v0.2.12 and older updaters
        # exclude from their exact installed-vs-source file comparison; a file
        # beside the modules makes those hosts fail installed_source_mismatch.
        target = ("src/bat_agent_connector/build-info.json" if self.target_name == "sdist"
                  else "bat_agent_connector/skill/build-info.json")
        build_data["force_include"][str(info)] = target
        if self.target_name == "sdist":
            build_data["force_include"][str(root / "hatch_build.py")] = "hatch_build.py"
        else:
            # Keep the canonical workflow in distributed wheels. A static wheel
            # force-include also applies to editable wheels and creates a partial
            # package beside their src/ import path.
            build_data["force_include"][str(root / "skills/bat-agent-connector/SKILL.md")] = (
                "bat_agent_connector/skill/SKILL.md"
            )

    def finalize(self, version, build_data, artifact_path):
        if version != "editable":
            self._staging.cleanup()
