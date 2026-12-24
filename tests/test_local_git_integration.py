"""Integration on real temporary repositories, with the host's Git on this computer.

The integration tests' own world runs again through the daemon's production runner for a host set to
``git = "local"`` (see ``tests/local_git_here.py``): preview, apply with its one push and remote read-back, a reply
lost before or after the push, a push still running on the host found by its process read-back, a conflict
handed to an agent, and the area's per-area lock. Temporary repositories, mock BAT and a fake GitHub only.
"""
from __future__ import annotations

from tests import local_git_here
from tests import test_integration as integration
from tests.local_git_here import linux_only

pytestmark = linux_only
here = local_git_here.here  # autouse: every daemon in this module runs Git on this computer
gh, hermetic_git, world = integration.gh, integration.hermetic_git, integration.world  # the integration world

test_a_push_still_running_on_the_host_is_waited_for = integration.test_a_push_still_running_on_the_host_is_waited_for
test_c01_area_is_bare_marked_and_inside_the_managed_root = integration.test_c01_area_is_bare_marked_and_inside_the_managed_root
test_c01_person_and_agent_results_land_in_one_existing_pr_head = integration.test_c01_person_and_agent_results_land_in_one_existing_pr_head
test_c02_remote_moves_just_before_push_is_needs_attention_and_never_overwritten = integration.test_c02_remote_moves_just_before_push_is_needs_attention_and_never_overwritten
test_c03_handoff_resolution_resumes_without_recomposing_or_receiving_twice = integration.test_c03_handoff_resolution_resumes_without_recomposing_or_receiving_twice
test_c03_human_source_is_only_read_and_never_cleaned = integration.test_c03_human_source_is_only_read_and_never_cleaned
test_c03_lost_push_reply_after_landing_reads_the_remote_and_never_pushes_twice = integration.test_c03_lost_push_reply_after_landing_reads_the_remote_and_never_pushes_twice
test_c03_lost_push_reply_before_running_pushes_exactly_once = integration.test_c03_lost_push_reply_before_running_pushes_exactly_once
test_hooks_and_global_signing_never_run_and_lfs_is_blocked = integration.test_hooks_and_global_signing_never_run_and_lfs_is_blocked
test_preview_runs_nothing_the_agent_configured_in_its_folder = integration.test_preview_runs_nothing_the_agent_configured_in_its_folder


async def test_every_area_script_runs_under_the_area_lock(world, here):
    w = world
    cp = await w.checkpoint()
    doc = await w.preview([{"kind": "checkpoint", "id": cp["checkpoint_id"]}])
    op = await w.apply(doc)
    assert op["status"] == "succeeded" and op["result"]["pushed"], op
    lock = w.area() / "batc-area.lock"
    assert lock.is_file() and not lock.is_symlink()
    scripts = [script for script in w.runner.scripts if script.startswith("# batc-int:")]
    assert scripts and all("area_lock" in script for script in scripts)
    assert here
