import unittest
from unittest.mock import AsyncMock
from premium_switch_provider import inspect_asaas_contract,ProviderReview

class ProviderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.obj={"id":"sub_test","customer":"cus_test","value":28.97,"cycle":"MONTHLY","billingType":"CREDIT_CARD","status":"ACTIVE","nextDueDate":"2027-01-16"}
        self.read=AsyncMock(return_value=self.obj)
    async def inspect(self):
        return await inspect_asaas_contract(self.read,"sub_test","cus_test",2897)
    async def test_active_not_authorized(self):
        r=await self.inspect()
        self.assertEqual(r["status"],"active")
        self.assertFalse(r["authorizationVerified"])
    async def test_missing_not_retired(self):
        self.read.return_value=None
        self.assertFalse((await self.inspect())["retirementVerified"])
    async def test_deleted_not_pending_clear(self):
        self.obj["deleted"]=True
        r=await self.inspect()
        self.assertTrue(r["retirementVerified"])
        self.assertFalse(r["pendingChargesVerified"])
    async def test_mismatch(self):
        for key,value in [("customer","other"),("id","other"),("value",11.97),("cycle","YEARLY"),("billingType","PIX")]:
            self.read.return_value={**self.obj,key:value}
            with self.assertRaises(ProviderReview): await self.inspect()
