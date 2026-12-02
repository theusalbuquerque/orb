import os,unittest
from unittest.mock import AsyncMock,patch
import httpx
import billing_api as b

class WebhookMaintenance(unittest.IsolatedAsyncioTestCase):
    async def test_repair_and_preserve_events(self):
        client=AsyncMock();client.__aenter__.return_value=client
        req=httpx.Request("GET","https://api.asaas.com/v3/webhooks")
        hook={"id":"hook_1","url":"https://orb-4mrh.onrender.com/api/billing/webhooks/asaas-production","enabled":True,"interrupted":False,"events":["PAYMENT_CONFIRMED","CHECKOUT_CREATED"]}
        client.get.return_value=httpx.Response(200,json={"data":[hook],"hasMore":False},request=req)
        client.put.return_value=httpx.Response(200,json={"id":"hook_1"},request=req)
        result={"status":"found","matches":1,"enabled":True,"interrupted":False,"missingEvents":[],"tokenMatches":None}
        with patch.dict(os.environ,{"ORB_ASAAS_WEBHOOK_MAINTENANCE":"REPAIR_EXISTING_ORB_HOOK","ORB_ASAAS_PILOT_OWNER":""}),patch.object(b,"PUBLIC_BASE_URL","https://orb-4mrh.onrender.com"),patch.object(b,"_asaas_production_credentials",return_value=("api","secret")),patch.object(b,"_asaas_production_probe",AsyncMock(return_value="APPROVED")),patch.object(b.httpx,"AsyncClient",return_value=client),patch.object(b,"_asaas_production_webhook_configuration",AsyncMock(return_value=result)):
            self.assertEqual(await b._repair_production_webhook(),"events_verified_token_configured_delivery_pending")
        self.assertEqual(client.put.await_count,1)
        self.assertIn("CHECKOUT_CREATED",client.put.call_args.kwargs["json"]["events"])
        self.assertIn("PAYMENT_CHARGEBACK_REQUESTED",client.put.call_args.kwargs["json"]["events"])
        self.assertEqual(client.put.call_args.kwargs["json"]["authToken"],"secret")
        client.post.assert_not_awaited()
    async def test_default_disabled(self):
        with patch.dict(os.environ,{"ORB_ASAAS_WEBHOOK_MAINTENANCE":""}),patch.object(b.httpx,"AsyncClient") as client:
            self.assertEqual(await b._repair_production_webhook(),"disabled")
            client.assert_not_called()
    async def test_active_pilot_blocks_repair(self):
        with patch.dict(os.environ,{"ORB_ASAAS_WEBHOOK_MAINTENANCE":"REPAIR_EXISTING_ORB_HOOK"}),patch.object(b,"_asaas_pilot_owner",return_value="owner"),patch.object(b.httpx,"AsyncClient") as client:
            self.assertEqual(await b._repair_production_webhook(),"disabled")
            client.assert_not_called()
