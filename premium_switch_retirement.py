"""Retirement protocol for isolated tests; no production adapter is registered.
The journal claim must be durable and exclusive before dispatch.
A claimed operation is never dispatched again, even after a timeout.
"""
from premium_switch_guard import decide_switch

async def retire_in_sandbox(quote,evidence,now,journal,provider):
    if getattr(provider,"environment",None)!="sandbox":
        return {"state":"blocked","reason":"SANDBOX_ONLY"}
    decision=decide_switch(quote,evidence,now)
    record=await journal.read()
    if record["contract"]!=quote.old_contract or record["owner"]!=quote.owner:
        return {"state":"review","reason":"JOURNAL_LINK_MISMATCH"}
    if record["state"]=="retirement_verified":
        return {"state":"retirement_verified"}
    if record["state"]=="retirement_requested":
        # Reconcile only: no second cancellation, including after a crash
        # between claiming the operation and sending the request.
        return await reconcile_retirement(quote,journal,provider)
    if record["state"]!="prepared" or decision["step"]!="retire_old":
        return {"state":"blocked","reason":decision["reason"]}
    if not await journal.claim(record["revision"],quote.old_contract):
        return {"state":"review","reason":"CLAIM_CONFLICT"}
    try:
        await provider.retire(quote.old_contract)
    except Exception:
        return {"state":"retirement_requested","reason":"AMBIGUOUS_PROVIDER_RESULT"}
    return await reconcile_retirement(quote,journal,provider)

async def reconcile_retirement(quote,journal,provider):
    try:
        evidence=await provider.inspect_retirement(quote.old_contract)
    except Exception:
        return {"state":"retirement_requested","reason":"PROVIDER_READ_FAILED"}
    if (not isinstance(evidence,dict) or evidence.get("contract")!=quote.old_contract
        or evidence.get("retired") is not True or evidence.get("pendingClear") is not True):
        return {"state":"retirement_requested","reason":"RETIREMENT_NOT_VERIFIED"}
    if not await journal.confirm(quote.old_contract):
        return {"state":"review","reason":"CONFIRM_CONFLICT"}
    return {"state":"retirement_verified"}
