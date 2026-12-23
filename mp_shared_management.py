"""Staged provider management. No production access at import.
All functions expect a remotely verified Orb identity from billing_api.
"""
from __future__ import annotations
import os
import re
import httpx
from mp_shared_checkout import (
    CATALOG, Reservation, actor_id, plan, require, CheckoutReview,
    reservation_from, verify_subscription, create_or_resume
)

MANAGEMENT_KEY="ORB_MP_SHARED_MANAGEMENT"
MANAGEMENT_VALUE="APPROVED_MP_SHARED_MANAGEMENT"
SALES_KEY="ORB_MP_SHARED_PUBLIC_SALES"
SALES_VALUE="APPROVED_MP_SHARED_CREDIT_CARD"
PROVIDERS=("asaas","mercadopago")

def routes(raw):
    require(isinstance(raw,dict) and type(raw.get("revision")) is int and raw["revision"]>0,
            "ROUTING_INVALID")
    require(all(raw.get(t) in PROVIDERS for t in CATALOG),"ROUTING_INVALID")
    return {k:raw[k] for k in ("revision",*CATALOG)}

def selected_provider(context,tier):
    plan(tier)
    require(isinstance(context,dict) and "openIntent" in context,"CONTEXT_INVALID")
    routing=routes(context.get("routing"))
    pending=context["openIntent"]
    if pending is not None:
        require(isinstance(pending,dict) and pending.get("provider") in PROVIDERS
                and pending.get("state") in ("reserved","created","review"),"CONTEXT_INVALID")
        require(pending.get("tier")==tier,"OTHER_PLAN_PENDING")
        require(pending.get("state")!="review","CHECKOUT_REVIEW_REQUIRED")
        return pending["provider"]
    return routing[tier]

