"""Single-dispatch repricing orchestration. Production dispatch intentionally disabled.
The journal must implement atomic, durable claim and confirmation. Tests use fakes.
"""
from premium_reprice import prepare_reprice, verify_reprice

async def execute_reprice(context, journal, provider, now):
    def result(state,reason):
        return {"state":state,"reason":reason,"entitlementGranted":False}
    if provider.environment!="sandbox":
        return result("blocked","PRODUCTION_DISABLED")
    row=await journal.read()
    if row.get("operation")!=context["operation"] or row.get("contract")!=context["contract"] or row.get("owner")!=context["owner"]:
        return result("blocked","JOURNAL_IDENTITY_MISMATCH")
    state=row.get("state")
    if state=="verified":
        return result("verified","ALREADY_VERIFIED")
    if state not in ("prepared","requested"):
        return result("blocked","JOURNAL_REVIEW")
    if context.get("accepted") is not True or context.get("receiptVerified") is not True:
        return result("blocked","ACCEPTANCE_OR_RECEIPT_REQUIRED")
    if context["chargeCents"]>0 and context.get("prorationVerified") is not True:
        return result("blocked","PRORATION_REQUIRED")
    try:
        if state=="prepared":
            sub,payments=await provider.read(context["contract"])
            plan=prepare_reprice(sub,payments,contract=context["contract"],
                customer=context["customer"],current=context["current"],target=context["target"],
                renewal=context["renewal"],now=now)
            # A durable snapshot is written before dispatch. Only the winner may PUT.
            if not await journal.claim(row["revision"],plan):
                return result("blocked","CLAIM_LOST")
            try:
                await provider.update(context["contract"],plan["payload"])
            except Exception:
                return result("requested","PROVIDER_OUTCOME_UNKNOWN")
        else:
            plan=row["snapshot"]
            if plan["contract"]!=context["contract"] or plan["customer"]!=context["customer"]:
                return result("blocked","SNAPSHOT_MISMATCH")
        sub,payments=await provider.read(context["contract"])
        verify_reprice(plan,sub,payments)
        if not await journal.confirm(plan):
            return result("requested","CONFIRMATION_UNKNOWN")
        return result("verified","PRICE_UPDATE_VERIFIED")
    except Exception:
        # Reconcile using GET only; never retry a potentially dispatched PUT.
        return result("review","RECONCILIATION_REQUIRED")
