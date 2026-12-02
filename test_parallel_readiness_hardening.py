import unittest,uuid,os
from unittest.mock import AsyncMock,patch
import httpx
from fastapi import HTTPException,FastAPI
from fastapi.testclient import TestClient
import billing_api as b

class ParallelReadiness(unittest.IsolatedAsyncioTestCase):
    async def test_listing_must_be_complete(self):
        hook={"url":b.PUBLIC_BASE_URL.rstrip("/")+"/api/billing/webhooks/asaas-production","enabled":True,"interrupted":False,"events":[]}
        for raw,status in (({"data":[hook],"hasMore":True},"incomplete_listing"),({"data":[hook]},"incomplete_listing"),({"data":None,"hasMore":False},"invalid_listing"),({"data":[hook,None],"hasMore":False},"invalid_listing")):
            with self.subTest(raw=raw):
                client=AsyncMock();client.__aenter__.return_value=client
                client.get.return_value=httpx.Response(200,json=raw)
                with patch.object(b,"_asaas_production_credentials",return_value=("key","token")),patch.object(b.httpx,"AsyncClient",return_value=client):
                    result=await b._asaas_production_webhook_configuration()
                    self.assertEqual(result["status"],status)
                    self.assertFalse(b._pilot_webhook_ready(result))
                    client.post.assert_not_awaited()
                    client.put.assert_not_awaited()
    async def test_diagnostic_is_read_only_and_owner_scoped(self):
        hook={"status":"found","matches":1,"enabled":True,"interrupted":False,"tokenMatches":None,"missingEvents":[]}
        with patch.object(b,"_verified_identity",AsyncMock(return_value={"id":"owner","developer":True})),patch.object(b,"_asaas_production_probe",AsyncMock(return_value="APPROVED")),patch.object(b,"_asaas_production_webhook_configuration",AsyncMock(return_value=hook)),patch.object(b,"_billing_rpc",AsyncMock()) as rpc:
            result=await b.asaas_production_diagnostic(None)
            self.assertTrue(result["pilotPreflightReady"])
            self.assertTrue(result["checkoutDeliveryRequired"])
            self.assertFalse(result["salesEnabled"])
            rpc.assert_not_awaited()
    async def test_receipt_event_mismatch_never_matches_intent(self):
        for evidence in ({"subscriptionId":"sub_wrong"},{"checkoutId":"chk_wrong"}):
            rpc=AsyncMock(return_value={"eventType":"PAYMENT_CONFIRMED","paymentId":"pay_1",**evidence})
            with patch.object(b,"_billing_rpc",rpc),patch.object(b,"_asaas_verified_object",AsyncMock(return_value={"id":"pay_1","subscription":"sub_1","checkoutSession":"chk_1"})):
                with self.assertRaises(HTTPException) as exc:
                    await b._reconcile_verified_asaas_payment("evt_1")
                self.assertEqual(exc.exception.detail["code"],"ASAAS_PAYMENT_LINK_REVIEW")
                rpc.assert_awaited_once()
    async def test_invite_incomplete_checkout_state_fails_closed(self):
        with patch.object(b,"_billing_rpc",AsyncMock(return_value={"hasMembership":False,"hasCourtesy":False,"legacyLinks":[]})),patch.object(b,"_asaas_assert_no_legacy_contract",AsyncMock()) as legacy:
            with self.assertRaises(HTTPException) as exc:
                await b._group_candidate_eligible({"id":str(uuid.uuid4()),"developer":False})
            self.assertEqual(exc.exception.status_code,503)
            legacy.assert_not_awaited()
    def test_readiness_does_not_accept_boolean_match_count(self):
        hook={"status":"found","matches":True,"enabled":True,"interrupted":False,"tokenMatches":None,"missingEvents":[]}
        self.assertFalse(b._pilot_webhook_ready(hook))
    def test_non_ascii_invalid_token_is_not_500(self):
        app=FastAPI();app.include_router(b.router)
        with patch.object(b,"_asaas_production_credentials",return_value=("key","token")),patch.object(b.httpx,"AsyncClient") as client:
            response=TestClient(app).post("/api/billing/webhooks/asaas-production",json={},headers=[(b"asaas-access-token",b"\xff")])
            self.assertEqual(response.status_code,401)
            client.assert_not_called()
