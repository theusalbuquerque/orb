import unittest,uuid
from unittest.mock import AsyncMock,patch
from fastapi import FastAPI,HTTPException
from fastapi.testclient import TestClient
import billing_api as b

class PlanChangeQuoteApi(unittest.TestCase):
    def setUp(self):
        self.actor=str(uuid.uuid4())
        self.member=str(uuid.uuid4())
        self.identity={"id":self.actor,"developer":False}
        app=FastAPI();app.include_router(b.router)
        self.client=TestClient(app)
        self.route="/api/billing/premium/plan-change/quote"
        self.quote={"fromTier":"individual","toTier":"family","currency":"BRL","chargeNowCents":1100,
            "nextRenewalCents":2897,"executionEnabled":False,"requiresVerifiedAuthorization":True,"quoteId":None}
    def test_preview_owner_scope(self):
        with patch.object(b,"_verified_identity",AsyncMock(return_value=self.identity)),patch.object(b,"_billing_rpc",AsyncMock(return_value=self.quote)) as rpc:
            r=self.client.post(self.route,json={"targetPlan":"family"})
        self.assertEqual(r.status_code,200,r.text)
        self.assertTrue(r.json()["draftOnly"])
        self.assertFalse(r.json()["executionEnabled"])
        rpc.assert_awaited_once_with("orb_premium_v2_quote_change",{"p_actor":self.actor,"p_target":"family","p_keep":None,"p_prepare":False})
    def test_prepare_no_provider_mutation(self):
        q={**self.quote,"quoteId":str(uuid.uuid4())}
        with patch.object(b,"_verified_identity",AsyncMock(return_value=self.identity)),patch.object(b,"_billing_rpc",AsyncMock(return_value=q)) as rpc,patch.object(b.httpx,"AsyncClient") as provider:
            r=self.client.post(self.route,json={"targetPlan":"family","prepare":True})
        self.assertEqual(r.status_code,200,r.text)
        self.assertTrue(r.json()["draftOnly"])
        provider.assert_not_called()
        self.assertTrue(rpc.call_args.args[1]["p_prepare"])
    def test_downgrade_selection(self):
        q={**self.quote,"fromTier":"family","toTier":"duo","chargeNowCents":0,"nextRenewalCents":1197,"quoteId":str(uuid.uuid4())}
        with patch.object(b,"_verified_identity",AsyncMock(return_value=self.identity)),patch.object(b,"_billing_rpc",AsyncMock(return_value=q)) as rpc:
            r=self.client.post(self.route,json={"targetPlan":"duo","prepare":True,"retainedMemberIds":[self.member]})
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(rpc.call_args.args[1]["p_keep"],[self.member])
    def test_retained_members_capacity_and_owner_checked_before_rpc(self):
        other=str(uuid.uuid4())
        for target,keep in (("individual",[self.member]),("duo",[self.member,other]),
            ("duo",[self.actor]),("family",[self.member,self.member])):
            with self.subTest(target=target,keep=keep),patch.object(b,"_verified_identity",AsyncMock(return_value=self.identity)),patch.object(b,"_billing_rpc",AsyncMock()) as rpc:
                r=self.client.post(self.route,json={"targetPlan":target,"retainedMemberIds":keep})
                self.assertEqual(r.status_code,422,r.text)
                self.assertEqual(r.json()["detail"]["code"],"INVALID_RETAINED_MEMBERS")
                rpc.assert_not_awaited()
    def test_individual_explicit_empty_selection(self):
        q={**self.quote,"fromTier":"family","toTier":"individual","chargeNowCents":0,"nextRenewalCents":697}
        with patch.object(b,"_verified_identity",AsyncMock(return_value=self.identity)),patch.object(b,"_billing_rpc",AsyncMock(return_value=q)) as rpc:
            r=self.client.post(self.route,json={"targetPlan":"individual","retainedMemberIds":[]})
            self.assertEqual(r.status_code,200,r.text)
            rpc.assert_awaited_once_with("orb_premium_v2_quote_change",{"p_actor":self.actor,"p_target":"individual","p_keep":[],"p_prepare":False})
    def test_no_client_price_or_owner(self):
        for payload in ({"targetPlan":"family","chargeNowCents":0},{"targetPlan":"family","actor":self.actor},{"targetPlan":"annual"}):
            self.assertEqual(self.client.post(self.route,json=payload).status_code,422)
    def test_invalid_or_live_backend_response(self):
        for change in ({"executionEnabled":True},{"nextRenewalCents":1},{"chargeNowCents":-1}):
            with patch.object(b,"_verified_identity",AsyncMock(return_value=self.identity)),patch.object(b,"_billing_rpc",AsyncMock(return_value={**self.quote,**change})):
                self.assertEqual(self.client.post(self.route,json={"targetPlan":"family"}).status_code,503)
    def test_developer_no_real_draft(self):
        with patch.object(b,"_verified_identity",AsyncMock(return_value={**self.identity,"developer":True})),patch.object(b,"_billing_rpc",AsyncMock()) as rpc:
            self.assertEqual(self.client.post(self.route,json={"targetPlan":"family","prepare":True}).status_code,409)
            rpc.assert_not_awaited()
