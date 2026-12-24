"""Worktree merge proofs on real temporary repositories, with the host's Git on this computer.

The merge tests' own carriers run again through the daemon's production runner for a host set to
``git = "local"`` (see ``tests/local_git_here.py``). The proof reads both carriers on this computer, so the merge
needs no verifier SSH mapping. The account's Git configuration still reaches the proof, which refuses programs it
names; the Connector's own environment never does.
"""
from __future__ import annotations

import os

import pytest

from bat_agent_connector import local_git
from bat_agent_connector import worktree_merge_operations as merge
from tests import local_git_here
from tests import test_worktree_merge_operations as merge_tests
from tests.local_git_here import linux_only

pytestmark = linux_only
here = local_git_here.here  # autouse: every daemon in this module runs Git on this computer
daemon, carriers, host_git_context, create = (merge_tests.daemon, merge_tests.carriers, merge_tests.host_git_context,
                                              merge_tests.create)

test_cancel_during_final_proof_is_definitively_unsent_and_releases_carriers = merge_tests.test_cancel_during_final_proof_is_definitively_unsent_and_releases_carriers
test_exit_zero_empty_status_with_unreadable_directory_is_not_clean = merge_tests.test_exit_zero_empty_status_with_unreadable_directory_is_not_clean
test_failed_positive_git_proof_never_uses_bat_empty_status = merge_tests.test_failed_positive_git_proof_never_uses_bat_empty_status
test_git_read_proof_refuses_repository_filter_programs_and_submodules = merge_tests.test_git_read_proof_refuses_repository_filter_programs_and_submodules
test_merge_exact_receipts_real_git_and_named_replay = merge_tests.test_merge_exact_receipts_real_git_and_named_replay
test_positive_managed_idle_and_all_consumers_required = merge_tests.test_positive_managed_idle_and_all_consumers_required


@pytest.fixture(autouse=True)
def local_merge_git_path(host_git_context, monkeypatch):
    # The production runner ignores the caller's PATH. Point only this fixture at
    # the same real-Git launcher as its carriers, so both see the synthetic system
    # and account configs even on a runner with system-wide Git LFS filters.
    monkeypatch.setattr(local_git, "PATH", host_git_context["launchers"] + os.pathsep + local_git.PATH)


async def test_merge_proof_runs_here_without_a_verifier_ssh_mapping(daemon, mock, carriers, here):
    runner = daemon.ops.context["git_runner"]
    assert runner.execution_binding("h1")["transport"] == "local" and not runner.aliases
    assert merge.capabilities(daemon.ops)["requires_verifier_ssh"] is False
    out = await create(daemon)
    assert out["status"] == "succeeded" and out["result"]["merged_now"] is True, out
    assert here
    await daemon.fleet.close()


@pytest.mark.parametrize("scope", ["system", "global"])
async def test_account_lfs_filters_refuse_the_merge(daemon, mock, carriers, host_git_context, scope):
    # Both native config scopes reach the proof. The launcher supplies defaults only
    # after the production environment has dropped inherited Git overrides.
    await merge_tests.test_effective_host_lfs_filters_refuse_even_without_attributes(
        daemon, mock, carriers, host_git_context, scope)


@pytest.mark.parametrize("key,value", [("GIT_EXTERNAL_DIFF", "fixture-command"), ("GIT_DIFF_OPTS", "-u"),
                                       ("GIT_CONFIG_PARAMETERS", "'diff.external=fixture-command'")])
async def test_connector_git_variables_never_reach_the_proof(daemon, mock, carriers, monkeypatch, key, value):
    # Over SSH such a variable comes from the host's login shell and the proof refuses it. Git on this computer
    # starts with a fixed environment, so the Connector's own variables are never in the proof's environment.
    monkeypatch.setenv(key, value)
    out = await create(daemon)
    assert out["status"] == "succeeded" and out["result"]["merged_now"] is True, out
    await daemon.fleet.close()


async def test_account_configuration_is_this_test_s_own(daemon, mock, host_git_context, tmp_path):
    # host_git_context removes GIT_CONFIG_GLOBAL and manages the account configuration through XDG_CONFIG_HOME.
    # Git on this computer still starts with this test's HOME, never the HOME of the account running the tests.
    runner = local_git_here.on_this_computer(daemon)
    home = (await runner.run("h1", 'echo "$HOME"')).strip()
    assert home == str(tmp_path.parent / f".gitconfig-{tmp_path.name}.home")
    await daemon.fleet.close()
