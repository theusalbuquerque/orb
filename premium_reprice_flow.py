"""Guarded orchestration for accepted plan changes. No implicit retries of financial writes."""
from datetime import date,datetime,timezone,timedelta
from decimal import Decimal
from hashlib import sha256
import json,re,uuid
from premium_reprice import PRICES,prepare_reprice,verify_reprice

def require(ok,reason):
    if not ok: raise ValueError(reason)

def identifier(value,prefix):
    require(isinstance(value,str) and re.fullmatch(prefix+r"[A-Za-z0-9]+",value),"INVALID_PROVIDER_ID")
    return value

def cents(obj):
    return Decimal(str(obj["value"]))*100

def scrub(rows):
    # Store fingerprints, never receipt URLs or card data.
    keys=("paymentDate","confirmedDate","clientPaymentDate","creditDate","transactionReceiptUrl")
    return [{**p,**{k:sha256(str(p[k]).encode()).hexdigest() if p.get(k) else None for k in keys}} for p in rows]

def encode(plan):
    return {**plan,"next_due":plan["next_due"].isoformat(),"rows":{
        k:[v[0].isoformat(),int(v[1]),v[2],list(v[3])] for k,v in plan["rows"].items()}}

def decode(raw):
    return {**raw,"next_due":date.fromisoformat(raw["next_due"]),"rows":{
        k:(date.fromisoformat(v[0]),Decimal(v[1]),v[2],tuple(v[3])) for k,v in raw["rows"].items()}}

def validate_receipt(row,receipt,sub):
    require(receipt.get("id")==row["receipt"] and receipt.get("subscription")==row["contract"]
        and receipt.get("customer")==sub.get("customer") and sub.get("id")==row["contract"]
        and receipt.get("status") in ("CONFIRMED","RECEIVED") and receipt.get("deleted") is not True
        and receipt.get("billingType")=="CREDIT_CARD" and cents(receipt)==row["paidCents"],"PAID_RECEIPT_CHANGED")
    return identifier(sub.get("customer"),"cus_")

def validate_proration(row,payment,customer):
    require(row["prorationState"]=="verified" and row["prorationCustomer"]==customer
        and payment.get("id")==row["prorationPayment"] and payment.get("customer")==customer
        and payment.get("checkoutSession")==row["prorationCheckout"] and not payment.get("subscription")
        and not payment.get("installment") and payment.get("deleted") is not True
        and payment.get("status") in ("CONFIRMED","RECEIVED") and payment.get("billingType")=="CREDIT_CARD"
        and cents(payment)==row["chargeCents"],"PRORATION_REVIEW_REQUIRED")

