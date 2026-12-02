import asyncio,unittest,uuid
from datetime import datetime,timezone,timedelta
from unittest.mock import patch,AsyncMock
from fastapi import HTTPException
import billing_api as b
import server_control as c

class PaidProjection(unittest.TestCase):
    def setUp(self):
        self.actor=str(uuid.uuid4())
        self.identity={"id":self.actor,"developer":False}
        self.raw={"userId":self.actor,"provider":"asaas","subscriptionId":str(uuid.uuid4()),"tier":"duo","seats":2,"role":"owner","status":"active","amountCents":1197,"validUntil":(datetime.now(timezone.utc)+timedelta(days=30)).isoformat()}
    def resolve(self,raw):
        with patch.object(b,"_billing_rpc",AsyncMock(return_value=raw)):
            return asyncio.run(b._verified_shared_entitlement(self.identity))
    def test_owner(self):
        s=self.resolve(self.raw)
        self.assertEqual(s["premiumPlan"],"monthly")
        self.assertEqual(s["planTier"],"duo")
        self.assertEqual(s["contractedAmount"],11.97)
        self.assertTrue(s["billingActive"])
    def test_member_and_cancellation(self):
        s=self.resolve({**self.raw,"role":"member"})
        self.assertTrue(s["premium"])
        self.assertFalse(s["billingActive"])
        self.assertEqual(s["contractedAmount"],0)
        self.assertIsNone(s["nextRenewalAt"])
        s=self.resolve({**self.raw,"status":"cancel_at_end"})
        self.assertFalse(s["billingActive"])
        self.assertTrue(s["premium"])
    def test_expired_and_missing(self):
        self.assertIsNone(self.resolve(None))
        self.assertIsNone(self.resolve({**self.raw,"validUntil":"2020-01-01T00:00:00Z"}))
    def test_mismatch(self):
        for bad in ({"userId":str(uuid.uuid4())},{"seats":7},{"provider":"mercadopago"},{"status":"past_due"},{"validUntil":"2026-12-01"},{"amountCents":0}):
            with self.subTest(bad=bad),self.assertRaises(HTTPException):
                self.resolve({**self.raw,**bad})
    def test_legacy_compatibility_and_gate(self):
        self.assertFalse(b._shared_entitlements_enabled())
        base=c._resolve_entitlement({"premium":True,"plan":"monthly","expiresAt":self.raw["validUntil"]},None)
        self.assertTrue(base["premium"])
        self.assertEqual(base["expiresAt"],self.raw["validUntil"])
        self.assertFalse(c._resolve_entitlement(base,{"premium_override":False})["premium"])
