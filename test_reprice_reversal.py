import unittest
from unittest.mock import AsyncMock,patch
from fastapi import HTTPException
import billing_api as b

class ReversalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.event=dict(eventType="PAYMENT_REFUNDED",paymentId="pay_delta",processed=False)
        self.payment=dict(id="pay_delta",checkoutSession="checkout_delta",customer="cus_test",billingType="CREDIT_CARD",value=7.93,status="REFUNDED")
    async def check(self,ok):
        rpc=AsyncMock(side_effect=[self.event,{"processed":True,"action":"restore_paid_plan","providerChanged":False}])
        with patch.object(b,"_billing_rpc",rpc),patch.object(b,"_asaas_verified_object",AsyncMock(return_value=self.payment)):
            if ok:
                self.assertTrue((await b._reconcile_asaas_lifecycle("evt_1"))["processed"])
                self.assertEqual(rpc.call_args.args[0],"orb_reprice_reverse_proration")
                self.assertEqual(rpc.call_args.args[1]["p_amount"],793)
            else:
                with self.assertRaises(HTTPException): await b._reconcile_asaas_lifecycle("evt_1")
                self.assertEqual(rpc.await_count,1)
    async def test_refund(self): await self.check(True)
    async def test_chargeback(self):
        self.event["eventType"]="PAYMENT_CHARGEBACK_REQUESTED"
        self.payment["status"]="CHARGEBACK_REQUESTED"
        await self.check(True)
    async def test_stale_refund_event(self):
        self.payment["status"]="CONFIRMED"
        await self.check(False)
    async def test_missing_checkout(self):
        self.payment.pop("checkoutSession")
        await self.check(False)
    async def test_invalid_amount(self):
        self.payment["value"]=7.931
        await self.check(False)
    async def test_installment(self):
        self.payment["installment"]="other"
        await self.check(False)
