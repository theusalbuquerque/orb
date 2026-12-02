import asyncio,unittest,uuid
from unittest.mock import AsyncMock,patch
from fastapi import HTTPException
import billing_api as b

class ActivationTests(unittest.TestCase):
    def setUp(self):
        self.owner=str(uuid.uuid4())
        self.intent=str(uuid.uuid4())
        self.receipt={"ownerId":self.owner,"intentId":self.intent,"paymentId":"pay_1",
            "subscriptionId":"sub_1","checkoutId":"chk_1","planId":"family","amountCents":2897,
            "periodStart":"2026-12-01T03:00:00+00:00","periodEnd":"2027-01-01T03:00:00+00:00","paidAt":"2026-12-01T03:00:00+00:00"}
        self.payment={"id":"pay_1","subscription":"sub_1","checkoutSession":"chk_1","status":"CONFIRMED",
            "billingType":"CREDIT_CARD","customer":"cus_1","value":28.97,"dueDate":"2026-12-01","paymentDate":"2026-12-01"}
        self.sub={"id":"sub_1","status":"ACTIVE","cycle":"MONTHLY","billingType":"CREDIT_CARD","customer":"cus_1","value":28.97}
        self.snapshot={"hasCourtesy":False,"legacyLinks":[]}
        self.identity={"id":self.owner,"email":"test@example.invalid","developer":False}
    def test_disabled_no_claim(self):
        with patch.object(b,"_billing_rpc",AsyncMock()) as rpc:
            r=asyncio.run(b._asaas_activation_batch())
            self.assertFalse(r["enabled"])
            rpc.assert_not_awaited()
    def activate(self,payment=None,subscription=None,legacy_error=None):
        rpc=AsyncMock(side_effect=[self.snapshot,{"applied":True,"duplicate":False}])
        provider=AsyncMock(side_effect=[payment or self.payment,subscription or self.sub])
        with patch.object(b,"_asaas_activation_enabled",return_value=True),patch.object(b,"_asaas_activation_identity",AsyncMock(return_value=self.identity)),patch.object(b,"_asaas_assert_no_legacy_contract",AsyncMock(side_effect=legacy_error)),patch.object(b,"_billing_rpc",rpc),patch.object(b,"_asaas_verified_object",provider):
            try:
                result=asyncio.run(b._asaas_activate_claim(self.receipt))
            except HTTPException as exc:
                result=exc
        return result,rpc,provider
    def test_verified_activation(self):
        r,rpc,provider=self.activate()
        self.assertTrue(r["applied"])
        self.assertEqual(provider.await_count,2)
        self.assertEqual(rpc.call_args.args,("orb_premium_v2_activate_receipt",{"p_payment_id":"pay_1","p_actor":self.owner}))
    def test_refund_and_amount_and_date_changed(self):
        for changes in ({"status":"REFUNDED"},{"value":6.97},{"dueDate":"2026-12-02"}):
            with self.subTest(changes=changes):
                r,rpc,_=self.activate(payment={**self.payment,**changes})
                self.assertIsInstance(r,HTTPException)
                self.assertEqual(rpc.await_count,1)
    def test_cancelled_provider(self):
        r,rpc,_=self.activate(subscription={**self.sub,"status":"INACTIVE"})
        self.assertIsInstance(r,HTTPException)
        self.assertEqual(rpc.await_count,1)
    def test_legacy_conflict(self):
        r,rpc,provider=self.activate(legacy_error=HTTPException(409))
        self.assertIsInstance(r,HTTPException)
        self.assertEqual(rpc.await_count,1)
        provider.assert_not_awaited()
    def test_batch_retry(self):
        with patch.object(b,"_asaas_activation_enabled",return_value=True),patch.object(b,"_billing_rpc",AsyncMock(return_value=[self.receipt])) as rpc,patch.object(b,"_asaas_activate_claim",AsyncMock(side_effect=HTTPException(503))):
            r=asyncio.run(b._asaas_activation_batch())
        self.assertEqual(r,{"claimed":1,"applied":0,"enabled":True})
        self.assertEqual(rpc.await_count,1)
