"""Verify the renewal amount against trusted, period-specific billing terms.
This module does not record receipts or grant access.
"""
from datetime import datetime, date, time, timezone, timedelta
from decimal import Decimal
from premium_reprice import PRICES

def renewal_start(payment):
    due=date.fromisoformat(payment.get("originalDueDate") or payment["dueDate"])
    return datetime.combine(due,time.min,tzinfo=timezone(timedelta(hours=-3)))

async def inspect_renewal_terms(rpc,payment,subscription,intent):
    if (not intent.get("subscriptionId") or subscription.get("id")!=intent["subscriptionId"]
        or payment.get("subscription")!=subscription["id"]
        or not payment.get("customer") or payment["customer"]!=subscription.get("customer")
        or payment.get("billingType")!="CREDIT_CARD" or subscription.get("billingType")!="CREDIT_CARD"
        or subscription.get("cycle")!="MONTHLY"
        or payment.get("status") not in ("CONFIRMED","RECEIVED")
        or payment.get("deleted") is True or subscription.get("deleted") is True
        or (payment.get("checkoutSession") and payment["checkoutSession"]!=intent.get("checkoutId"))):
        raise ValueError("RENEWAL_IDENTITY_MISMATCH")
    start=renewal_start(payment)
    terms=await rpc("orb_reprice_renewal_terms",{"p_contract":subscription["id"],"p_period_start":start.isoformat()})
    if not isinstance(terms,dict) or terms.get("executionEnabled") is not False:
        raise ValueError("RENEWAL_TERMS_UNAVAILABLE")
    source=terms.get("source")
    if source not in ("original","verified_change"):
        raise ValueError("RENEWAL_TERMS_REVIEW")
    amount=terms.get("amountCents")
    if type(amount) is not int or amount<=0 or Decimal(str(payment["value"]))*100!=amount:
        raise ValueError("RENEWAL_AMOUNT_MISMATCH")
    if source=="original":
        if amount!=intent.get("amountCents") or terms.get("planId")!=intent.get("planId"):
            raise ValueError("ORIGINAL_TERMS_MISMATCH")
    else:
        if not terms.get("termsId") or PRICES.get(terms.get("planId"))!=amount:
            raise ValueError("UPDATED_TERMS_MISMATCH")
        effective=datetime.fromisoformat(terms["effectiveAt"].replace("Z","+00:00"))
        if effective.tzinfo is None or effective>start:
            raise ValueError("EFFECTIVE_DATE_MISMATCH")
    return {"source":source,"planId":terms["planId"],"amountCents":amount,
            "termsId":terms.get("termsId"),"executionEnabled":False}
