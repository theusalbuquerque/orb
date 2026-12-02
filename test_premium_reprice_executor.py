import unittest
from copy import deepcopy
from datetime import date
from premium_reprice_executor import execute_reprice

class Journal:
    def __init__(self):
        self.row=dict(operation="test",contract="sub_test",owner="owner",state="prepared",revision=0)
        self.winner=True
    async def read(self): return deepcopy(self.row)
    async def claim(self,revision,plan):
        if not self.winner or self.row["state"]!="prepared" or revision!=self.row["revision"]: return False
        self.row.update(state="requested",revision=revision+1,snapshot=deepcopy(plan)); return True
    async def confirm(self,plan):
        if self.row["state"]!="requested" or self.row["snapshot"]!=plan: return False
        self.row["state"]="verified";return True

class Provider:
    environment="sandbox"
    def __init__(self):
        self.calls=0;self.ambiguous=False
        self.sub=dict(id="sub_test",customer="cus_test",status="ACTIVE",cycle="MONTHLY",billingType="CREDIT_CARD",value=11.97,nextDueDate="2027-01-16")
        self.payments=[dict(id="pay_test",subscription="sub_test",customer="cus_test",billingType="CREDIT_CARD",value=11.97,status="PENDING",dueDate="2026-12-16")]
    async def read(self,contract): return deepcopy((self.sub,self.payments))
    async def update(self,contract,payload):
        self.calls+=1; self.sub["value"]=self.payments[0]["value"]=payload["value"]
        if self.ambiguous: raise TimeoutError()

class ExecutorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.j=Journal();self.p=Provider()
        self.ctx=dict(operation="test",owner="owner",contract="sub_test",customer="cus_test",current="duo",target="family",
            renewal=date(2026,12,16),accepted=True,receiptVerified=True,chargeCents=793,prorationVerified=True)
    async def run_step(self):
        return await execute_reprice(self.ctx,self.j,self.p,date(2026,12,2))
    async def test_success_and_replay(self):
        self.assertEqual((await self.run_step())["state"],"verified")
        self.assertEqual((await self.run_step())["reason"],"ALREADY_VERIFIED")
        self.assertEqual(self.p.calls,1)
    async def test_timeout_reconciled_without_retry(self):
        self.p.ambiguous=True
        self.assertEqual((await self.run_step())["state"],"requested")
        self.assertEqual((await self.run_step())["state"],"verified")
        self.assertEqual(self.p.calls,1)
    async def test_lost_claim(self):
        self.j.winner=False
        self.assertEqual((await self.run_step())["reason"],"CLAIM_LOST")
        self.assertEqual(self.p.calls,0)
    async def test_proration_required(self):
        self.ctx["prorationVerified"]=False
        self.assertEqual((await self.run_step())["reason"],"PRORATION_REQUIRED")
        self.assertEqual(self.p.calls,0)
    async def test_production_blocked(self):
        self.p.environment="production"
        self.assertEqual((await self.run_step())["reason"],"PRODUCTION_DISABLED")
        self.assertEqual(self.p.calls,0)
    async def test_wrong_owner(self):
        self.ctx["owner"]="other"
        self.assertEqual((await self.run_step())["reason"],"JOURNAL_IDENTITY_MISMATCH")
        self.assertEqual(self.p.calls,0)