class Management:
    def __init__(self,*,runtime,rpc,sign_reference,owner_of,asaas_checkout,asaas_ready,
                 shared_released,paid_projection,back_url):
        self.runtime,self.rpc=runtime,rpc
        self.sign_reference,self.owner_of=sign_reference,owner_of
        self.asaas_checkout,self.asaas_ready=asaas_checkout,asaas_ready
        self.shared_released,self.paid_projection=shared_released,paid_projection
        self.back_url=back_url

    def enabled(self):
        return os.getenv(MANAGEMENT_KEY,"")==MANAGEMENT_VALUE

    def sales(self):
        return self.enabled() and self.runtime.enabled() and os.getenv(SALES_KEY,"")==SALES_VALUE

    def pilot(self, actor, tier):
        return (self.enabled() and self.runtime.enabled() and tier=="individual"
            and os.getenv("ORB_MP_INDIVIDUAL_PILOT","")=="APPROVED_INDIVIDUAL_PILOT"
            and bool(actor) and actor==os.getenv("ORB_MP_INDIVIDUAL_PILOT_OWNER",""))

    def check_owner(self,identity):
        require(self.enabled(),"MANAGEMENT_DISABLED")
        require(identity.get("developer") is True,"OWNER_ONLY")

    async def get_routing(self,identity):
        self.check_owner(identity)
        return routes(await self.rpc("orb_mp_v2_routing",{}))

    async def set_routing(self,identity,revision,individual,duo,family):
        self.check_owner(identity)
        r=routes(dict(revision=revision,individual=individual,duo=duo,family=family))
        if any(r[t]=="mercadopago" for t in CATALOG):
            require(self.sales(),"MP_SALES_DISABLED")
        if any(r[t]=="asaas" for t in CATALOG):
            require(self.asaas_ready(),"ASAAS_SALES_DISABLED")
        return routes(await self.rpc("orb_mp_v2_set_routing",{
            "p_revision":revision,"p_individual":individual,"p_duo":duo,"p_family":family}))

    async def catalog(self):
        require(self.enabled(),"MANAGEMENT_DISABLED")
        r=routes(await self.rpc("orb_mp_v2_routing",{}))
        return {"revision":r["revision"],"plans":[{"id":t,"priceCents":plan(t)[0],"seats":plan(t)[1],
            "provider":r[t],"available":(t=="individual" or self.shared_released(t)) and
                (self.sales() if r[t]=="mercadopago" else self.asaas_ready())}
            for t in CATALOG],"currency":"BRL"}

    async def context(self,actor):
        ctx=await self.rpc("orb_mp_v2_route_context",{"p_actor":actor_id(actor)})
        if self.pilot(actor,"individual"):
            require(isinstance(ctx,dict),"CONTEXT_INVALID")
            ctx={**ctx,"routing":{**routes(ctx.get("routing")),"individual":"mercadopago"}}
        return ctx

    async def mp(self,method,path,payload=None,*,pilot=False):
        if method=="GET":
            return await self.runtime.mp_get(method,path,payload)
        require((method=="POST" and path=="/preapproval" and (self.sales() or pilot))
                or (method=="PUT" and re.fullmatch(r"/preapproval/[A-Za-z0-9_-]{1,200}",path)
                    and payload=={"status":"cancelled"}),"PROVIDER_WRITE_DISABLED")
        require(bool(self.runtime.token),"MP_PROVIDER_NOT_CONFIGURED")
        # No automatic retry. Ambiguous POST is retained for manual review.
        async with httpx.AsyncClient(timeout=httpx.Timeout(12.0,connect=3.0),follow_redirects=False) as client:
            r=await client.request(method,"https://api.mercadopago.com"+path,
                json=payload,headers={"Authorization":"Bearer "+self.runtime.token,"Accept":"application/json"})
            r.raise_for_status()
            value=r.json()
            require(isinstance(value,dict),"PROVIDER_RESPONSE_INVALID")
            return value

    async def checkout(self,identity,authorization,tier,*,chosen_provider=None):
        require(self.enabled(),"MANAGEMENT_DISABLED")
        require(identity.get("developer") is False,"USE_SANDBOX_FOR_DEVELOPER")
        actor=actor_id(identity.get("id"));plan(tier)
        require(tier=="individual" or self.shared_released(tier),"SHARED_NOT_RELEASED")
        context=await self.context(actor)
        provider=selected_provider(context,tier)
        if chosen_provider is not None:
            require(chosen_provider in PROVIDERS,"INVALID_PROVIDER")
            require(context["openIntent"] is None or provider==chosen_provider,"CHECKOUT_ALREADY_OPEN")
            provider=chosen_provider
        if provider=="asaas":
            require(self.asaas_ready(),"ASAAS_SALES_DISABLED")
            return await self.asaas_checkout(identity,authorization,tier)
        pilot=self.pilot(actor,tier)
        require(self.sales() or pilot,"MP_SALES_DISABLED")
        snapshot=await self.rpc("orb_premium_v2_checkout_preflight",{"p_actor":actor})
        require(isinstance(snapshot,dict) and snapshot.get("hasMembership") is False
                and snapshot.get("hasCourtesy") is False and snapshot.get("legacyLinks")==[],
                "EXISTING_PREMIUM_OR_PREFLIGHT_UNAVAILABLE")
        pending=context["openIntent"]
        ref=self.sign_reference(actor)
        if pending is not None:
            ref=pending.get("reference")
            require(isinstance(ref,str) and self.owner_of(ref)==actor,"REFERENCE_MISMATCH")
            require(isinstance(pending.get("subscriptionId"),str),"AMBIGUOUS_CHECKOUT_REVIEW_REQUIRED")
        item=Reservation(actor,actor_id(pending["id"]) if pending else actor,tier,ref,
                         pending is None,pending.get("subscriptionId") if pending else None)
        await self.runtime.legacy_preflight(item)
        async def scoped_mp(method,path,payload=None):
            return await self.mp(method,path,payload, pilot=True) if pilot else await self.mp(method,path,payload)
        return await create_or_resume(actor=actor,tier=tier,email=identity["email"],
            back_url=self.back_url,reference=ref,owner_of=self.owner_of,rpc=self.rpc,mp=scoped_mp)

    async def cancel(self,identity):
        # No sales dependency: cancellation remains available when new sales
        # are paused. Keep management on while any MP contracts exist.
        if not self.enabled():
            return None
        actor=actor_id(identity.get("id"))
        ctx=await self.rpc("orb_mp_v2_cancel_context",{"p_actor":actor})
        if ctx is None:
            return None
        require(isinstance(ctx,dict) and ctx.get("provider")=="mercadopago","CANCEL_CONTEXT_INVALID")
        require(ctx.get("role")=="owner","GROUP_OWNER_ONLY")
        raw=ctx.get("intent")
        require(isinstance(raw,dict),"CANCEL_CONTEXT_INVALID")
        item=reservation_from(raw,actor,raw.get("tier"),self.owner_of)
        require(item.subscription_id is not None,"CANCEL_CONTEXT_INVALID")
        gid=actor_id(ctx.get("groupId"))
        path="/preapproval/"+item.subscription_id
        before=await self.mp("GET",path)
        verify_subscription(item,before)
        if before["status"] not in ("cancelled","canceled"):
            # After a lost response, read once. Never repeat the PUT blindly.
            try:
                await self.mp("PUT",path,{"status":"cancelled"})
            except (httpx.HTTPError,TimeoutError,ValueError):
                pass
        after=await self.mp("GET",path)
        verify_subscription(item,after)
        require(after["status"] in ("cancelled","canceled"),"CANCELLATION_NOT_CONFIRMED")
        result=await self.rpc("orb_mp_v2_confirm_cancel",{"p_actor":actor,"p_intent":item.intent,
            "p_subscription_id":item.subscription_id})
        require(isinstance(result,dict) and result.get("cancelled") is True
                and result.get("groupId")==gid,"CANCEL_NOT_PERSISTED")
        state=await self.paid_projection(identity)
        if state is None:
            state={"userId":actor,"premium":False,"provider":"mercadopago","premiumSource":"billing",
                   "premiumPlan":None,"currency":"BRL","checkoutRef":None,"developer":False,
                   "amount":0.0,"premiumExpiresAt":None}
        require(state.get("userId")==actor and state.get("provider")=="mercadopago","CANCEL_PROJECTION_MISMATCH")
        return {**state,"status":"canceled","billingActive":False,"nextRenewalAt":None,
                "cancelAtPeriodEnd":state.get("premium") is True,"automaticRefund":False,
                "cancellationMode":"stop_renewal_keep_paid_period"}
