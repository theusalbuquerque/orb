"""Orb Premium MP hosted checkout, staging core. No card data, no live writes on import."""
from __future__ import annotations
import calendar
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation
import re
from urllib.parse import urlsplit, parse_qs
from uuid import UUID

CATALOG={"individual":(697,1,"Orb Premium Individual"),
         "duo":(1197,2,"Orb Premium Duo"),
         "family":(2897,7,"Orb Premium Familia")}
class CheckoutReview(ValueError):
    """Fail closed; caller must not create a second checkout on ambiguity."""

def require(ok, code):
    if not ok:
        raise CheckoutReview(code)

def actor_id(raw):
    try:
        return str(UUID(raw))
    except (ValueError,TypeError,AttributeError):
        raise CheckoutReview("INVALID_ACTOR") from None

def provider_id(raw):
    require(isinstance(raw,str) and re.fullmatch(r"[A-Za-z0-9_-]{1,200}",raw) is not None,"INVALID_PROVIDER_ID")
    return raw

def cents(raw):
    require(type(raw) in (int,float,str,Decimal),"INVALID_AMOUNT")
    try:
        value=Decimal(str(raw))*100
        require(value.is_finite() and value>0 and value==value.to_integral_value(),"INVALID_AMOUNT")
        return int(value)
    except (InvalidOperation,ValueError,OverflowError):
        raise CheckoutReview("INVALID_AMOUNT") from None

def date(raw):
    try:
        d=datetime.fromisoformat(raw.replace("Z","+00:00"))
        require(d.tzinfo is not None,"INVALID_DATE")
        return d.astimezone(timezone.utc)
    except (ValueError,TypeError,AttributeError):
        raise CheckoutReview("INVALID_DATE") from None

def month_after(d):
    y=d.year+(d.month==12)
    m=1 if d.month==12 else d.month+1
    return d.replace(year=y,month=m,day=min(d.day,calendar.monthrange(y,m)[1]))

def plan(tier):
    require(tier in CATALOG,"INVALID_PLAN")
    return CATALOG[tier]

@dataclass(frozen=True)
class Reservation:
    actor:str
    intent:str
    tier:str
    reference:str
    created:bool
    subscription_id:str|None=None

def reservation_from(raw, actor, tier, owner_of):
    require(isinstance(raw,dict),"INVALID_RESERVATION")
    require(raw.get("provider")=="mercadopago" and raw.get("userId")==actor_id(actor)
            and raw.get("tier")==tier and raw.get("amountCents")==plan(tier)[0]
            and type(raw.get("created")) is bool,"RESERVATION_MISMATCH")
    ref=raw.get("reference")
    require(isinstance(ref,str) and owner_of(ref)==actor_id(actor),"REFERENCE_MISMATCH")
    sid=raw.get("subscriptionId")
    if sid is not None:provider_id(sid)
    require(not raw["created"] or sid is None,"RESERVATION_MISMATCH")
    return Reservation(actor_id(actor),actor_id(raw.get("id")),tier,ref,raw["created"],sid)

