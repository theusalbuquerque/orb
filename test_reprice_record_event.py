import unittest
from unittest.mock import AsyncMock,patch
from fastapi import HTTPException
import billing_api as b

class RepriceRecordTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.event={"eventType":"PAYMENT_CONFIRMED","paymentId":"pay_1"}
        self.intent={"id":"intent","planId":"duo","amountCents":1197,"checkoutId":"chk_1","subscriptionId":"sub_1"}
        self.payment={"id":"pay_1","subscription":"sub_1","checkoutSession":"chk_1","status":"CONFIRMED","billingType":"CREDIT_CARD","customer":"cus_1","value":28.97,"dueDate":"2027-01-16","paymentDate":"2027-01-16"}
        self.sub={"id":"sub_1","cycle":"MONTHLY","billingType":"CREDIT_CARD","customer":"cus_1","value":28.97}
        self.terms={"source":"verified_change","planId":"family","amountCents":2897,"termsId":"test_terms","effectiveAt":"2027-01-16T03:00:00+00:00","executionEnabled":False}
    async def run_case(self,valid=True):
        rpc=AsyncMock(side_effect=[self.event,self.intent,self.terms,{"recorded":True,"entitlementGranted":False}])
        with patch.object(b,"_billing_rpc",rpc),patch.object(b,"_asaas_verified_object",AsyncMock(side_effect=[self.payment,self.sub])):
            if valid:
                self.assertFalse((await b._reconcile_verified_asaas_payment("evt_1"))["entitlementGranted"])
            else:
                with self.assertRaises(HTTPException):
                    await b._reconcile_verified_asaas_payment("evt_1")
                self.assertLessEqual(rpc.await_count,3)
        return rpc
    async def test_repriced_record(self):
        rpc=await self.run_case()
        name,args=rpc.call_args.args
        self.assertEqual(name,"orb_reprice_record_event")
        self.assertEqual(args["p_amount_cents"],2897)
        self.assertEqual(args["p_terms_id"],"test_terms")
    async def test_original_renewal(self):
        self.payment["value"]=self.sub["value"]=11.97
        self.terms={"source":"original","planId":"duo","amountCents":1197,"executionEnabled":False}
        rpc=await self.run_case()
        self.assertEqual(rpc.call_args.args[0],"orb_premium_v2_reconcile_event")
    async def test_pending_terms_rejected(self):
        self.terms={"source":"review","executionEnabled":False}
        await self.run_case(False)
    async def test_unexpected_amount_rejected(self):
        self.payment["value"]=11.97
        await self.run_case(False)
    async def test_provider_price_mismatch_rejected(self):
        self.sub["value"]=11.97
        await self.run_case(False)
