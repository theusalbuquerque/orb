"""Integration glue for billing_api.py. Staged, disabled by default.
No public sales route is opened by this module.
"""
from __future__ import annotations
import asyncio
import logging
import os
import re
import httpx
from mp_shared_checkout import CheckoutReview, require, verify_subscription
from mp_shared_reconcile import TOPICS, Reconciler, verified_notification, queue_notification, work_once

log=logging.getLogger("orb.billing.mp_shared")
ENABLE_KEY="ORB_MP_SHARED_RECONCILIATION"
ENABLE_VALUE="APPROVED_MP_SHARED_RECONCILIATION"

class Runtime:
    def __init__(self, *, rpc, owner_of, activation_identity, account_rows, token, webhook_secret):
        self.rpc=rpc
        self.owner_of=owner_of
        self.activation_identity=activation_identity
        self.account_rows=account_rows
        self.token=token
        self.webhook_secret=webhook_secret
        self.task=None
        self.reconciler=Reconciler(rpc,self.mp_get,owner_of,self.legacy_preflight)

    def enabled(self):
        return os.getenv(ENABLE_KEY,"")==ENABLE_VALUE and bool(self.token and self.webhook_secret)

    async def mp_get(self,method,path,params=None):
        require(method=="GET" and isinstance(path,str) and (
            path=="/authorized_payments/search" or path=="/preapproval/search" or path=="/v1/payments/search"
            or re.fullmatch(r"/preapproval/[A-Za-z0-9_-]{1,200}",path)
            or re.fullmatch(r"/(?:authorized_payments|v1/payments)/[0-9]{1,30}",path)),
            "INVALID_PROVIDER_READ")
        require(bool(self.token),"MP_PROVIDER_NOT_CONFIGURED")
        async with httpx.AsyncClient(timeout=httpx.Timeout(8.0,connect=3.0),follow_redirects=False) as c:
            r=await c.get("https://api.mercadopago.com"+path,
                params=params,headers={"Authorization":"Bearer "+self.token,"Accept":"application/json"})
            r.raise_for_status()
            value=r.json()
            require(isinstance(value,dict),"PROVIDER_RESPONSE_INVALID")
            return value

    async def legacy_preflight(self,item):
        # Reuse the existing verified Supabase identity and legacy conflict
        # checks. Never grant by matching a payer email. Only the exact MP
        # contract whose signature and durable link were validated is exempt.
        identity=await self.activation_identity(item.actor)
        require(identity.get("id")==item.actor and identity.get("developer") is False,
                "IDENTITY_MISMATCH")
        snapshot=await self.rpc("orb_premium_v2_checkout_preflight",{"p_actor":item.actor})
        require(isinstance(snapshot,dict) and type(snapshot.get("hasCourtesy")) is bool
            and isinstance(snapshot.get("legacyLinks"),list),"PREFLIGHT_INVALID")
        require(not snapshot["hasCourtesy"] and not snapshot["legacyLinks"]
            and not any(row["provider"]=="mercadopago" for row in self.account_rows(identity)),
            "LEGACY_CONFLICT")
        from checkout_switch import Switcher
        # Skip only a previously verified unpaid cancellation, after fresh
        # provider checks of contract, invoices and payments.
        class ReadOnly:
            runtime=self
            owner_of=staticmethod(self.owner_of)
            async def mp(inner,method,path,params=None):
                return await self.mp_get(method,path,params)
        switcher=Switcher(ReadOnly(),self.rpc,None)
        closed={i.subscription_id:i for i in await switcher.history(item.actor)}
        offset=0
        for _ in range(10):
            page=await self.mp_get("GET","/preapproval/search",
                {"payer_email":identity["email"],"limit":20,"offset":offset})
            rows,paging=page.get("results"),page.get("paging")
            require(isinstance(rows,list) and len(rows)<=20 and isinstance(paging,dict)
                and type(paging.get("total")) is int and paging["total"]>=0,"LEGACY_SCAN_INCOMPLETE")
            for row in rows:
                require(isinstance(row,dict),"LEGACY_SCAN_INCOMPLETE")
                if row.get("id")==item.subscription_id:
                    # Full read is validated again just before activation.
                    require(row.get("external_reference")==item.reference,"REFERENCE_MISMATCH")
                    continue
                previous=closed.get(row.get("id"))
                if previous is not None and row.get("external_reference")==previous.reference:
                    await switcher.verify_closed(previous)
                    continue
                reason=str(row.get("reason") or "")
                require(bool(reason) and "orb premium" not in reason.casefold()
                    and self.owner_of(str(row.get("external_reference") or ""))!=item.actor,
                    "LEGACY_CONFLICT")
            offset+=len(rows)
            if offset>=paging["total"]:
                return
            require(bool(rows),"LEGACY_SCAN_INCOMPLETE")
        raise CheckoutReview("LEGACY_SCAN_LIMIT")

    async def accept(self,request,body):
        if not self.enabled() or body.get("type") not in TOPICS:
            return False
        # Caller must already have checked the existing webhook signature.
        # Older deliveries without the canonical URL query parameter remain
        # on the legacy path; scheduled reconciliation covers the new links.
        query_id=request.query_params.get("data.id")
        if not query_id:
            return False
        topic,resource=verified_notification(secret=self.webhook_secret,
            signature=request.headers.get("x-signature"),request_id=request.headers.get("x-request-id"),
            query_id=query_id,body=body)
        await queue_notification(self.rpc,topic,resource)
        return True

    async def loop(self):
        while True:
            try:
                count=await self.rpc("orb_mp_v2_schedule_probes",{})
                require(type(count) is int and 0<=count<=5,"PROBE_RESPONSE_INVALID")
                outcome=await work_once(self.rpc,self.reconciler)
                await asyncio.sleep(10 if outcome=="idle" else 1)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("MP shared worker deferred type=%s",type(exc).__name__)
                await asyncio.sleep(15)

    async def start(self):
        if self.enabled() and (self.task is None or self.task.done()):
            self.task=asyncio.create_task(self.loop())
            log.info("MP shared reconciliation worker enabled (no public checkout)")
    async def stop(self):
        if self.task is not None:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
            self.task=None