def hosted_payload(item,payer_email,back_url):
    amount,_,reason=plan(item.tier)
    require(isinstance(payer_email,str) and len(payer_email)<=254 and re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+",payer_email),"INVALID_EMAIL")
    require(back_url.startswith("https://"),"INVALID_RETURN")
    return {"reason":reason,"external_reference":item.reference,
            "payer_email":payer_email,"auto_recurring":{"frequency":1,"frequency_type":"months",
            "transaction_amount":amount/100,"currency_id":"BRL"},
            "back_url":back_url,"status":"pending"}

def verify_subscription(item,sub,*,pending_only=False):
    require(isinstance(sub,dict),"INVALID_SUBSCRIPTION")
    sid=provider_id(sub.get("id"))
    require(item.subscription_id is None or sid==item.subscription_id,"SUBSCRIPTION_MISMATCH")
    amount,_,reason=plan(item.tier)
    require(sub.get("external_reference")==item.reference and sub.get("reason")==reason
            and not sub.get("preapproval_plan_id"),"REFERENCE_OR_PLAN_MISMATCH")
    terms=sub.get("auto_recurring")
    require(isinstance(terms,dict) and terms.get("frequency_type")=="months"
            and type(terms.get("frequency")) is int and terms["frequency"]==1
            and terms.get("currency_id")=="BRL" and cents(terms.get("transaction_amount"))==amount
            and not terms.get("free_trial"),"TERMS_MISMATCH")
    allowed=("pending",) if pending_only else ("pending","authorized","paused","cancelled","canceled")
    require(sub.get("status") in allowed,"STATUS_MISMATCH")
    return sid

def checkout_url(item,sub):
    sid=verify_subscription(item,sub,pending_only=True)
    raw=sub.get("init_point")
    require(isinstance(raw,str),"CHECKOUT_URL_MISSING")
    u=urlsplit(raw)
    require(u.scheme=="https" and u.netloc.lower() in ("www.mercadopago.com.br","mercadopago.com.br")
        and u.path=="/subscriptions/checkout" and not u.fragment
        and parse_qs(u.query).get("preapproval_id")==[sid],"CHECKOUT_URL_MISMATCH")
    return raw

async def create_or_resume(*,actor,tier,email,back_url,reference,owner_of,rpc,mp):
    """Dependencies: verified identity, cross-provider preflight BEFORE call,
    service-only durable RPC, no-retry authenticated MP client.
    Reserve before POST; ambiguous POST or bind remains reserved for review.
    Existing reservation is resumed only via GET, never another POST.
    """
    actor=actor_id(actor);plan(tier)
    require(owner_of(reference)==actor,"REFERENCE_MISMATCH")
    raw=await rpc("orb_mp_v2_reserve_checkout",{"p_actor":actor,"p_tier":tier,"p_reference":reference})
    item=reservation_from(raw,actor,tier,owner_of)
    if item.created:
        sub=await mp("POST","/preapproval",hosted_payload(item,email,back_url))
        sid=verify_subscription(item,sub,pending_only=True)
        url=checkout_url(item,sub)
        bound=await rpc("orb_mp_v2_bind_checkout",{"p_actor":actor,"p_intent":item.intent,
                    "p_reference":item.reference,"p_subscription_id":sid})
        require(isinstance(bound,dict) and bound.get("bound") is True
                and bound.get("id")==item.intent and bound.get("subscriptionId")==sid,"BIND_REVIEW_REQUIRED")
    else:
        require(item.subscription_id is not None,"AMBIGUOUS_CHECKOUT_REVIEW_REQUIRED")
        sub=await mp("GET","/preapproval/"+item.subscription_id,None)
        sid=verify_subscription(item,sub)
        require(sub["status"]=="pending","EXISTING_CONTRACT_REVIEW_REQUIRED")
        url=checkout_url(item,sub)
    return {"userId":actor,"checkoutRef":item.intent,"checkoutUrl":url,"status":"pending",
        "provider":"mercadopago","planTier":tier,"amount":plan(tier)[0]/100,
        "currency":"BRL","requiresConfirmation":False}

def verified_receipt(item,sub,invoice,payment,now=None):
    """Pure evidence validation for later transactional entitlement application.
    No grant is made by this function. Caller must fetch objects from MP API."""
    now=now or datetime.now(timezone.utc)
    sid=verify_subscription(item,sub)
    require(item.subscription_id==sid and sub["status"]=="authorized","CONTRACT_NOT_AUTHORIZED")
    require(isinstance(invoice,dict) and isinstance(payment,dict),"INVALID_RECEIPT")
    expected=plan(item.tier)[0]
    require(invoice.get("preapproval_id")==sid and invoice.get("currency_id")=="BRL"
            and invoice.get("external_reference") in (None,"",item.reference)
            and cents(invoice.get("transaction_amount"))==expected,"INVOICE_MISMATCH")
    ip=invoice.get("payment")
    require(isinstance(ip,dict) and ip.get("status")=="approved","PAYMENT_NOT_APPROVED")
    pid=str(ip.get("id") or "")
    require(re.fullmatch(r"[0-9]{1,30}",pid) is not None and str(payment.get("id"))==pid
            and payment.get("status")=="approved" and payment.get("status_detail")=="accredited"
            and payment.get("currency_id")=="BRL" and cents(payment.get("transaction_amount"))==expected
            and payment.get("external_reference") in (None,"",item.reference),"PAYMENT_MISMATCH")
    # Any refund or reversal must take the separate reversal path.
    try:
        require(Decimal(str(payment["transaction_amount_refunded"]))==0 and payment.get("refunds",[])==[],"PAYMENT_REVERSED")
    except (KeyError,InvalidOperation,TypeError,ValueError):
        raise CheckoutReview("REFUND_EVIDENCE_REQUIRED") from None
    start=date(invoice.get("debit_date"));paid=date(payment.get("date_approved"));end=month_after(start)
    require(start<=now and paid<=now and paid<end and start-timedelta(days=7)<=paid and end>now,"INVALID_PAID_PERIOD")
    return {"actor":item.actor,"intent":item.intent,"tier":item.tier,
        "provider":"mercadopago","providerPaymentId":pid,"providerSubscriptionId":sid,
        "amountCents":expected,"paidAt":paid.isoformat(),"periodStart":start.isoformat(),"periodEnd":end.isoformat()}
