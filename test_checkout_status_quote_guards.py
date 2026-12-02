import unittest,uuid
from unittest.mock import AsyncMock,patch
from fastapi import FastAPI
from fastapi.testclient import TestClient
import billing_api as b
class StatusAndQuote(unittest.TestCase):
    def setUp(self):
        app=FastAPI();app.include_router(b.router);self.client=TestClient(app)
        self.actor=str(uuid.uuid4())
        self.identity={"id":self.actor,"developer":False}
    def test_read_only_scoped_status(self):
        for intent in (None,{"id":"private","checkoutUrl":"secret"}):
            rpc=AsyncMock(return_value={"hasMembership":False,"hasCourtesy":False,"openIntent":intent})
            with patch.object(b,"_verified_identity",AsyncMock(return_value=self.identity)),patch.object(b,"_billing_rpc",rpc),patch.object(b,"_create_production_checkout",AsyncMock()) as create:
                r=self.client.get("/api/billing/premium/asaas/checkout-status")
                self.assertEqual(r.status_code,200)
                self.assertEqual(r.json(),{"userId":self.actor,"pendingCheckout":intent is not None,"existingPremium":False,"createsCheckout":False,"paymentVerified":False})
                rpc.assert_awaited_once_with("orb_premium_v2_checkout_preflight",{"p_actor":self.actor})
                create.assert_not_awaited()
    def test_status_requires_authentication(self):
        self.assertEqual(self.client.get("/api/billing/premium/asaas/checkout-status").status_code,401)
    def test_incomplete_status_never_reports_no_checkout(self):
        for value in ({},{"hasMembership":False,"hasCourtesy":False,"openIntent":False}):
            with patch.object(b,"_verified_identity",AsyncMock(return_value=self.identity)),patch.object(b,"_billing_rpc",AsyncMock(return_value=value)):
                self.assertEqual(self.client.get("/api/billing/premium/asaas/checkout-status").status_code,503)
    def test_invalid_charges_not_exposed(self):
        for current,target,charge,renew in (("individual","duo",1,1197),("family","individual",1,697),("individual","family",2898,2897)):
            q={"fromTier":current,"toTier":target,"currency":"BRL","chargeNowCents":charge,"nextRenewalCents":renew,"executionEnabled":False,"requiresVerifiedAuthorization":True}
            with patch.object(b,"_verified_identity",AsyncMock(return_value=self.identity)),patch.object(b,"_billing_rpc",AsyncMock(return_value=q)):
                self.assertEqual(self.client.post("/api/billing/premium/plan-change/quote",json={"targetPlan":target}).status_code,503)
    def test_actor_cannot_be_overwritten_by_projection(self):
        q={"userId":"other","fromTier":"individual","toTier":"duo","currency":"BRL","chargeNowCents":0,"nextRenewalCents":1197,"executionEnabled":False,"requiresVerifiedAuthorization":True}
        with patch.object(b,"_verified_identity",AsyncMock(return_value=self.identity)),patch.object(b,"_billing_rpc",AsyncMock(return_value=q)):
            r=self.client.post("/api/billing/premium/plan-change/quote",json={"targetPlan":"duo"})
            self.assertEqual(r.json()["userId"],self.actor)
