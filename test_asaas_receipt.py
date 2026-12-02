import asyncio,unittest
from unittest.mock import AsyncMock,patch
from fastapi import HTTPException,FastAPI
from fastapi.testclient import TestClient
import billing_api as b

class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.payment={"id":"pay_1","subscription":"sub_1","checkoutSession":"chk_1","status":"CONFIRMED","billingType":"CREDIT_CARD","customer":"cus_1","value":11.97,"dueDate":"2026-12-31","paymentDate":"2026-12-31"}
        self.sub={"id":"sub_1","cycle":"MONTHLY","billingType":"CREDIT_CARD","customer":"cus_1","value":11.97}
        self.intent={"id":"intent","amountCents":1197,"checkoutId":"chk_1","subscriptionId":None}
    def test_valid(self):
        r=b._verified_receipt_fields(self.payment,self.sub,self.intent)
        self.assertEqual(r["p_amount_cents"],1197)
        self.assertTrue(r["p_period_end"].startswith("2027-01-31"))
    def test_reject_unpaid_refund_wrong_amount_and_customer(self):
        for changes in ({"status":"PENDING"},{"status":"REFUNDED"},{"value":6.97},{"customer":"other"},{"checkoutSession":"other"},{"checkoutSession":None},{"billingType":"PIX"}):
            with self.subTest(changes=changes),self.assertRaises(HTTPException):
                b._verified_receipt_fields({**self.payment,**changes},self.sub,self.intent)
    def test_renewal_without_checkout(self):
        r=b._verified_receipt_fields({**self.payment,"checkoutSession":None},self.sub,{**self.intent,"subscriptionId":"sub_1"})
        self.assertIsNone(r["p_checkout_id"])
    def test_verified_reconciliation(self):
        rpc=AsyncMock(side_effect=[{"eventType":"PAYMENT_CONFIRMED","paymentId":"pay_1"},self.intent,{"recorded":True,"entitlementGranted":False}])
        upstream=AsyncMock(side_effect=[self.payment,self.sub])
        with patch.object(b,"_billing_rpc",rpc),patch.object(b,"_asaas_verified_object",upstream):
            r=asyncio.run(b._reconcile_verified_asaas_payment("evt_1"))
            self.assertFalse(r["entitlementGranted"])
            self.assertEqual(rpc.call_args.args[0],"orb_premium_v2_reconcile_event")
            self.assertEqual(rpc.call_args.args[1]["p_amount_cents"],1197)
    def test_unknown_checkout_no_write(self):
        rpc=AsyncMock(side_effect=[{"eventType":"PAYMENT_CONFIRMED","paymentId":"pay_1"},None])
        with patch.object(b,"_billing_rpc",rpc),patch.object(b,"_asaas_verified_object",AsyncMock(return_value=self.payment)):
            with self.assertRaises(HTTPException): asyncio.run(b._reconcile_verified_asaas_payment("evt_1"))
            self.assertEqual(rpc.await_count,2)
    def test_owner_only(self):
        app=FastAPI();app.include_router(b.router)
        with patch.object(b,"_verified_identity",AsyncMock(return_value={"developer":False})):
            self.assertEqual(TestClient(app).post("/api/billing/premium/asaas/reconcile-payment",json={"eventId":"evt_1"}).status_code,403)
