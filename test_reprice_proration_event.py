import unittest,uuid
from unittest.mock import AsyncMock,patch
from fastapi import HTTPException
import billing_api as b

class ProrationEventTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.event={"eventType":"PAYMENT_CONFIRMED","paymentId":"pay_test"}
        self.payment=dict(id="pay_test",checkoutSession="checkout_test",customer="cus_test",value=7.93,billingType="CREDIT_CARD",status="CONFIRMED",paymentDate="2026-12-02")
        self.ctx=dict(id=str(uuid.uuid4()),customer="cus_test",checkoutId="checkout_test",amountCents=793)
    async def check(self,ok):
        rpc=AsyncMock(side_effect=[self.event,self.ctx,{"recorded":True,"entitlementGranted":False}])
        with patch.object(b,"_billing_rpc",rpc),patch.object(b,"_asaas_verified_object",AsyncMock(return_value=self.payment)):
            if ok:
                self.assertFalse((await b._reconcile_verified_asaas_payment("evt_test"))["entitlementGranted"])
                name,args=rpc.call_args.args
                self.assertEqual(name,"orb_reprice_record_proration_event")
                self.assertEqual(args["p_amount"],793)
                self.assertEqual(args["p_id"],self.ctx["id"])
            else:
                with self.assertRaises(HTTPException): await b._reconcile_verified_asaas_payment("evt_test")
                self.assertLessEqual(rpc.await_count,2)
    async def test_valid(self): await self.check(True)
    async def test_amount(self):
        self.payment["value"]=7.94
        await self.check(False)
    async def test_customer(self):
        self.payment["customer"]="cus_other"
        await self.check(False)
    async def test_refund(self):
        self.payment["status"]="REFUNDED"
        await self.check(False)
    async def test_installment(self):
        self.payment["installment"]="installment_test"
        await self.check(False)
    async def test_checkout(self):
        self.payment["checkoutSession"]="another"
        await self.check(False)
    async def test_unknown(self):
        self.ctx=None
        await self.check(False)
