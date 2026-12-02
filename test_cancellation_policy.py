import unittest,uuid
from datetime import datetime,timezone,timedelta
from unittest.mock import AsyncMock,patch
from fastapi import FastAPI
from fastapi.testclient import TestClient
import billing_api as b

class CancellationPolicyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.actor=str(uuid.uuid4())
        self.gid=str(uuid.uuid4())
        self.identity={"id":self.actor,"developer":False}
        self.expiry=(datetime.now(timezone.utc)+timedelta(days=12)).isoformat()
        self.raw={"userId":self.actor,"provider":"asaas","subscriptionId":self.gid,
            "tier":"family","seats":7,"role":"owner","status":"cancel_at_end",
            "amountCents":2897,"validUntil":self.expiry}
    async def test_paid_period_and_expiry(self):
        with patch.object(b,"_billing_rpc",AsyncMock(return_value=self.raw)):
            state=await b._verified_shared_entitlement(self.identity)
        self.assertTrue(state["premium"])
        self.assertTrue(state["cancelAtPeriodEnd"])
        self.assertFalse(state["billingActive"])
        self.assertIsNone(state["nextRenewalAt"])
        self.assertEqual(state["premiumExpiresAt"],self.expiry)
        self.assertEqual(state["planSeats"],7)
        self.raw["validUntil"]=(datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat()
        with patch.object(b,"_billing_rpc",AsyncMock(return_value=self.raw)):
            self.assertIsNone(await b._verified_shared_entitlement(self.identity))
    async def test_cancel_no_refund(self):
        ctx={"groupId":self.gid,"role":"owner","providerId":"sub_test","status":"active"}
        rpc=AsyncMock(side_effect=[ctx,{"cancelled":True,"groupId":self.gid},self.raw])
        with patch.object(b,"_billing_rpc",rpc),patch.object(b,"_asaas_remove_recurrence",AsyncMock()) as remove:
            state=await b._cancel_asaas_for_identity(self.identity)
        self.assertTrue(state["premium"])
        self.assertEqual(state["premiumExpiresAt"],self.expiry)
        self.assertTrue(state["cancelAtPeriodEnd"])
        self.assertFalse(state["automaticRefund"])
        self.assertEqual(state["cancellationMode"],"stop_renewal_keep_paid_period")
        remove.assert_awaited_once_with("sub_test")
        self.assertEqual([c.args[0] for c in rpc.await_args_list],
            ["orb_premium_v2_cancel_context","orb_premium_v2_confirm_cancel","orb_premium_v2_paid_entitlement"])
    async def test_active_not_cancelled(self):
        with patch.object(b,"_billing_rpc",AsyncMock(return_value={**self.raw,"status":"active"})):
            state=await b._verified_shared_entitlement(self.identity)
        self.assertFalse(state["cancelAtPeriodEnd"])
        self.assertTrue(state["billingActive"])
    def test_public_policy_preserves_legal_rights(self):
        app=FastAPI();app.include_router(b.router)
        result=TestClient(app).get("/api/billing/premium/payment-options")
        self.assertEqual(result.status_code,200)
        policy=result.json()["cancellation"]
        self.assertFalse(policy["ordinaryCancellationAutomaticRefund"])
        self.assertEqual(policy["legalWithdrawalDays"],7)
        self.assertTrue(policy["otherStatutoryRefundsPreserved"])
        self.assertFalse(policy["legacyPaidPeriodPreservationVerified"])
        self.assertFalse(result.json()["cutoverActive"])
