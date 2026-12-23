"""The agent kinds the Connector starts and controls.

Every list of kinds in the package reads this module. A kind added here also needs its confined start
options in ``confinement.CONFINED_OPTIONS``. Behaviour that differs between kinds stays with the code
that has it (``kind == "claude"``).
"""

from typing import Literal, get_args

# The order is the order the CLI and the MCP tool schemas publish.
SessionAgent = Literal["claude", "codex", "agy", "grok"]  # the agent of a managed session
LeadAgent = Literal["codex", "claude"]  # the agent that leads a task

SESSION_KINDS: tuple[str, ...] = get_args(SessionAgent)
LEAD_KINDS: tuple[str, ...] = get_args(LeadAgent)

# These agents run on the host as their own programs. The host must offer them.
# Each program decides what it asks approval for.
PROGRAM_KINDS = ("agy", "grok")
# The host's sidecar runtime echoes a sent message under the caller's message ID,
# never delivers a repeated ID twice, supports soft interrupt and applies one
# permission mode at once. Codex has none of these four properties.
SIDECAR_KINDS = ("claude",) + PROGRAM_KINDS
# Batch and maintenance completion require a native turn ID in the terminal event.
NATIVE_TURN_KINDS = ("claude", "codex")

# BAT preset of a managed session: (kind, in a new worktree) -> preset.
PRESETS = {
    ("claude", True): "claude-code-worktree",
    ("claude", False): "claude-code",
    ("codex", True): "codex-agent-worktree",
    ("codex", False): "codex-agent",
    ("agy", True): "agy-agent-worktree",
    ("agy", False): "agy-agent",
    ("grok", True): "grok-agent-worktree",
    ("grok", False): "grok-agent",
}


def listed(kinds: tuple[str, ...]) -> str:
    """The kinds as a refusal names them: ``claude or codex``; ``a, b or c``."""
    return " or ".join(filter(None, (", ".join(kinds[:-1]), kinds[-1])))


UNLISTED_AGENT = f"agent must be {listed(SESSION_KINDS)}"
