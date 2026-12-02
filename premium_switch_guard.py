"""Fail-closed decision engine for subscription replacement.

Pure decisions only. No provider requests, writes, entitlements or cancellations.
Evidence must be built from server-verified records, never from client claims.
A future pending payment is NOT proof of reusable payment authorization.
"""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

TIERS={"individual":(697,1),"duo":(1197,2),"family":(2897,7)}

@dataclass(frozen=True)
class SwitchQuote:
    owner: str
    group: str
    old_provider: str
    old_contract: str
    old_receipt: str
    current: str
    target: str
    paid_cents: int
    charge_cents: int
    renewal_cents: int
    period_start: datetime
    period_end: datetime
    quoted_at: datetime
    expires_at: datetime
    accepted_at: datetime
    retained: tuple[str,...]=()

@dataclass(frozen=True)
class SwitchEvidence:
    owner: str
    group: str
    old_provider: str
    old_contract: str
    old_receipt: str
    current: str
    paid_cents: int
    period_start: datetime
    period_end: datetime
    members: tuple[str,...]=()
    old_receipt_valid: bool=False
    old_recurrence_active: bool=False
    old_recurrence_retired: bool=False
    old_pending_clear: bool=False
    new_owner: str|None=None
    new_contract: str|None=None
    new_amount_cents: int|None=None
    new_first_due: datetime|None=None
    new_authorization_verified: bool=False
    new_recurrence_active: bool=False
    new_no_early_capture: bool=False
    proration_owner: str|None=None
    proration_receipt: str|None=None
    proration_cents: int|None=None
    proration_confirmed: bool=False
    proration_unused: bool=False
    new_renewal_paid: bool=False
    switch_applied: bool=False

def _aware(value):
    return isinstance(value,datetime) and value.tzinfo is not None and value.utcoffset() is not None

def _micros(delta):
    return (delta.days*86400+delta.seconds)*1000000+delta.microseconds

def decide_switch(q:SwitchQuote,e:SwitchEvidence,now:datetime):
    """Return the next permitted logical step; never execute it.

    Once an irreversible retirement is observed, an ambiguous state must be
    reconciled, never restart a second checkout or reactivate the old contract.
    """
    def result(step,reason):
        return {"step":step,"reason":reason,"executionEnabled":False,
                "preservePaidThrough":q.period_end.isoformat() if _aware(q.period_end) else None}
    if not all(_aware(x) for x in (q.period_start,q.period_end,q.quoted_at,q.expires_at,q.accepted_at,now,e.period_start,e.period_end)):
        return result("review","INVALID_DATE")
    if (q.current not in TIERS or q.target not in TIERS or q.current==q.target
        or q.old_provider not in ("asaas","mercadopago")
        or not all(isinstance(x,str) and x for x in (q.owner,q.group,q.old_contract,q.old_receipt))
        or type(q.paid_cents) is not int or q.paid_cents<=0
        or type(q.charge_cents) is not int or type(q.renewal_cents) is not int
        or not q.period_start<=q.quoted_at<=q.accepted_at<=q.expires_at
        or q.accepted_at>=q.period_end or now<q.accepted_at
        or not 27<= (q.period_end-q.period_start).total_seconds()/86400<=32):
        return result("review","INVALID_QUOTE")
    if (e.owner,e.group,e.old_provider,e.old_contract,e.old_receipt,e.current,e.paid_cents,e.period_start,e.period_end)!=(
        q.owner,q.group,q.old_provider,q.old_contract,q.old_receipt,q.current,q.paid_cents,q.period_start,q.period_end):
        return result("review","OLD_SNAPSHOT_CHANGED")
    if e.old_receipt_valid is not True:
        return result("review","OLD_RECEIPT_NOT_VERIFIED")
    if e.old_recurrence_active is True and e.old_recurrence_retired is True:
        return result("review","OLD_RECURRENCE_CONFLICT")
    downgrade=TIERS[q.target][1]<TIERS[q.current][1]
    expected=0
    if q.target=="family" and not downgrade:
        expected=int((Decimal(max(0,TIERS[q.target][0]-q.paid_cents))*
            Decimal(_micros(q.period_end-q.quoted_at))/Decimal(_micros(q.period_end-q.period_start))).quantize(Decimal("1"),rounding=ROUND_HALF_UP))
    if q.charge_cents!=expected or q.renewal_cents!=TIERS[q.target][0]:
        return result("review","QUOTE_PRICE_MISMATCH")
    if (len(set(e.members))!=len(e.members) or q.owner not in e.members
        or len(e.members)>TIERS[q.current][1]
        or len(set(q.retained))!=len(q.retained)):
        return result("review","MEMBERSHIP_SNAPSHOT_INVALID")
    if downgrade:
        if (q.owner not in q.retained or not set(q.retained)<=set(e.members)
            or len(q.retained)>TIERS[q.target][1]):
            return result("review","RETAINED_MEMBERS_INVALID")
    elif q.retained:
        return result("review","UNEXPECTED_MEMBER_REMOVAL")
    if e.switch_applied is True:
        # This evaluator is for a bound operation journal, not entitlement reads.
        if e.old_recurrence_retired is True and e.old_pending_clear is True:
            return result("complete","ALREADY_APPLIED")
        return result("review","APPLIED_WITH_UNVERIFIED_RETIREMENT")
    if not e.new_contract:
        return result("review" if e.old_recurrence_retired else "await_new_recurrence","NEW_RECURRENCE_REQUIRED")
    if (e.new_owner!=q.owner or (q.old_provider=="asaas" and e.new_contract==q.old_contract)
        or e.new_amount_cents!=q.renewal_cents):
        return result("review","NEW_CONTRACT_MISMATCH")
    if e.new_first_due!=q.period_end:
        return result("review","BILLING_DATE_MISMATCH")
    if e.new_authorization_verified is not True or e.new_recurrence_active is not True or e.new_no_early_capture is not True:
        return result("review" if e.old_recurrence_retired else "await_authorization","NEW_AUTHORIZATION_NOT_VERIFIED")
    if q.charge_cents:
        if (e.proration_owner!=q.owner or not e.proration_receipt
            or e.proration_receipt==q.old_receipt or e.proration_cents!=q.charge_cents
            or e.proration_confirmed is not True or e.proration_unused is not True):
            return result("review" if e.old_recurrence_retired else "await_proration","PRORATION_NOT_VERIFIED")
    elif e.proration_receipt or e.proration_confirmed or e.proration_cents not in (None,0):
        return result("review","UNEXPECTED_PRORATION")
    if now>=q.period_end and e.new_renewal_paid is not True:
        return result("review","NEW_RENEWAL_NOT_PAID")
    if e.old_recurrence_retired is not True:
        if e.old_recurrence_active is not True or now>=q.period_end:
            return result("review","OLD_RETIREMENT_UNKNOWN")
        return result("retire_old","ALL_PRECONDITIONS_VERIFIED")
    if e.old_pending_clear is not True:
        return result("review","OLD_PENDING_CHARGES_UNVERIFIED")
    if downgrade and now<q.period_end:
        return result("await_renewal","KEEP_CURRENT_MEMBERS_UNTIL_RENEWAL")
    return result("apply_once","VERIFIED_CUTOVER")
