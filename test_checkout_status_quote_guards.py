import unittest,uuid
from datetime import datetime,timezone,timedelta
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
                self.assertEqual(r.json(),{"userId":self.actor,"pendingCheckout":intent is not None,"existingPremium":False,"createsCheckout":False,"paymentVerified":False,"recoveryState":"none" if intent is None else "review_required"})
                rpc.assert_awaited_once_with("orb_premium_v2_checkout_preflight",{"p_actor":self.actor})
                create.assert_not_awaited()
    def test_reuse_window_boundaries(self):
        now=datetime(2026,12,2,12,tzinfo=timezone.utc)
        base={"state":"created","checkoutId":"chk_1"}
        for age,expected in ((-1,False),(0,True),(54.99,True),(55,False),(60,False)):
            with self.subTest(age=age):
                self.assertEqual(b._checkout_within_reuse_window({**base,"createdAt":(now-timedelta(minutes=age)).isoformat()},now),expected)
        for data in (None,{}, {**base,"createdAt":"bad"}, {**base,"createdAt":"2026-12-02T12:00:00"},
                     {**base,"state":"reserved","createdAt":now.isoformat()},
                     {**base,"checkoutId":"bad/path","createdAt":now.isoformat()}):
            self.assertFalse(b._checkout_within_reuse_window(data,now))
    def test_old_or_ambiguous_checkout_requires_review_not_new_payment(self):
        for age,state,expected in ((2,"created","within_window"),(60,"created","review_required"),(2,"reserved","review_required")):
            intent={"state":state,"checkoutId":"chk_1","createdAt":(datetime.now(timezone.utc)-timedelta(minutes=age)).isoformat()}
            rpc=AsyncMock(return_value={"hasMembership":False,"hasCourtesy":False,"openIntent":intent})
            with patch.object(b,"_verified_identity",AsyncMock(return_value=self.identity)),patch.object(b,"_billing_rpc",rpc),patch.object(b,"_create_production_checkout",AsyncMock()) as create:
                r=self.client.get("/api/billing/premium/asaas/checkout-status")
                self.assertEqual(r.status_code,200)
                self.assertTrue(r.json()["pendingCheckout"])
                self.assertFalse(r.json()["paymentVerified"])
                self.assertEqual(r.json()["recoveryState"],expected)
                self.assertNotIn("checkoutId",r.json())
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
