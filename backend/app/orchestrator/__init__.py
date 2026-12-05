"""Runs agent turns in the background, saves their events and keeps session status current.

One orchestrator serves the whole app. A session's work is a sequence of stints, one
agent each; phase 3 runs one turn per session at a time, always on its latest stint.
When a turn ends in a usage limit, the next agent in the session's chain takes over
with a brief built by the hub (see app.handoff), or the user is asked first.
During a turn an agent may ask for approval (revision 7): the orchestrator keeps each pending request in memory, sets
the session `waiting_for_approval`, passes the user's answer (`answer_approval`) to the adapter, and pauses the
session when a request waits longer than HUB_APPROVAL_TIMEOUT, the user stops the turn or the backend stops.
Listeners (the UI's live stream) subscribe per session and receive every saved
event and status change.
"""

from app.orchestrator.approvals import ApprovalNotFound, ApprovalNotPending
from app.orchestrator.common import AgentUnavailable, SessionBusy, SessionNotFound, StreamMessage, session_workdir
from app.orchestrator.core import STOP_TIMEOUT, Orchestrator
from app.orchestrator.factory import (
    CHECKABLE_AGENTS,
    MODEL_CHECK_CONCURRENCY,
    MODEL_CHECK_TIMEOUT,
    AdapterFactory,
    default_adapter_factory,
)
from app.orchestrator.summaries import SUMMARY_TIMEOUT, SummaryFailed
from app.orchestrator.turns import DIFF_REPLY_LIMIT, RESTING_STATUS

# The package's public names, so `from app.orchestrator import ...` works as it did before the split.
__all__ = [
    "CHECKABLE_AGENTS",
    "DIFF_REPLY_LIMIT",
    "MODEL_CHECK_CONCURRENCY",
    "MODEL_CHECK_TIMEOUT",
    "RESTING_STATUS",
    "STOP_TIMEOUT",
    "SUMMARY_TIMEOUT",
    "AdapterFactory",
    "AgentUnavailable",
    "ApprovalNotFound",
    "ApprovalNotPending",
    "Orchestrator",
    "SessionBusy",
    "SessionNotFound",
    "StreamMessage",
    "SummaryFailed",
    "default_adapter_factory",
    "session_workdir",
]
