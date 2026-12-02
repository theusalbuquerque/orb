from pathlib import Path
import tempfile, time, unittest, asyncio
from unittest.mock import patch, AsyncMock
import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
import billing_api as b
class SandboxIsolation(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db=Path(self.tmp.name)/'production.sqlite'
        settings=patch.multiple(b, DB_PATH=str(self.db), ASAAS_API=b.ASAAS_SANDBOX_URL, ASAAS_API_KEY='fake-test-key', ASAAS_WEBHOOK_TOKEN='fake-test-token')
        settings.start(); self.addCleanup(settings.stop)
        self.owner={'id':'owner-test','email':'owner@example.test','developer':True}
        self.app=FastAPI()
        self.app.include_router(b.router)
        self.client=TestClient(self.app)
    def test_requires_real_owner_and_sandbox(self):
        with patch.object(b,'_verified_identity',AsyncMock(return_value={**self.owner,'developer':False})):
            self.assertEqual(self.client.post('/api/billing/sandbox/asaas/checkout',json={'plan':'monthly'}).status_code,403)
        with patch.object(b,'ASAAS_API','https://api.asaas.com/v3'),patch.object(b,'_verified_identity',AsyncMock(return_value=self.owner)):
            self.assertEqual(self.client.post('/api/billing/sandbox/asaas/checkout',json={'plan':'monthly'}).status_code,503)
        self.assertFalse(self.db.exists())
    def test_checkout_webhook_and_status_are_isolated(self):
        b._sandbox_lock=asyncio.Lock()
        client=AsyncMock()
        client.__aenter__.return_value=client
        client.post.return_value=httpx.Response(200,json={'id':'sandbox-checkout-123'})
        with patch.object(b,'_verified_identity',AsyncMock(return_value=self.owner)),patch.object(b,'_price',return_value=6.97),patch.object(b.httpx,'AsyncClient',return_value=client):
            # TestClient uses synchronous httpx.Client, not AsyncClient.
            r=self.client.post('/api/billing/sandbox/asaas/checkout',json={'plan':'monthly'})
            self.assertEqual(r.status_code,200,r.text)
            data=r.json(); ref=data['checkoutRef']
            self.assertTrue(data['checkoutUrl'].startswith('https://sandbox.asaas.com/'))
            self.assertTrue(client.post.call_args.args[0].startswith(b.ASAAS_SANDBOX_URL))
            r=self.client.post('/api/billing/sandbox/asaas/checkout',json={'plan':'monthly'})
            self.assertEqual(r.json()['checkoutRef'],ref)
            self.assertEqual(client.post.await_count,1)
            event={'id':'e1','event':'CHECKOUT_PAID','checkout':{'id':'sandbox-checkout-123','externalReference':ref}}
            self.assertEqual(self.client.post('/api/billing/webhooks/asaas',json=event).status_code,401)
            with patch.object(b,"_billing_rpc",AsyncMock(return_value={"matched":False})):
                self.assertTrue(self.client.post('/api/billing/webhooks/asaas',json=event,headers={'asaas-access-token':'fake-test-token'}).json()['sandbox'])
                self.assertTrue(self.client.post('/api/billing/webhooks/asaas',json=event,headers={'asaas-access-token':'fake-test-token'}).json()['duplicate'])
            state=self.client.get('/api/billing/sandbox/asaas/status',params={'checkout_ref':ref}).json()
            self.assertEqual(state['status'],'paid'); self.assertNotIn('premium',state)
            self.assertFalse(self.db.exists())
    def test_all_three_monthly_tiers(self):
        b._sandbox_lock=asyncio.Lock()
        client=AsyncMock()
        client.__aenter__.return_value=client
        client.post.side_effect=[httpx.Response(200,json={"id":"sandbox-"+tier}) for tier in ("individual","duo","family")]
        with patch.object(b,"_verified_identity",AsyncMock(return_value=self.owner)),patch.object(b.httpx,"AsyncClient",return_value=client):
            for tier,seats,price in (("individual",1,6.97),("duo",2,11.97),("family",7,28.97)):
                r=self.client.post("/api/billing/sandbox/asaas/checkout",json={"plan":tier})
                self.assertEqual(r.status_code,200,r.text)
                self.assertEqual(r.json()["amount"],price)
                self.assertEqual(r.json()["seats"],seats)
                payload=client.post.call_args.kwargs["json"]
                self.assertEqual(payload["subscription"]["cycle"],"MONTHLY")
                self.assertEqual(payload["items"][0]["value"],price)
                self.assertEqual(self.client.post("/api/billing/sandbox/asaas/checkout",json={"plan":tier}).json()["checkoutRef"],r.json()["checkoutRef"])
            self.assertEqual(client.post.await_count,3)
            self.assertEqual(self.client.post("/api/billing/sandbox/asaas/checkout",json={"plan":"yearly"}).status_code,422)
            self.assertEqual(self.client.post("/api/billing/sandbox/asaas/checkout",json={"plan":"family","amount":0.01}).status_code,422)
            self.assertFalse(self.db.exists())
    def test_annual_hidden_and_retired(self):
        data=self.client.get("/api/billing/providers").json()["plans"]
        self.assertIsNone(data["yearlyPrice"])
        self.assertFalse(data["sharedProductionEnabled"])
        self.assertEqual([p["seats"] for p in data["sandboxTiers"]],[1,2,7])
        r=self.client.post("/api/billing/checkout/mercadopago",json={"customer_ref":"test-account","email":"owner@example.test","plan":"yearly"})
        self.assertEqual(r.status_code,409)
    def test_payment_policy_is_not_a_live_cutover(self):
        r=self.client.get("/api/billing/premium/payment-options")
        self.assertEqual(r.status_code,200)
        policy=r.json()
        self.assertEqual(policy["newSubscriptionProvider"],"asaas")
        self.assertEqual(policy["planChangeProvider"],"asaas")
        self.assertEqual(policy["legacyRenewalProvider"],"mercadopago")
        self.assertTrue(policy["legacyRenewalsPreserved"])
        self.assertFalse(policy["customerChoosesProvider"])
        self.assertFalse(policy["cutoverActive"])
        self.assertFalse(policy["sharedProductionEnabled"])
        self.assertEqual(policy["currentNewSubscriptionProvider"],"mercadopago")
        self.assertEqual(policy["migration"]["individualToDuoImmediateChargeCents"],0)
        self.assertTrue(all(not m["productionEnabled"] for m in policy["methods"]))
    def test_group_snapshot_uses_verified_actor(self):
        import uuid
        actor=str(uuid.uuid4())
        client=AsyncMock()
        client.__aenter__.return_value=client
        client.post.return_value=httpx.Response(200,json={"group":None,"invites":[]},request=httpx.Request("POST","https://example.test/rest/v1/rpc/orb_premium_v2_snapshot"))
        with patch.object(b,"_verified_identity",AsyncMock(return_value={"id":actor})),patch.object(b,"_group_service_headers",return_value={"apikey":"test"}),patch.object(b.httpx,"AsyncClient",return_value=client):
            r=self.client.get("/api/billing/premium/group",params={"actor":"untrusted"})
            self.assertEqual(r.status_code,200)
            self.assertEqual(r.json()["userId"],actor)
            self.assertFalse(r.json()["managementEnabled"])
            self.assertEqual(client.post.call_args.kwargs["json"],{"p_actor":actor})
    def test_legacy_endpoint_blocked(self):
        r=self.client.post('/api/billing/checkout/asaas',json={'customer_ref':'test-account','email':'owner@example.test','plan':'monthly'})
        self.assertEqual(r.status_code,403,r.text)
        self.assertFalse(self.db.exists())
if __name__=='__main__': unittest.main()
