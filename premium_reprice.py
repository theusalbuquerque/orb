"""Fail-closed preparation and reconciliation of an in-place Asaas price change.
No network calls or entitlement writes. Caller must bind a durable accepted quote.
"""
from datetime import date
from decimal import Decimal

PRICES = {"individual":697,"duo":1197,"family":2897}

def _require(ok, reason):
    if not ok:
        raise ValueError(reason)

def _cents(obj):
    return Decimal(str(obj["value"]))*100

def _snapshot(sub, payments, contract, customer):
    _require(sub.get("id")==contract and sub.get("customer")==customer and bool(customer), "CONTRACT_MISMATCH")
    _require(sub.get("status")=="ACTIVE" and sub.get("deleted") is not True and sub.get("cycle")=="MONTHLY" and sub.get("billingType")=="CREDIT_CARD", "CONTRACT_NOT_ACTIVE")
    due=date.fromisoformat(sub["nextDueDate"])
    rows={}
    for p in payments:
        pid=p.get("id")
        _require(bool(pid) and pid not in rows and p.get("subscription")==contract and p.get("customer")==customer and p.get("billingType")=="CREDIT_CARD","PAYMENT_MISMATCH")
        _require(p.get("deleted") is not True,"DELETED_PAYMENT_REVIEW")
        status=p.get("status")
        _require(status in ("PENDING","CONFIRMED","RECEIVED"),"PAYMENT_STATE_REVIEW")
        captured=tuple(p.get(k) for k in ("paymentDate","confirmedDate","clientPaymentDate","creditDate","transactionReceiptUrl"))
        _require(status!="PENDING" or not any(captured),"PENDING_CAPTURE_REVIEW")
        rows[pid]=(date.fromisoformat(p["dueDate"]),_cents(p),status,captured)
    return due,rows

def prepare_reprice(sub,payments,*,contract,customer,current,target,renewal,now):
    """Payments must be a complete provider listing. Renewal is trusted paid-through date."""
    _require(current in PRICES and target in PRICES and current!=target,"INVALID_PLAN")
    _require(isinstance(renewal,date) and isinstance(now,date) and renewal>now,"RENEWAL_REVIEW")
    next_due,rows=_snapshot(sub,payments,contract,customer)
    _require(_cents(sub)==PRICES[current],"CURRENT_PRICE_MISMATCH")
    pending=[v for v in rows.values() if v[2]=="PENDING"]
    _require(all(v[0]>=renewal and v[1]==PRICES[current] for v in pending),"PENDING_PERIOD_REVIEW")
    _require(all(v[0]<renewal for v in rows.values() if v[2]!="PENDING"),"PAID_FUTURE_REVIEW")
    _require(min([next_due]+[v[0] for v in pending])==renewal,"RENEWAL_DATE_MISMATCH")
    return {"contract":contract,"customer":customer,"next_due":next_due,"rows":rows,
        "target_cents":PRICES[target],"payload":{"value":PRICES[target]/100,"updatePendingPayments":bool(pending)}}

def verify_reprice(prepared,sub,payments):
    due,rows=_snapshot(sub,payments,prepared["contract"],prepared["customer"])
    _require(due==prepared["next_due"] and _cents(sub)==prepared["target_cents"],"UPDATED_CONTRACT_REVIEW")
    _require(rows.keys()==prepared["rows"].keys(),"PAYMENT_SET_CHANGED")
    for pid,old in prepared["rows"].items():
        expected=(old[0],prepared["target_cents"],old[2],old[3]) if old[2]=="PENDING" else old
        _require(rows[pid]==expected,"UPDATED_PAYMENT_REVIEW")
    return {"priceUpdateVerified":True,"futureCaptureVerified":False,"entitlementGranted":False}
