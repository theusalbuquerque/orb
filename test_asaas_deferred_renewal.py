import tempfile,unittest,uuid,asyncio
from pathlib import Path
from unittest.mock import patch,AsyncMock
from datetime import date,timedelta
from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import billing_api as b

class DeferredRenewalTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db=Path(tmp.name)/"live.sqlite"
        cfg=patch.multiple(b,DB_PATH=str(self.db),ASAAS_API=b.ASAAS_SANDBOX_URL,ASAAS_API_KEY="test",ASAAS_WEBHOOK_TOKEN="test-token")
        cfg.start();self.addCleanup(cfg.stop)
        self.owner={"id":str(uuid.uuid4()),"developer":True}
        app=FastAPI();app.include_router(b.router);self.client=TestClient(app)
        self.path="/api/billing/sandbox/asaas/deferred-renewal"
        self.row={"first_due":"2027-01-15","amount_cents":1197,"checkout_id":"chk_1"}
        self.payment={"checkoutSession":"chk_1","subscription":"sub_1","customer":"cus_1","value":11.97,"billingType":"CREDIT_CARD","status":"PENDING","dueDate":"2027-01-15"}
        self.sub={"id":"sub_1","customer":"cus_1","billingType":"CREDIT_CARD","cycle":"MONTHLY","status":"ACTIVE","value":11.97}
    def test_payload_no_immediate_charge(self):
        for tier,cents in (("individual",697),("duo",1197),("family",2897)):
            payload=b._sandbox_deferred_payload("ref",tier,"2027-01-15")
            self.assertEqual(payload["chargeTypes"],["RECURRENT"])
            self.assertEqual(payload["subscription"]["nextDueDate"],"2027-01-15 00:00:00")
            self.assertEqual(round(payload["items"][0]["value"]*100),cents)
    def test_future_evidence(self):
        r=b._sandbox_deferred_evidence(self.row,[self.payment],self.sub)
        self.assertEqual(r["evidence"],"future_recurrence_observed")
        self.assertFalse(r["prematureCharge"])
    def test_empty_and_early_and_mismatch(self):
        self.assertEqual(b._sandbox_deferred_evidence(self.row,[],{})["evidence"],"awaiting_provider_records")
        r=b._sandbox_deferred_evidence(self.row,[{**self.payment,"status":"CONFIRMED","paymentDate":"2027-01-01"}],self.sub)
        self.assertTrue(r["prematureCharge"])
        for change in ({"value":6.97},{"customer":"other"},{"checkoutSession":"wrong"}):
            self.assertEqual(b._sandbox_deferred_evidence(self.row,[{**self.payment,**change}],self.sub)["evidence"],"provider_mismatch_review")
    def test_create_reuse_and_read_isolated(self):
        b._sandbox_lock=asyncio.Lock()
        upstream=AsyncMock();upstream.__aenter__.return_value=upstream
        upstream.post.return_value=httpx.Response(200,json={"id":"chk_1"},request=httpx.Request("POST",b.ASAAS_SANDBOX_URL+"/checkouts"))
        upstream.get.return_value=httpx.Response(200,json={"data":[],"hasMore":False},request=httpx.Request("GET",b.ASAAS_SANDBOX_URL+"/payments"))
        with patch.object(b,"_verified_identity",AsyncMock(return_value=self.owner)),patch.object(b.httpx,"AsyncClient",return_value=upstream):
            r=self.client.post(self.path,json={"plan":"duo"})
            self.assertEqual(r.status_code,200,r.text)
            data=r.json()
            self.assertTrue(data["sandbox"])
            self.assertEqual(data["expectedChargeNowCents"],0)
            self.assertFalse(data["entitlementGranted"])
            self.assertGreater(date.fromisoformat(data["firstDueDate"]),date.today()+timedelta(days=10))
            self.assertEqual(upstream.post.call_args.args[0],b.ASAAS_SANDBOX_URL+"/checkouts")
            self.assertEqual(self.client.post(self.path,json={"plan":"duo"}).json()["checkoutRef"],data["checkoutRef"])
            self.assertEqual(self.client.post(self.path,json={"plan":"family"}).status_code,409)
            self.assertEqual(upstream.post.await_count,1)
            result=self.client.get(self.path+"/status",params={"checkout_ref":data["checkoutRef"]})
            self.assertEqual(result.status_code,200,result.text)
            self.assertEqual(result.json()["evidence"],"awaiting_provider_records")
            self.assertFalse(result.json()["authorizationVerified"])
            recovered=self.client.get(self.path+"/status")
            self.assertEqual(recovered.status_code,200,recovered.text)
            self.assertEqual(recovered.json()["checkoutRef"],data["checkoutRef"])
            with patch.object(b,"_verified_identity",AsyncMock(return_value={"id":str(uuid.uuid4()),"developer":True})):
                self.assertEqual(self.client.get(self.path+"/status").status_code,404)
                self.assertEqual(self.client.get(self.path+"/status",params={"checkout_ref":data["checkoutRef"]}).status_code,404)
            self.assertEqual(upstream.get.call_args.args[0],b.ASAAS_SANDBOX_URL+"/payments")
        self.assertFalse(self.db.exists())
    def test_signed_expiry_releases_reservation(self):
        b._sandbox_lock=asyncio.Lock()
        upstream=AsyncMock();upstream.__aenter__.return_value=upstream
        upstream.post.side_effect=[httpx.Response(200,json={"id":cid},request=httpx.Request("POST",b.ASAAS_SANDBOX_URL+"/checkouts")) for cid in ("chk_first","chk_second")]
        upstream.get.return_value=httpx.Response(200,json={"data":[],"hasMore":False},request=httpx.Request("GET",b.ASAAS_SANDBOX_URL+"/payments"))
        with patch.object(b,"_verified_identity",AsyncMock(return_value=self.owner)),patch.object(b.httpx,"AsyncClient",return_value=upstream):
            first=self.client.post(self.path,json={"plan":"duo"}).json()
            event={"id":"evt_expire","event":"CHECKOUT_EXPIRED","checkout":{"id":"chk_first","externalReference":first["checkoutRef"],"status":"EXPIRED"}}
            path="/api/billing/webhooks/asaas"
            self.assertEqual(self.client.post(path,json=event).status_code,401)
            self.assertEqual(self.client.post(self.path,json={"plan":"family"}).status_code,409)
            headers={"asaas-access-token":"test-token"}
            self.assertEqual(self.client.post(path,json=event,headers=headers).status_code,200)
            self.assertTrue(self.client.post(path,json=event,headers=headers).json()["duplicate"])
            expired=self.client.get(self.path+"/status",params={"checkout_ref":first["checkoutRef"]}).json()
            self.assertEqual(expired["state"],"expired")
            self.assertIsNone(expired["checkoutUrl"])
            second=self.client.post(self.path,json={"plan":"family"})
            self.assertEqual(second.status_code,200,second.text)
            self.assertNotEqual(second.json()["checkoutRef"],first["checkoutRef"])
            self.assertEqual(upstream.post.await_count,2)
        self.assertFalse(self.db.exists())
    def test_paid_event_holds_checkout_and_no_real_entitlement(self):
        b._sandbox_lock=asyncio.Lock()
        upstream=AsyncMock();upstream.__aenter__.return_value=upstream
        upstream.post.return_value=httpx.Response(200,json={"id":"chk_1"},request=httpx.Request("POST",b.ASAAS_SANDBOX_URL+"/checkouts"))
        upstream.get.return_value=httpx.Response(200,json={"data":[],"hasMore":False},request=httpx.Request("GET",b.ASAAS_SANDBOX_URL+"/payments"))
        with patch.object(b,"_verified_identity",AsyncMock(return_value=self.owner)),patch.object(b.httpx,"AsyncClient",return_value=upstream):
            data=self.client.post(self.path,json={"plan":"duo"}).json()
            path="/api/billing/webhooks/asaas";headers={"asaas-access-token":"test-token"}
            checkout={"id":"chk_1","externalReference":data["checkoutRef"]}
            self.assertEqual(self.client.post(path,json={"id":"evt_paid","event":"CHECKOUT_PAID","checkout":{**checkout,"status":"PAID"}},headers=headers).status_code,200)
            # A late expiry cannot overwrite an observed completed checkout.
            self.assertEqual(self.client.post(path,json={"id":"evt_late","event":"CHECKOUT_EXPIRED","checkout":{**checkout,"status":"EXPIRED"}},headers=headers).status_code,200)
            result=self.client.get(self.path+"/status").json()
            self.assertEqual(result["state"],"review")
            self.assertIsNone(result["checkoutUrl"])
            self.assertFalse(result["authorizationVerified"])
            self.assertFalse(result["entitlementGranted"])
            self.assertEqual(self.client.post(self.path,json={"plan":"duo"}).status_code,409)
            self.assertEqual(upstream.post.await_count,1)
        self.assertFalse(self.db.exists())
    def test_owner_and_environment_required(self):
        with patch.object(b,"_verified_identity",AsyncMock(return_value={**self.owner,"developer":False})):
            self.assertEqual(self.client.post(self.path,json={"plan":"duo"}).status_code,403)
        with patch.object(b,"_verified_identity",AsyncMock(return_value=self.owner)),patch.object(b,"ASAAS_API","https://api.asaas.com/v3"):
            self.assertEqual(self.client.post(self.path,json={"plan":"duo"}).status_code,503)
        self.assertFalse(self.db.exists())
