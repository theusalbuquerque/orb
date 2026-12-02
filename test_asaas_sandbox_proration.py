import asyncio,tempfile,time,unittest,uuid
from pathlib import Path
from unittest.mock import patch,AsyncMock
from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import billing_api as b
from sandbox_test_store import FakeSandboxStore

class SandboxProrationTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db=Path(tmp.name)/"live.sqlite"
        cfg=patch.multiple(b,DB_PATH=str(self.db),ASAAS_API=b.ASAAS_SANDBOX_URL,ASAAS_API_KEY="test",ASAAS_WEBHOOK_TOKEN="test-token")
        cfg.start();self.addCleanup(cfg.stop)
        self.owner={"id":str(uuid.uuid4()),"developer":True}
        self.ref=str(uuid.uuid4())
        self.store=FakeSandboxStore()
        self.store.seed("renewal",self.owner["id"],self.ref,"family",2897,"2027-01-15",cid="chk_family",state="review")
        durable=patch.object(b,"_billing_rpc",side_effect=self.store.__call__)
        durable.start();self.addCleanup(durable.stop)
        recovery=patch.object(b,"_sandbox_recover_family",AsyncMock(return_value=None))
        recovery.start();self.addCleanup(recovery.stop)
        app=FastAPI();app.include_router(b.router);self.client=TestClient(app)
        self.path="/api/billing/sandbox/asaas/proration"
        b._sandbox_lock=asyncio.Lock()
        self.auth=patch.object(b,"_verified_identity",AsyncMock(return_value=self.owner));self.auth.start();self.addCleanup(self.auth.stop)
        self.pay={"id":"pay_1","customer":"cus_1","checkoutSession":"chk_detached","billingType":"CREDIT_CARD","value":7.93,"status":"CONFIRMED","paymentDate":"2026-12-02"}
    def upstream(self):
        client=AsyncMock();client.__aenter__.return_value=client
        client.post.return_value=httpx.Response(200,json={"id":"chk_detached"},request=httpx.Request("POST",b.ASAAS_SANDBOX_URL+"/checkouts"))
        client.get.return_value=httpx.Response(200,json={"data":[self.pay],"hasMore":False},request=httpx.Request("GET",b.ASAAS_SANDBOX_URL+"/payments"))
        return client
    def test_simulated_proration_payload(self):
        fixture=b._sandbox_proration_fixture()
        self.assertTrue(fixture["simulated"])
        self.assertEqual(fixture["chargeCents"],793)
        payload=b._sandbox_proration_payload("ref",793)
        self.assertEqual(payload["chargeTypes"],["DETACHED"])
        self.assertEqual(payload["billingTypes"],["CREDIT_CARD"])
        self.assertNotIn("subscription",payload)
        self.assertNotIn("installment",payload)
        self.assertEqual(payload["items"][0]["value"],7.93)
    def test_create_reuse_verify_no_entitlement(self):
        upstream=self.upstream()
        with patch.object(b,"_sandbox_read_deferred_evidence",AsyncMock(return_value={"pendingWithoutCaptureObserved":True})),patch.object(b.httpx,"AsyncClient",return_value=upstream):
            r=self.client.post(self.path)
            self.assertEqual(r.status_code,200,r.text)
            result=r.json()
            self.assertEqual(result["renewalRef"],self.ref)
            self.assertEqual(result["chargeCents"],793)
            self.assertFalse(result["executionEnabled"])
            self.assertFalse(result["entitlementGranted"])
            self.assertEqual(self.client.post(self.path).json()["checkoutRef"],result["checkoutRef"])
            self.assertEqual(upstream.post.await_count,1)
            event={"id":"evt_pror_paid","event":"CHECKOUT_PAID","checkout":{"id":"chk_detached","externalReference":result["checkoutRef"],"status":"PAID"}}
            self.assertEqual(self.client.post("/api/billing/webhooks/asaas",json=event).status_code,401)
            self.assertEqual(self.client.post("/api/billing/webhooks/asaas",json=event,headers={"asaas-access-token":"test-token"}).status_code,200)
            self.assertEqual(self.store.rows[result["checkoutRef"]]["state"],"review")
            status=self.client.get(self.path+"/status").json()
            self.assertTrue(status["paymentVerified"])
            self.assertEqual(status["state"],"confirmed")
            self.assertFalse(status["productionEnabled"])
            self.assertFalse(status["entitlementGranted"])
            self.assertEqual(self.client.post(self.path).status_code,409)
            upstream.delete.assert_not_awaited()
        self.assertFalse(self.db.exists())
    def test_no_evidence_no_checkout(self):
        upstream=self.upstream()
        with patch.object(b,"_sandbox_read_deferred_evidence",AsyncMock(return_value={"pendingWithoutCaptureObserved":False})),patch.object(b.httpx,"AsyncClient",return_value=upstream):
            self.assertEqual(self.client.post(self.path).status_code,409)
            upstream.post.assert_not_awaited()
    def test_other_account_and_production_blocked(self):
        upstream=self.upstream()
        with patch.object(b,"_verified_identity",AsyncMock(return_value={"id":str(uuid.uuid4()),"developer":True})),patch.object(b.httpx,"AsyncClient",return_value=upstream):
            self.assertEqual(self.client.post(self.path).status_code,409)
            self.assertEqual(self.client.get(self.path+"/status").status_code,404)
            upstream.post.assert_not_awaited()
        with patch.object(b,"_verified_identity",AsyncMock(return_value={**self.owner,"developer":False})):
            self.assertEqual(self.client.post(self.path).status_code,403)
        with patch.object(b,"_asaas_sandbox_ready",return_value=False):
            self.assertEqual(self.client.post(self.path).status_code,503)
    def test_reject_wrong_payment(self):
        row={"checkout_id":"chk_detached","amount_cents":793}
        for change in ({"value":7.92},{"subscription":"sub_1"},{"installment":"inst_1"},{"checkoutSession":"wrong"},{"status":"REFUNDED"},{"status":"AUTHORIZED"},{"paymentDate":None},{"deleted":True}):
            with self.subTest(change=change):
                self.assertFalse(b._sandbox_proration_evidence(row,[{**self.pay,**change}])["paymentVerified"])
        self.assertFalse(b._sandbox_proration_evidence(row,[self.pay,self.pay])["paymentVerified"])
    def test_ambiguous_reservation_blocks_replay(self):
        upstream=self.upstream()
        upstream.post.side_effect=httpx.ReadTimeout("timeout")
        with patch.object(b,"_sandbox_read_deferred_evidence",AsyncMock(return_value={"pendingWithoutCaptureObserved":True})),patch.object(b.httpx,"AsyncClient",return_value=upstream):
            self.assertEqual(self.client.post(self.path).status_code,503)
            self.assertEqual(self.client.post(self.path).status_code,409)
            self.assertEqual(upstream.post.await_count,1)

    def test_switch_preflight_is_read_only_and_refuses_unaligned_dates(self):
        import copy
        self.store.seed("proration",self.owner["id"],str(uuid.uuid4()),"family",793,
            parent=self.ref,cid="chk_detached",state="confirmed")
        upstream=self.upstream()
        snapshot=copy.deepcopy(self.store.rows)
        old=[{"plan":"duo","paymentStatus":"CONFIRMED","subscriptionStatus":"ACTIVE","nextDueDate":"2027-01-02"}]
        with patch.object(b,"_sandbox_read_deferred_evidence",AsyncMock(return_value={"pendingWithoutCaptureObserved":True})),patch.object(b,"_sandbox_conventional_evidence",AsyncMock(return_value=old)),patch.object(b.httpx,"AsyncClient",return_value=upstream):
            result=self.client.get("/api/billing/sandbox/asaas/switch-preflight")
            self.assertEqual(result.status_code,200,result.text)
            result=result.json()
            self.assertTrue(result["prorationVerified"])
            self.assertFalse(result["executionEnabled"])
            self.assertFalse(result["authorizationVerified"])
            self.assertEqual(result["reason"],"BILLING_DATE_MISMATCH")
            self.assertIn("NEW_AUTHORIZATION_NOT_VERIFIED",result["blockers"])
            upstream.post.assert_not_awaited()
            upstream.delete.assert_not_awaited()
            upstream.put.assert_not_awaited()
        self.assertEqual(self.store.rows,snapshot)
    def test_switch_preflight_rejects_non_developer(self):
        with patch.object(b,"_verified_identity",AsyncMock(return_value={**self.owner,"developer":False})):
            self.assertEqual(self.client.get("/api/billing/sandbox/asaas/switch-preflight").status_code,403)
    def test_switch_preflight_rechecks_confirmed_payment(self):
        self.store.seed("proration",self.owner["id"],str(uuid.uuid4()),"family",793,
            parent=self.ref,cid="chk_detached",state="confirmed")
        self.pay["status"]="REFUNDED"
        upstream=self.upstream()
        with patch.object(b,"_sandbox_read_deferred_evidence",AsyncMock(return_value={"pendingWithoutCaptureObserved":True})),patch.object(b,"_sandbox_conventional_evidence",AsyncMock(return_value=[])),patch.object(b.httpx,"AsyncClient",return_value=upstream):
            result=self.client.get("/api/billing/sandbox/asaas/switch-preflight").json()
            self.assertFalse(result["prorationVerified"])
            self.assertIn("PRORATION_NOT_VERIFIED",result["blockers"])
            self.assertFalse(result["executionEnabled"])
