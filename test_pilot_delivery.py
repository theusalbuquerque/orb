import os,unittest,uuid
from datetime import datetime,timezone
from unittest.mock import AsyncMock,patch
import httpx
from fastapi import HTTPException
import billing_api as b

class PilotDelivery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.actor=str(uuid.uuid4())
        self.intent=str(uuid.uuid4())
        self.identity={"id":self.actor,"developer":False}
        self.env={"ORB_ASAAS_PILOT_OWNER":self.actor,"ORB_ASAAS_PILOT_CHECKOUT":"APPROVED_INDIVIDUAL_PILOT"}
        self.hook={"status":"found","matches":1,"enabled":True,"interrupted":False,"tokenMatches":None,"missingEvents":[]}
    async def test_masked_token_requires_actual_delivery(self):
        with patch.object(b,"_asaas_production_probe",AsyncMock(return_value="APPROVED")),patch.object(b,"_asaas_production_webhook_configuration",AsyncMock(return_value=self.hook)),patch.object(b,"_billing_rpc",AsyncMock(return_value=False)):
            await b._require_pilot_readiness()
            with self.assertRaises(HTTPException) as e:
                await b._checkout_response_after_delivery(self.actor,self.intent,"chk_1","individual")
            self.assertEqual(e.exception.detail["code"],"ASAAS_PILOT_WEBHOOK_PENDING")
    async def test_exact_delivery_releases_link(self):
        with patch.object(b,"_billing_rpc",AsyncMock(return_value=True)) as rpc:
            result=await b._checkout_response_after_delivery(self.actor,self.intent,"chk_1","individual")
            self.assertEqual(result["checkoutUrl"],"https://asaas.com/checkoutSession/show?id=chk_1")
            rpc.assert_awaited_once_with("orb_premium_v2_pilot_checkout_delivery",{"p_actor":self.actor,"p_intent":self.intent,"p_checkout_id":"chk_1"})
    async def test_retry_does_not_create_second_checkout(self):
        bound={"id":self.intent,"checkoutId":"chk_1","state":"created"}
        existing={**bound,"created":False,"amountCents":697,"createdAt":datetime.now(timezone.utc).isoformat()}
        rpc=AsyncMock(side_effect=[{"id":self.intent,"created":True,"amountCents":697},bound,False,existing,True])
        client=AsyncMock();client.__aenter__.return_value=client
        client.post.return_value=httpx.Response(200,json={"id":"chk_1"},request=httpx.Request("POST","https://api.asaas.com/v3/checkouts"))
        with patch.dict(os.environ,self.env),patch.object(b,"_asaas_production_credentials",return_value=("key","token")),patch.object(b,"_require_pilot_readiness",AsyncMock()),patch.object(b,"_asaas_checkout_preflight",AsyncMock()),patch.object(b,"_billing_rpc",rpc),patch.object(b.httpx,"AsyncClient",return_value=client):
            with self.assertRaises(HTTPException) as e:
                await b._create_production_checkout(self.identity,None,"individual")
            self.assertEqual(e.exception.detail["code"],"ASAAS_PILOT_WEBHOOK_PENDING")
            r=await b._create_production_checkout(self.identity,None,"individual")
            self.assertEqual(r["checkoutRef"],self.intent)
            client.post.assert_awaited_once()
