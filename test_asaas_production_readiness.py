import unittest, os
from unittest.mock import patch, AsyncMock
import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
import billing_api as b

class ProductionReadiness(unittest.TestCase):
    def setUp(self):
        app=FastAPI();app.include_router(b.router);self.client=TestClient(app)
        self.env={"ASAAS_PRODUCTION_API_KEY":"test-production-key","ASAAS_PRODUCTION_WEBHOOK_TOKEN":"p"*40}
    def test_not_configured(self):
        with patch.dict(os.environ,{"ASAAS_PRODUCTION_API_KEY":"","ASAAS_PRODUCTION_WEBHOOK_TOKEN":""}):
            self.assertFalse(self.client.get("/api/billing/premium/payment-options").json()["asaasProductionCredentialsConfigured"])
            self.assertEqual(self.client.post("/api/billing/webhooks/asaas-production",json={}).status_code,503)
    def test_isolation(self):
        with patch.dict(os.environ,self.env),patch.object(b,"ASAAS_API_KEY",self.env["ASAAS_PRODUCTION_API_KEY"]):
            self.assertIsNone(b._asaas_production_credentials())
    def test_probe_owner_only(self):
        with patch.dict(os.environ,self.env),patch.object(b,"_verified_identity",AsyncMock(return_value={"id":"test","developer":False})):
            self.assertEqual(self.client.get("/api/billing/premium/asaas/production-diagnostic").status_code,403)
    def test_probe_no_payment(self):
        mock=AsyncMock();mock.__aenter__.return_value=mock
        mock.get.return_value=httpx.Response(200,json={"general":"APPROVED"})
        with patch.dict(os.environ,self.env),patch.object(b,"_verified_identity",AsyncMock(return_value={"id":"test","developer":True})),patch.object(b.httpx,"AsyncClient",return_value=mock):
            r=self.client.get("/api/billing/premium/asaas/production-diagnostic")
            self.assertEqual(r.status_code,200,r.text)
            self.assertEqual(r.json()["accountStatus"],"APPROVED")
            self.assertFalse(r.json()["salesEnabled"])
            self.assertTrue(mock.get.call_args.args[0].startswith("https://api.asaas.com/v3/"))
            mock.post.assert_not_called()
    def test_inbox_only_and_duplicate(self):
        mock=AsyncMock();mock.__aenter__.return_value=mock
        req=httpx.Request("POST","https://example.test")
        mock.post.side_effect=[httpx.Response(200,json=True,request=req),httpx.Response(200,json=False,request=req),httpx.Response(503,json={},request=req)]
        data={"id":"evt_1","event":"PAYMENT_CONFIRMED","payment":{"id":"pay_1","subscription":"sub_1","creditCard":{"number":"secret"}}}
        with patch.dict(os.environ,self.env),patch.object(b,"_group_service_headers",return_value={"apikey":"test"}),patch.object(b.httpx,"AsyncClient",return_value=mock):
            path="/api/billing/webhooks/asaas-production"
            self.assertEqual(self.client.post(path,json=data).status_code,401)
            headers={"asaas-access-token":self.env["ASAAS_PRODUCTION_WEBHOOK_TOKEN"]}
            self.assertFalse(self.client.post(path,json=data,headers=headers).json()["duplicate"])
            self.assertTrue(self.client.post(path,json=data,headers=headers).json()["duplicate"])
            self.assertEqual(self.client.post(path,json=data,headers=headers).status_code,503)
            payload=mock.post.call_args.kwargs["json"]
            self.assertEqual(payload["p_payment_id"],"pay_1")
            self.assertNotIn("secret",str(payload))
            self.assertEqual(mock.post.await_count,3)

    def test_webhook_read_only_configuration(self):
        import asyncio
        mock=AsyncMock();mock.__aenter__.return_value=mock
        mock.get.return_value=httpx.Response(200,json={"data":[{"url":b.PUBLIC_BASE_URL.rstrip("/")+"/api/billing/webhooks/asaas-production","enabled":True,"interrupted":False,"authToken":self.env["ASAAS_PRODUCTION_WEBHOOK_TOKEN"],"events":["PAYMENT_CONFIRMED"]}],"hasMore":False})
        with patch.dict(os.environ,self.env),patch.object(b.httpx,"AsyncClient",return_value=mock):
            result=asyncio.run(b._asaas_production_webhook_configuration())
            self.assertTrue(result["enabled"])
            self.assertTrue(result["tokenMatches"])
            self.assertIn("PAYMENT_RECEIVED",result["missingEvents"])
            self.assertNotIn(self.env["ASAAS_PRODUCTION_WEBHOOK_TOKEN"],str(result))
            mock.post.assert_not_called()
