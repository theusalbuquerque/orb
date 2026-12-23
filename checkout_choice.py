"""External checkout chooser. Session capabilities are short-lived, hashed in RAM,
not database payment intents. A service restart invalidates them safely."""
from __future__ import annotations
import asyncio, hashlib, os, re, secrets, time
from dataclasses import dataclass, field
from urllib.parse import urlsplit,parse_qs
from orb_plan_dates import client_zone
from mp_shared_checkout import CATALOG, actor_id, plan, require, CheckoutReview
from mp_shared_management import selected_provider
PROVIDERS=("asaas","mercadopago")
PAGE_PATH="/api/billing/premium/choose"
TTL=300
MAX_SESSIONS=512
def policy(raw):
    require(isinstance(raw,dict) and type(raw.get("revision")) is int and raw["revision"]>0,"INVALID_POLICY")
    result={"revision":raw["revision"]}
    for t in CATALOG:
        a=raw.get(t)
        require(isinstance(a,list) and all(isinstance(x,str) and x in PROVIDERS for x in a)
                and len(a)==len(set(a)),"INVALID_POLICY")
        result[t]=[p for p in PROVIDERS if p in a]
    return result

def safe_destination(raw, actor, tier, provider):
    require(isinstance(raw,dict) and raw.get("provider")==provider and raw.get("planTier")==tier
        and raw.get("userId")==actor and raw.get("currency")=="BRL" and raw.get("status")=="pending"
        and raw.get("requiresConfirmation") is False and raw.get("amount")==plan(tier)[0]/100,"CHECKOUT_MISMATCH")
    actor_id(raw.get("checkoutRef"))
    url=raw.get("checkoutUrl")
    require(isinstance(url,str),"CHECKOUT_MISMATCH")
    u=urlsplit(url)
    require(u.scheme=="https" and u.username is None and u.password is None and u.port is None and not u.fragment,"CHECKOUT_MISMATCH")
    key="id" if provider=="asaas" else "preapproval_id"
    require((provider=="asaas" and u.netloc=="asaas.com" and u.path=="/checkoutSession/show") or
        (provider=="mercadopago" and u.netloc in ("www.mercadopago.com.br","mercadopago.com.br") and u.path=="/subscriptions/checkout"),"CHECKOUT_MISMATCH")
    ids=parse_qs(u.query).get(key,[])
    require(len(ids)==1 and re.fullmatch(r"[A-Za-z0-9_.-]{1,200}",ids[0]),"CHECKOUT_MISMATCH")
    return url

@dataclass
class Session:
    id:str
    actor:str
    tier:str
    authorization:str=field(repr=False)
    expires:float
    lock:asyncio.Lock=field(default_factory=asyncio.Lock,repr=False)
    chosen:str|None=None
    launch_zone:object=field(default_factory=client_zone.get,repr=False)

