"""Sandbox-only HTTP adapter. Requires a separately provisioned disposable contract."""
import re
from datetime import date
from premium_switch_pending import inspect_pending_charges

class SandboxRetirementProvider:
    environment="sandbox"
    base="https://api-sandbox.asaas.com/v3"
    def __init__(self,client,key,contract,customer,cutoff,fixture_reference):
        if not re.fullmatch(r"sub_[A-Za-z0-9]+",contract) or not fixture_reference.startswith("orb-retirement-fixture-"):
            raise ValueError("Disposable fixture required")
        self.client=client
        self.headers={"access_token":key,"Accept":"application/json","User-Agent":"OrbMusic/Sandbox"}
        self.contract=contract
        self.customer=customer
        self.cutoff=cutoff
        self.reference=fixture_reference
    async def _read(self,contract):
        if contract!=self.contract:
            raise ValueError("Contract mismatch")
        r=await self.client.get(self.base+"/subscriptions/"+contract,headers=self.headers)
        if r.status_code==404:
            return None
        r.raise_for_status()
        obj=r.json()
        if obj.get("id")!=contract or obj.get("customer")!=self.customer or obj.get("externalReference")!=self.reference:
            raise ValueError("Fixture identity mismatch")
        return obj
    async def retire(self,contract):
        obj=await self._read(contract)
        if obj is None or obj.get("deleted") is True:
            raise ValueError("Retirement requires verified existing fixture")
        r=await self.client.delete(self.base+"/subscriptions/"+contract,headers=self.headers)
        r.raise_for_status()
    async def _page(self,contract,offset,limit):
        if contract!=self.contract:
            raise ValueError("Contract mismatch")
        r=await self.client.get(self.base+"/subscriptions/"+contract+"/payments",headers=self.headers,params={"offset":offset,"limit":limit})
        r.raise_for_status()
        return r.json()
    async def inspect_retirement(self,contract):
        obj=await self._read(contract)
        # Missing alone is ambiguous; no false confirmation.
        retired=obj is not None and obj.get("deleted") is True
        pending=await inspect_pending_charges(self._page,contract,self.customer,self.cutoff)
        return {"contract":contract,"retired":retired,"pendingClear":pending["verified"]}