async def advance(actor,operation,rpc,provider,now,*,enabled=False):
    # The provider adapter is unreachable without the server-owned deployment gate.
    if enabled is not True: return {"state":"blocked","reason":"PRODUCTION_DISABLED"}
    async def call(action,**fields):
        return await rpc("orb_reprice_dispatch",{"p_actor":actor,"p_id":operation,"p_action":action,**fields})
    row=await call("read")
    require(row.get("operation")==operation and row.get("owner")==actor and row.get("executionEnabled") is False,"OPERATION_MISMATCH")
    contract=identifier(row["contract"],"sub_")
    require(row["current"] in PRICES and row["target"] in PRICES and row["current"]!=row["target"]
        and row["renewalCents"]==PRICES[row["target"]] and type(row["chargeCents"]) is int and row["chargeCents"]>=0,"QUOTE_MISMATCH")
    upgrade=PRICES[row["target"]]>PRICES[row["current"]]
    delta=PRICES[row["target"]]-PRICES[row["current"]]
    # The accepted quote remains the authority; these are additional catalog
    # invariants, never a fresh price calculation after acceptance.
    require(0<=row["chargeCents"]<=max(0,delta),"PRORATION_AMOUNT_OUT_OF_RANGE")
    if not upgrade or (row["current"]=="individual" and row["target"]=="duo"):
        require(row["chargeCents"]==0,"UNEXPECTED_IMMEDIATE_CHARGE")
    if row["state"] not in ("prepared","requested","verified"): return {"state":"review"}
    if row["state"]=="verified" and (not upgrade or row["upgradeApplied"]):
        return {"state":"completed" if upgrade else "scheduled"}
    sub,payments=await provider.read(contract)
    receipt=await provider.payment(identifier(row["receipt"],"pay_"))
    customer=validate_receipt(row,receipt,sub)
    renewal=datetime.fromisoformat(row["renewal"].replace("Z","+00:00")).astimezone(timezone(timedelta(hours=-3))).date()
    require(now<renewal,"RENEWAL_PERIOD_CHANGED")
    # Check the whole contract before asking the customer to pay any difference.
    if row["state"]=="prepared":
        plan=prepare_reprice(sub,scrub(payments),contract=contract,customer=customer,current=row["current"],target=row["target"],renewal=renewal,now=now)
        require(any(p.get("id")==row["receipt"] and p.get("status") in ("CONFIRMED","RECEIVED") and cents(p)==row["paidCents"] for p in payments),"PAID_RECEIPT_ABSENT")
    if row["chargeCents"]>0 and row["prorationState"]!="verified":
        require(row["state"]=="prepared","PRORATION_STATE_CHANGED")
        args={"p_actor":actor,"p_id":operation}
        claim=await rpc("orb_reprice_proration",{**args,"p_action":"claim","p_customer":customer})
        require(claim.get("id")==operation and claim.get("chargeCents")==row["chargeCents"] and claim.get("executionEnabled") is False,"PRORATION_CLAIM_INVALID")
        if claim.get("won") is True:
            # A timeout leaves requested state for review, never creates another checkout.
            checkout=await provider.create_proration(operation,customer,row["chargeCents"])
            require(isinstance(checkout,str) and re.fullmatch(r"[A-Za-z0-9_-]+",checkout),"CHECKOUT_INVALID")
            claim=await rpc("orb_reprice_proration",{**args,"p_action":"bind","p_checkout":checkout})
        if claim.get("state")=="bound":
            return {"state":"awaiting_payment","checkoutId":claim["checkoutId"]}
        return {"state":"review","reason":"PRORATION_CHECKOUT_UNRESOLVED"}
    if row["chargeCents"]>0:
        validate_proration(row,await provider.payment(identifier(row["prorationPayment"],"pay_")),customer)
    if row["state"]=="prepared":
        snap=encode(plan)
        claimed=await call("claim",p_revision=row["revision"],p_snapshot=snap)
        if claimed.get("won") is not True: return {"state":"review","reason":"CLAIM_LOST"}
        require(claimed.get("state")=="requested" and claimed.get("snapshot")==snap and claimed.get("revision")==row["revision"]+1,"CLAIM_MISMATCH")
        row=claimed
        # A provider settlement may race with the database claim. Re-read the
        # exact contract and full payment listing before the one allowed PUT.
        fresh_sub,fresh_payments=await provider.read(contract)
        fresh_receipt=await provider.payment(identifier(row["receipt"],"pay_"))
        fresh_customer=validate_receipt(row,fresh_receipt,fresh_sub)
        fresh_plan=prepare_reprice(fresh_sub,scrub(fresh_payments),contract=contract,
            customer=fresh_customer,current=row["current"],target=row["target"],renewal=renewal,now=now)
        require(fresh_customer==customer and encode(fresh_plan)==snap,"CONTRACT_CHANGED_BEFORE_DISPATCH")
        if row["chargeCents"]>0:
            validate_proration(row,await provider.payment(identifier(row["prorationPayment"],"pay_")),customer)
        try:
            await provider.update(contract,plan["payload"])
        except Exception:
            return {"state":"requested","reason":"PROVIDER_OUTCOME_UNKNOWN"}
    else:
        snap=row["snapshot"];plan=decode(snap)
        require(plan["contract"]==contract and plan["customer"]==customer and plan["target_cents"]==row["renewalCents"],"SNAPSHOT_MISMATCH")
    sub,payments=await provider.read(contract)
    verify_reprice(plan,sub,scrub(payments))
    if row["state"]!="verified":
        confirmed=await call("confirm",p_revision=row["revision"],p_snapshot=snap)
        if confirmed.get("won") is not True: return {"state":"review","reason":"CONFIRMATION_UNKNOWN"}
        require(confirmed.get("state")=="verified","CONFIRMATION_MISMATCH")
    if upgrade:
        applied=await rpc("orb_reprice_apply_upgrade",{"p_actor":actor,"p_id":operation})
        require(applied.get("planId")==row["target"] and (applied.get("applied") is True or applied.get("duplicate") is True),"UPGRADE_APPLICATION_REVIEW")
        return {"state":"completed"}
    return {"state":"scheduled"}
