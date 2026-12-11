"""Staged Mercado Pago reconciliation. Only provider GETs and service-only RPCs.
No card collection, checkout creation, charge, cancellation request or refund.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import hmac
import logging
import re

from mp_shared_checkout import (
    CheckoutReview, reservation_from, require, provider_id, verify_subscription,
    verified_receipt, plan, cents, date, month_after
)

TOPICS = {"subscription_preapproval", "subscription_authorized_payment", "payment"}
log = logging.getLogger("orb.billing.mp_shared")


def event_fields(topic, resource):
    require(isinstance(topic, str) and topic in TOPICS, "UNSUPPORTED_EVENT")
    require(isinstance(resource, str), "INVALID_EVENT_RESOURCE")
    if topic == "subscription_preapproval":
        provider_id(resource)
        # The official signature uses lowercase alphanumeric IDs.
        require(resource == resource.lower(), "NONCANONICAL_RESOURCE")
    else:
        require(re.fullmatch(r"[0-9]{1,30}", resource) is not None, "INVALID_EVENT_RESOURCE")
    return topic, resource


def verified_notification(*, secret, signature, request_id, query_id, body):
    """Validate the signed URL identifier; never trust an unsigned body ID."""
    require(isinstance(secret, str) and bool(secret), "WEBHOOK_SECRET_MISSING")
    require(isinstance(body, dict), "INVALID_EVENT")
    require(isinstance(signature, str) and len(signature) <= 512
            and isinstance(request_id, str)
            and re.fullmatch(r"[A-Za-z0-9_.-]{1,200}", request_id) is not None,
            "INVALID_SIGNATURE")
    require(isinstance(query_id, str) and query_id == query_id.lower(), "INVALID_EVENT_RESOURCE")
    data = body.get("data")
    require(isinstance(data, dict) and str(data.get("id") or "") == query_id, "EVENT_ID_MISMATCH")
    fields = {}
    for part in signature.split(","):
        key, sep, value = part.partition("=")
        key, value = key.strip(), value.strip()
        require(sep and key in ("ts", "v1") and key not in fields, "INVALID_SIGNATURE")
        fields[key] = value
    ts, sig = fields.get("ts", ""), fields.get("v1", "")
    require(re.fullmatch(r"[0-9]{1,20}", ts) is not None
            and re.fullmatch(r"[0-9a-f]{64}", sig) is not None, "INVALID_SIGNATURE")
    expected = hmac.new(secret.encode(), f"id:{query_id};request-id:{request_id};ts:{ts};".encode(),
                        hashlib.sha256).hexdigest()
    require(hmac.compare_digest(expected, sig), "INVALID_SIGNATURE")
    # Retries can be old. Replay safety comes from fetching authoritative
    # current provider state and idempotent DB writes, not from event time.
    return event_fields(body.get("type"), query_id)


def payment_id(raw):
    require(type(raw) in (int, str) and re.fullmatch(r"[0-9]{1,30}", str(raw)) is not None,
            "INVALID_PAYMENT_ID")
    return str(raw)


async def queue_notification(rpc, topic, resource):
    topic, resource = event_fields(topic, resource)
    require(await rpc("orb_mp_v2_enqueue", {"p_topic": topic, "p_resource": resource}) is True,
            "EVENT_STORAGE_UNAVAILABLE")


class Reconciler:
    """Dependencies are authenticated, no-retry provider client and service RPC.
    Return 'unlinked' for legacy payments; the existing legacy handler stays intact.
    No client-supplied payment is trusted. No write to MP is made here.
    """
    def __init__(self, rpc, mp, owner_of, legacy_preflight, now=None):
        self.rpc, self.mp, self.owner_of, self.legacy_preflight = rpc, mp, owner_of, legacy_preflight
        self.now = now or (lambda: datetime.now(timezone.utc))

    async def get(self, path, params=None):
        result = await self.mp("GET", path, params)
        require(isinstance(result, dict), "PROVIDER_RESPONSE_INVALID")
        return result

    async def lookup(self, *, sid=None, ref=None, pid=None):
        raw = await self.rpc("orb_mp_v2_lookup", {
            "p_subscription": sid, "p_reference": ref, "p_payment": pid})
        if raw is None:
            return None
        require(isinstance(raw, dict), "LINK_RESPONSE_INVALID")
        item = reservation_from(raw, raw.get("userId"), raw.get("tier"), self.owner_of)
        require(item.subscription_id is not None, "LINK_NOT_BOUND")
        if sid is not None:
            require(item.subscription_id == sid, "SUBSCRIPTION_MISMATCH")
        if ref is not None:
            require(item.reference == ref, "REFERENCE_MISMATCH")
        return item

    async def subscription(self, item):
        sub = await self.get("/preapproval/" + item.subscription_id)
        verify_subscription(item, sub)
        return sub

    async def invoices(self, item):
        # Read a bounded complete list. Incomplete scans never silently
        # conclude that a charge is unrelated.
        out, offset = [], 0
        for _ in range(10):
            page = await self.get("/authorized_payments/search", {
                "preapproval_id": item.subscription_id, "limit": 50, "offset": offset})
            rows, paging = page.get("results"), page.get("paging")
            require(isinstance(rows, list) and isinstance(paging, dict)
                    and type(paging.get("total")) is int and paging["total"] >= 0
                    and len(rows) <= 50, "INCOMPLETE_INVOICE_SCAN")
            require(all(isinstance(r, dict) and r.get("preapproval_id") == item.subscription_id
                        for r in rows), "INVOICE_SUBSCRIPTION_MISMATCH")
            out.extend(rows)
            offset += len(rows)
            if offset >= paging["total"]:
                return out
            require(bool(rows), "INCOMPLETE_INVOICE_SCAN")
        raise CheckoutReview("INVOICE_SCAN_LIMIT")

    def invoice_identity(self, item, invoice):
        require(invoice.get("preapproval_id") == item.subscription_id
                and invoice.get("external_reference") in (None, "", item.reference)
                and invoice.get("currency_id") == "BRL"
                and cents(invoice.get("transaction_amount")) == plan(item.tier)[0],
                "INVOICE_MISMATCH")

    def payment_identity(self, item, pid, payment):
        require(payment_id(payment.get("id")) == pid
                and payment.get("external_reference") in (None, "", item.reference)
                and payment.get("currency_id") == "BRL"
                and cents(payment.get("transaction_amount")) == plan(item.tier)[0],
                "PAYMENT_MISMATCH")

    @staticmethod
    def reversal(payment):
        status = payment.get("status")
        if status == "charged_back":
            return "charged_back"
        if status == "refunded":
            return "refunded"
        if status == "in_mediation":
            return "review"
        try:
            amount = Decimal(str(payment["transaction_amount_refunded"]))
            require(amount.is_finite() and amount >= 0, "REFUND_EVIDENCE_INVALID")
        except (KeyError, InvalidOperation, TypeError, ValueError):
            raise CheckoutReview("REFUND_EVIDENCE_REQUIRED") from None
        if amount > 0 or payment.get("refunds"):
            return "partially_refunded"
        return None

    async def hold(self, item, pid, reason):
        v = await self.rpc("orb_mp_v2_hold_receipt", {
            "p_actor": item.actor, "p_intent": item.intent,
            "p_subscription_id": item.subscription_id, "p_payment_id": pid, "p_reason": reason})
        require(isinstance(v, dict) and v.get("held") is True, "HOLD_NOT_PERSISTED")
        return "held"

    async def settle(self, item, invoice, payment=None):
        self.invoice_identity(item, invoice)
        ip = invoice.get("payment")
        if ip is None or (isinstance(ip, dict) and not ip.get("id")):
            return "pending"
        require(isinstance(ip, dict), "INVALID_INVOICE_PAYMENT")
        pid = payment_id(ip.get("id"))
        payment = payment if payment is not None else await self.get("/v1/payments/" + pid)
        self.payment_identity(item, pid, payment)
        reason = self.reversal(payment)
        if reason:
            return await self.hold(item, pid, reason)
        recorded = await self.lookup(pid=pid)
        if recorded is not None:
            require(recorded.intent == item.intent and recorded.actor == item.actor
                    and recorded.subscription_id == item.subscription_id,
                    "PAYMENT_LINK_CONFLICT")
            if payment.get("status") != "approved" or payment.get("status_detail") != "accredited":
                return await self.hold(item, pid, "review")
            # Never re-grant an already recorded or held payment, even if the
            # contract has since been cancelled. Revocation is a separate path.
            return "recorded"
        if payment.get("status") != "approved" or ip.get("status") != "approved":
            return "pending"
        start = date(invoice.get("debit_date"))
        now = self.now()
        if month_after(start) <= now:
            return "historical"
        if start > now:
            raise CheckoutReview("PAID_PERIOD_NOT_STARTED")
        sub = await self.subscription(item)
        if sub["status"] != "authorized":
            # A paid/cancelled race without a receipt needs financial review.
            raise CheckoutReview("PAID_CONTRACT_NOT_AUTHORIZED")
        # Recheck cross-provider conflicts before each grant. The dependency
        # excludes this exact verified MP contract from the legacy scan.
        await self.legacy_preflight(item)
        # Re-fetch payment after slower conflict check to reduce stale approval.
        payment = await self.get("/v1/payments/" + pid)
        self.payment_identity(item, pid, payment)
        reason = self.reversal(payment)
        if reason:
            return await self.hold(item, pid, reason)
        sub = await self.subscription(item)
        r = verified_receipt(item, sub, invoice, payment, now=self.now())
        v = await self.rpc("orb_mp_v2_apply_receipt", {
            "p_actor": r["actor"], "p_intent": r["intent"], "p_reference": item.reference,
            "p_subscription_id": r["providerSubscriptionId"], "p_payment_id": r["providerPaymentId"],
            "p_amount_cents": r["amountCents"], "p_paid_at": r["paidAt"],
            "p_period_start": r["periodStart"], "p_period_end": r["periodEnd"]})
        require(isinstance(v, dict) and (v.get("applied") is True or v.get("duplicate") is True),
                "RECEIPT_NOT_PERSISTED")
        return "applied"

    async def process(self, topic, resource):
        topic, resource = event_fields(topic, resource)
        if topic == "subscription_authorized_payment":
            inv = await self.get("/authorized_payments/" + resource)
            require(payment_id(inv.get("id")) == resource, "INVOICE_ID_MISMATCH")
            sid = provider_id(inv.get("preapproval_id"))
            item = await self.lookup(sid=sid)
            if item is None:
                return "unlinked"
            return await self.settle(item, inv)

        if topic == "payment":
            payment = await self.get("/v1/payments/" + resource)
            require(payment_id(payment.get("id")) == resource, "PAYMENT_ID_MISMATCH")
            item = await self.lookup(pid=resource)
            known = item is not None
            if not item:
                ref = payment.get("external_reference")
                if isinstance(ref, str) and self.owner_of(ref):
                    item = await self.lookup(ref=ref)
            if item is None:
                # No link: legacy handler still runs. A future invoice event
                # or periodic scan of bound subscriptions can recover the link.
                return "unlinked"
            self.payment_identity(item, resource, payment)
            reason = self.reversal(payment)
            if known:
                # A bound receipt is sufficient linkage for a current-state
                # update. Repeated approval never creates another entitlement.
                if reason:
                    return await self.hold(item, resource, reason)
                if payment.get("status") != "approved" or payment.get("status_detail") != "accredited":
                    return await self.hold(item, resource, "review")
                return "recorded"
            matches = [inv for inv in await self.invoices(item)
                       if isinstance(inv.get("payment"), dict)
                       and str(inv["payment"].get("id") or "") == resource]
            require(len(matches) == 1, "PAYMENT_INVOICE_LINK_REVIEW")
            inv = await self.get("/authorized_payments/" + payment_id(matches[0].get("id")))
            require(payment_id((inv.get("payment") or {}).get("id")) == resource,
                    "PAYMENT_INVOICE_LINK_REVIEW")
            return await self.settle(item, inv, payment)

        item = await self.lookup(sid=resource)
        if item is None:
            return "unlinked"
        sub = await self.subscription(item)
        if sub["status"] in ("cancelled", "canceled"):
            v = await self.rpc("orb_mp_v2_confirm_cancel", {
                "p_actor": item.actor, "p_intent": item.intent,
                "p_subscription_id": item.subscription_id})
            require(isinstance(v, dict) and v.get("cancelled") is True, "CANCEL_NOT_PERSISTED")
            return "cancelled"
        if sub["status"] != "authorized":
            return "pending"
        # Process oldest first. Only current period and reversals are eligible.
        rows = await self.invoices(item)
        for row in sorted(rows, key=lambda x: str(x.get("debit_date") or "")):
            # Historical periods are irrelevant for a new grant. Current
            # receipts have their own payment probes, including after cancel.
            start = date(row.get("debit_date"))
            if month_after(start) <= self.now():
                continue
            ip = row.get("payment")
            if start > self.now() and (not isinstance(ip, dict) or ip.get("status") != "approved"):
                continue
            inv_id = payment_id(row.get("id"))
            full = await self.get("/authorized_payments/" + inv_id)
            require(payment_id(full.get("id")) == inv_id, "INVOICE_ID_MISMATCH")
            await self.settle(item, full)
        return "reconciled"


async def work_once(rpc, reconciler):
    row = await rpc("orb_mp_v2_claim_event", {})
    if row is None:
        return "idle"
    require(isinstance(row, dict), "INVALID_CLAIM")
    topic, resource = event_fields(row.get("topic"), row.get("resourceId"))
    lease = row["lease"]
    success = False
    outcome = "retry"
    try:
        # Bound work to less than the lease. A timeout does not mark completion.
        outcome = await asyncio.wait_for(reconciler.process(topic, resource), timeout=120)
        success = True
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("MP shared reconciliation deferred type=%s", type(exc).__name__)
    result = await rpc("orb_mp_v2_finish_event", {
        "p_topic": topic, "p_resource": resource, "p_lease": lease, "p_success": success})
    require(type(result) is bool, "INVALID_FINISH_RESPONSE")
    return outcome if result else "lease_lost"
