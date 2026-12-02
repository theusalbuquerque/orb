"""Dry-run orchestration. No live provider mutation adapter is enabled."""
from premium_switch_guard import decide_switch

async def execute_switch_step(quote, evidence, now, journal):
    """Record intent before any future irreversible action.
    journal must implement atomic compare-and-set and durable reads.
    This release never dispatches financial actions.
    """
    current=await journal.read()
    decision=decide_switch(quote,evidence,now)
    step=decision["step"]
    if current["state"]=="abandoned":
        return {**decision,"step":"review","reason":"JOURNAL_ABANDONED"}
    if current["state"] not in ("prepared","authorization_review","manual_review"):
        return {**decision,"step":"review","reason":"JOURNAL_STATE_UNSUPPORTED"}
    if step in ("retire_old","apply_once","complete"):
        target="manual_review"
        decision={**decision,"step":"review","reason":"FINANCIAL_EXECUTION_DISABLED","proposedStep":step}
    elif step=="review":
        target="manual_review"
    elif step in ("await_new_recurrence","await_authorization","await_proration"):
        target="authorization_review"
    else:
        target=current["state"]
    if current["state"]=="manual_review":
        target="manual_review"
    if target!=current["state"]:
        updated=await journal.compare_and_set(current["revision"],target)
        if not updated:
            return {**decision,"step":"review","reason":"JOURNAL_REVISION_CONFLICT"}
    return {**decision,"executionEnabled":False}
