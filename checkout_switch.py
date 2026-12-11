"""Verified unpaid checkout switching. Never cancels an authorized or paid contract."""
import asyncio, logging
import httpx
from mp_shared_checkout import actor_id,reservation_from,verify_subscription,require
class Switcher:
    def __init__(self,management,rpc,close_asaas):
        self.m,self.rpc,self.close_asaas=management,rpc,close_asaas
    async def no_charges(self,item):
        try:
            invoice_page=await self.m.runtime.mp_get("GET","/authorized_payments/search",{"preapproval_id":item.subscription_id})
            require(invoice_page.get("results")==[] and isinstance(invoice_page.get("paging"),dict)
                    and type(invoice_page["paging"].get("total")) is int and invoice_page["paging"]["total"]==0,
                    "SWITCH_PAYMENT_REVIEW")
            invoices=[]
        except httpx.HTTPStatusError as exc:
            logging.getLogger("orb.billing.switch").warning("Switch invoice search HTTP=%s",exc.response.status_code)
            raise
        require(invoices==[],"SWITCH_PAYMENT_REVIEW")
        try:
            data=await self.m.runtime.mp_get("GET","/v1/payments/search",{"external_reference":item.reference,"limit":1,"offset":0})
        except httpx.HTTPStatusError as exc:
            logging.getLogger("orb.billing.switch").warning("Switch payment search HTTP=%s",exc.response.status_code)
            raise
        require(data.get("results")==[] and isinstance(data.get("paging"),dict)
                and type(data["paging"].get("total")) is int and data["paging"]["total"]==0,"SWITCH_PAYMENT_REVIEW")
    async def verify_closed(self,item):
        path="/preapproval/"+item.subscription_id
        try:
            sub=await self.m.mp("GET",path)
        except httpx.HTTPStatusError as exc:
            logging.getLogger("orb.billing.switch").warning("Switch subscription read HTTP=%s",exc.response.status_code)
            raise
        verify_subscription(item,sub)
        require(sub["status"] in ("cancelled","canceled"),"SWITCH_NOT_CANCELLED")
        await self.no_charges(item)
    async def history(self,actor):
        rows=await self.rpc("orb_mp_v2_unpaid_switch_history",{"p_actor":actor_id(actor)})
        require(isinstance(rows,list) and len(rows)<=10,"SWITCH_HISTORY_REVIEW")
        return [reservation_from(r,actor,r["tier"],self.m.owner_of) for r in rows]
    async def close_mp(self,actor,intent):
        raw=await self.rpc("orb_mp_v2_switch_context",{"p_actor":actor_id(actor),"p_intent":actor_id(intent)})
        item=reservation_from(raw,actor,raw.get("tier"),self.m.owner_of)
        require(item.intent==intent and item.subscription_id is not None,"SWITCH_REVIEW_REQUIRED")
        path="/preapproval/"+item.subscription_id
        try:
            sub=await self.m.mp("GET",path)
        except httpx.HTTPStatusError as exc:
            logging.getLogger("orb.billing.switch").warning("Switch subscription read HTTP=%s",exc.response.status_code)
            raise
        verify_subscription(item,sub)
        require(sub["status"] in ("pending","cancelled","canceled"),"SWITCH_PAYMENT_REVIEW")
        await self.no_charges(item)
        if sub["status"]=="pending":
            try:await self.m.mp("PUT",path,{"status":"cancelled"})
            except httpx.HTTPStatusError as exc:
                logging.getLogger("orb.billing.switch").warning("Switch cancellation HTTP=%s",exc.response.status_code)
            except (httpx.HTTPError,TimeoutError,ValueError):pass
        await self.verify_closed(item)
        require(await self.rpc("orb_mp_v2_finish_unpaid_switch",{"p_actor":actor,"p_intent":intent,
            "p_subscription_id":item.subscription_id}) is True,"SWITCH_REVIEW_REQUIRED")
    async def close(self,actor,pending):
        require(isinstance(pending,dict) and pending.get("state")=="created","SWITCH_REVIEW_REQUIRED")
        if pending["provider"]=="mercadopago":await self.close_mp(actor,pending["id"])
        elif pending["provider"]=="asaas":await self.close_asaas(actor,pending["id"])
        else:raise ValueError("SWITCH_REVIEW_REQUIRED")
