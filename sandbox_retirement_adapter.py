"""Persistent sandbox retirement journal adapter. No public mutation route."""
import uuid

class SandboxRetirementJournal:
    def __init__(self,rpc,owner,operation):
        self.rpc=rpc
        self.owner=str(uuid.UUID(str(owner)))
        self.operation=str(uuid.UUID(str(operation)))
    async def _call(self,action,revision=None,contract=None):
        result=await self.rpc("orb_sandbox_retirement",{"p_owner":self.owner,
            "p_id":self.operation,"p_action":action,"p_revision":revision,"p_contract":contract})
        if result is None and action!="read":
            return None
        if (not isinstance(result,dict) or result.get("id")!=self.operation
            or result.get("owner")!=self.owner or result.get("state") not in
            ("prepared","retirement_requested","retirement_verified")
            or type(result.get("revision")) is not int):
            raise RuntimeError("Invalid retirement journal")
        return result
    async def read(self):
        return await self._call("read")
    async def claim(self,revision,contract):
        r=await self._call("claim",revision,contract)
        return bool(r and r["state"]=="retirement_requested" and r["contract"]==contract and r["revision"]==revision+1)
    async def confirm(self,contract):
        r=await self._call("confirm",contract=contract)
        return bool(r and r["state"]=="retirement_verified" and r["contract"]==contract)
