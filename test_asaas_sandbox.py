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
            self.assertTrue(self.client.post('/api/billing/webhooks/asaas',json=event,headers={'asaas-access-token':'fake-test-token'}).json()['sandbox'])
            self.assertTrue(self.client.post('/api/billing/webhooks/asaas',json=event,headers={'asaas-access-token':'fake-test-token'}).json()['duplicate'])
            state=self.client.get('/api/billing/sandbox/asaas/status',params={'checkout_ref':ref}).json()
            self.assertEqual(state['status'],'paid'); self.assertNotIn('premium',state)
            self.assertFalse(self.db.exists())
    def test_legacy_endpoint_blocked(self):
        r=self.client.post('/api/billing/checkout/asaas',json={'customer_ref':'test-account','email':'owner@example.test','plan':'monthly'})
        self.assertEqual(r.status_code,403,r.text)
        self.assertFalse(self.db.exists())
if __name__=='__main__': unittest.main()