class Chooser:
    def __init__(self, *, management, rpc, verify, origin, clock=time.monotonic, switcher=None):
        self.management=management;self.rpc=rpc;self.verify=verify;self.clock=clock
        self.origin=origin.rstrip("/")
        u=urlsplit(self.origin)
        require(u.scheme=="https" and u.netloc=="orb-4mrh.onrender.com" and not u.path and not u.query and not u.fragment,"INVALID_ORIGIN")
        self.sessions={}
        self.switcher=switcher
    def enabled(self):
        return self.management.enabled() and os.getenv("ORB_PAYMENT_CHOOSER","")=="APPROVED_EXTERNAL_CHOOSER"
    async def settings(self):
        require(self.enabled(),"CHOOSER_DISABLED")
        return policy(await self.rpc("orb_checkout_choice_policy",{}))
    async def save(self, identity, raw):
        self.management.check_owner(identity)
        require(self.enabled(),"CHOOSER_DISABLED")
        value=policy(raw)
        return policy(await self.rpc("orb_checkout_choice_set",{
            "p_revision":value["revision"],**{"p_"+t:value[t] for t in CATALOG}}))
    async def owner_settings(self, identity):
        self.management.check_owner(identity)
        return await self.settings()
    def available(self, actor, tier, settings):
        if tier!="individual" and not self.management.shared_released(tier):return []
        return [p for p in PROVIDERS if (p=="asaas" and p in settings[tier] and self.management.asaas_ready())
            or (p=="mercadopago" and ((p in settings[tier] and self.management.sales()) or self.management.pilot(actor,tier)))]
    async def options(self, actor, tier):
        settings=await self.settings()
        available=self.available(actor,tier,settings)
        context=await self.management.context(actor)
        pending=context.get("openIntent")
        if pending is not None:
            p=selected_provider(context,tier)
            # Preserve the existing provider; never silently create a second
            # contract. A paused provider cannot create another checkout.
            available=[x for x in available if x==p]
        return available,pending is not None
    async def catalog(self,identity):
        require(identity.get("developer") is False,"USE_SANDBOX_FOR_DEVELOPER")
        actor=actor_id(identity["id"]);settings=await self.settings()
        return {"userId":actor,"revision":settings["revision"],"currency":"BRL","plans":[
            {"id":t,"priceCents":plan(t)[0],"seats":plan(t)[1],
             "provider":(self.available(actor,t,settings) or ["asaas"])[0],
             "available":bool(self.available(actor,t,settings))} for t in CATALOG]}
    def prune(self):
        now=self.clock()
        for k,v in list(self.sessions.items()):
            if v.expires<=now and not v.lock.locked():del self.sessions[k]
    async def create(self,identity,authorization,tier):
        require(self.enabled(),"CHOOSER_DISABLED")
        require(identity.get("developer") is False,"USE_SANDBOX_FOR_DEVELOPER")
        actor=actor_id(identity["id"]);plan(tier)
        require(isinstance(authorization,str) and authorization.lower().startswith("bearer "),"INVALID_SESSION")
        options,_=await self.options(actor,tier)
        require(bool(options) or (self.switcher is not None and await self.can_switch(actor,tier)),"NO_PROVIDER_AVAILABLE")
        self.prune()
        # Bound memory and invalidate old unused sessions for the same account.
        for k,v in list(self.sessions.items()):
            if v.actor==actor and not v.lock.locked():del self.sessions[k]
        require(len(self.sessions)<MAX_SESSIONS,"CHOOSER_BUSY")
        from uuid import uuid4
        token=secrets.token_urlsafe(32)
        s=Session(str(uuid4()),actor,tier,authorization,self.clock()+TTL)
        self.sessions[hashlib.sha256(token.encode()).hexdigest()]=s
        return {"userId":actor,"sessionId":s.id,"planTier":tier,"amount":plan(tier)[0]/100,
            "currency":"BRL","expiresIn":TTL,"selectionUrl":self.origin+PAGE_PATH+"#"+token,
            "status":"select_provider","requiresConfirmation":False}
    def get(self, token):
        require(self.enabled(),"CHOOSER_DISABLED")
        require(isinstance(token,str) and re.fullmatch(r"[A-Za-z0-9_-]{43}",token),"INVALID_SESSION")
        self.prune()
        s=self.sessions.get(hashlib.sha256(token.encode()).hexdigest())
        require(s is not None and s.expires>self.clock(),"SESSION_EXPIRED")
        client_zone.set(s.launch_zone)
        return s
    async def identity(self,s):
        require(s.expires>self.clock(),"SESSION_EXPIRED")
        user=await self.verify(s.authorization)
        require(user.get("developer") is False and user.get("id")==s.actor,"INVALID_SESSION")
        return user
    async def can_switch(self,actor,tier):
        if self.switcher is None:return False
        ctx=await self.management.context(actor)
        pending=ctx.get("openIntent")
        if not isinstance(pending,dict) or pending.get("tier")!=tier or pending.get("state")!="created":return False
        return any(p!=pending.get("provider") for p in self.available(actor,tier,await self.settings()))
    async def switch(self,token):
        s=self.get(token)
        async with s.lock:
            await self.identity(s)
            require(await self.can_switch(s.actor,s.tier),"SWITCH_NOT_AVAILABLE")
            ctx=await self.management.context(s.actor)
            pending=ctx.get("openIntent")
            require(isinstance(pending,dict) and pending.get("tier")==s.tier,"SWITCH_REVIEW_REQUIRED")
            await self.switcher.close(s.actor,pending)
            options,locked=await self.options(s.actor,s.tier)
            require(not locked and bool(options),"SWITCH_REVIEW_REQUIRED")
            s.chosen=None
            return {"closed":True,"providers":options}

    async def describe(self,token):
        s=self.get(token)
        async with s.lock:
            await self.identity(s)
            available,locked=await self.options(s.actor,s.tier)
            if s.chosen:available=[p for p in available if p==s.chosen]
            return {"plan":s.tier,"amountCents":plan(s.tier)[0],"seats":plan(s.tier)[1],
                "providers":available,"locked":locked or s.chosen is not None,
                "canSwitch":await self.can_switch(s.actor,s.tier)}
    async def choose(self,token,provider):
        s=self.get(token)
        require(provider in PROVIDERS,"INVALID_PROVIDER")
        async with s.lock:
            identity=await self.identity(s)
            available,_=await self.options(s.actor,s.tier)
            require(provider in available and s.chosen in (None,provider),"PROVIDER_UNAVAILABLE_OR_PENDING")
            # Pin selection before provider I/O, even if the request fails.
            s.chosen=provider
            result=await self.management.checkout(identity,s.authorization,s.tier,chosen_provider=provider)
            return {"checkoutUrl":safe_destination(result,s.actor,s.tier,provider)}
