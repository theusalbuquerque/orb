"""Persistent journal and tightly scoped Asaas Sandbox provider for the restored Duo fixture."""
import re
import uuid
from datetime import date
from decimal import Decimal

def _require(ok, reason):
    if not ok: raise ValueError(reason)

def encode(plan):
    # This isolated fixture must contain only the single pending invoice.
    rows={}
    for pid,(due,cents,status,captured) in plan["rows"].items():
        _require(status=="PENDING" and not any(captured) and cents==2897,"Unsafe fixture snapshot")
        rows[pid]=[due.isoformat(),int(cents),status,list(captured)]
    _require(len(rows)==1 and plan["target_cents"]==1197 and plan["payload"]=={"value":11.97,"updatePendingPayments":True},"Unexpected fixture plan")
    return {"contract":plan["contract"],"customer":plan["customer"],"next_due":plan["next_due"].isoformat(),
        "rows":rows,"target_cents":1197,"payload":plan["payload"]}

def decode(raw):
    plan={**raw,"next_due":date.fromisoformat(raw["next_due"]),
        "rows":{pid:(date.fromisoformat(v[0]),Decimal(v[1]),v[2],tuple(v[3])) for pid,v in raw["rows"].items()}}
    _require(encode(plan)==raw,"Invalid persisted snapshot")
    return plan

class SandboxRepriceJournal:
    def __init__(self,rpc,owner,checkout,contract,customer):
        self.rpc=rpc;self.owner=str(uuid.UUID(owner));self.checkout=checkout
        self.contract=contract;self.customer=customer;self.operation=None;self.revision=None
    async def _call(self,action,**extra):
        row=await self.rpc("orb_sandbox_reprice",{"p_owner":self.owner,"p_checkout":self.checkout,
            "p_contract":self.contract,"p_customer":self.customer,"p_action":action,**extra})
        if row=={"won":False}: return row
        _require(isinstance(row,dict) and row.get("won") is True and row.get("owner")==self.owner
            and row.get("contract")==self.contract and row.get("state") in ("prepared","requested","verified")
            and type(row.get("revision")) is int and row["revision"]>=0,"Invalid journal response")
        op=str(uuid.UUID(row["operation"]))
        _require(self.operation in (None,op),"Operation changed")
        self.operation=op;self.revision=row["revision"]
        if row.get("snapshot") is not None:
            row={**row,"snapshot":decode(row["snapshot"])}
        return row
    async def reserve(self):
        return await self._call("reserve")
    async def read(self):
        return await self._call("read")
    async def claim(self,revision,plan):
        row=await self._call("claim",p_revision=revision,p_snapshot=encode(plan))
        return row.get("state")=="requested" and row.get("revision")==revision+1 and row.get("snapshot")==plan
    async def confirm(self,plan):
        rev=self.revision
        row=await self._call("confirm",p_revision=rev,p_snapshot=encode(plan))
        return row.get("state")=="verified" and row.get("revision")==rev+1 and row.get("snapshot")==plan

class SandboxRepriceProvider:
    environment="sandbox"
    base="https://api-sandbox.asaas.com/v3"
    # Exact disposable checkout independently matched to the user-confirmed invoice.
    checkout="d3a15679-562b-4bd2-ae59-578e3a42ecd2"
    invoice="23766757"
    due="2026-12-16"
    next_due="2027-01-16"
    def __init__(self,client,key,checkout):
        _require(checkout==self.checkout and bool(key),"Disposable checkout required")
        self.client=client;self.contract=None;self.customer=None;self.payment=None
        self.headers={"access_token":key,"User-Agent":"OrbMusic/Sandbox","Accept":"application/json"}
    async def _request(self,method,path,**kwargs):
        r=await self.client.request(method,self.base+path,headers=self.headers,follow_redirects=False,**kwargs)
        r.raise_for_status()
        obj=r.json()
        _require(isinstance(obj,dict),"Provider response invalid")
        return obj
    async def _list(self,path,params):
        obj=await self._request("GET",path,params={**params,"limit":100})
        _require(obj.get("hasMore") is False and isinstance(obj.get("data"),list),"Incomplete fixture listing")
        return obj["data"]
    async def resolve(self):
        rows=await self._list("/payments",{"billingType":"CREDIT_CARD","dueDate[ge]":self.due,"dueDate[le]":self.due})
        found=[p for p in rows if p.get("checkoutSession")==self.checkout and str(p.get("invoiceNumber"))==self.invoice]
        _require(len(found)==1,"Fixture not uniquely linked")
        p=found[0]
        _require(bool(re.fullmatch(r"sub_[A-Za-z0-9]+",p.get("subscription") or "")) and bool(re.fullmatch(r"cus_[A-Za-z0-9]+",p.get("customer") or "")) and bool(p.get("id")),"Fixture identity invalid")
        self.contract=p["subscription"];self.customer=p["customer"];self.payment=p["id"]
        await self.read(self.contract)
        return self.contract,self.customer
    async def read(self,contract):
        _require(self.contract is not None and contract==self.contract,"Contract mismatch")
        sub=await self._request("GET","/subscriptions/"+contract)
        rows=await self._list("/subscriptions/"+contract+"/payments",{})
        _require(sub.get("id")==contract and sub.get("customer")==self.customer and sub.get("nextDueDate")==self.next_due and len(rows)==1,"Fixture contract changed")
        p=rows[0]
        _require(p.get("id")==self.payment and p.get("subscription")==contract and p.get("customer")==self.customer and p.get("checkoutSession")==self.checkout and str(p.get("invoiceNumber"))==self.invoice and p.get("dueDate")==self.due and p.get("status")=="PENDING" and p.get("deleted") is not True,"Fixture invoice changed")
        _require(not any(p.get(k) for k in ("paymentDate","confirmedDate","clientPaymentDate","creditDate","transactionReceiptUrl")),"Unexpected capture")
        return sub,rows
    async def update(self,contract,payload):
        _require(payload=={"value":11.97,"updatePendingPayments":True},"Forbidden fixture update")
        from premium_reprice import prepare_reprice
        sub,rows=await self.read(contract)
        # Read again immediately before dispatch; no retry after ambiguous PUT.
        plan=prepare_reprice(sub,rows,contract=contract,customer=self.customer,current="family",target="duo",renewal=date.fromisoformat(self.due),now=date.today())
        _require(plan["payload"]==payload,"Fixture no longer eligible")
        await self._request("PUT","/subscriptions/"+contract,json=payload)
