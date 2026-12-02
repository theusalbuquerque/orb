import tempfile,unittest,uuid,asyncio
from pathlib import Path
from unittest.mock import patch,AsyncMock
from datetime import date,timedelta
from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import billing_api as b
from sandbox_test_store import FakeSandboxStore

class DeferredRenewalTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db=Path(tmp.name)/"live.sqlite"
        cfg=patch.multiple(b,DB_PATH=str(self.db),ASAAS_API=b.ASAAS_SANDBOX_URL,ASAAS_API_KEY="test",ASAAS_WEBHOOK_TOKEN="test-token")
        cfg.start();self.addCleanup(cfg.stop)
        self.owner={"id":str(uuid.uuid4()),"developer":True}
        self.store=FakeSandboxStore()
        durable=patch.object(b,"_billing_rpc",side_effect=self.store.__call__)
        durable.start();self.addCleanup(durable.stop)
        recovery=patch.object(b,"_sandbox_recover_family",AsyncMock(return_value=None))
        recovery.start();self.addCleanup(recovery.stop)
        app=FastAPI();app.include_router(b.router);self.client=TestClient(app)
        self.path="/api/billing/sandbox/asaas/deferred-renewal"
        self.row={"first_due":"2027-01-15","amount_cents":1197,"checkout_id":"chk_1"}
        self.payment={"checkoutSession":"chk_1","subscription":"sub_1","customer":"cus_1","value":11.97,"billingType":"CREDIT_CARD","status":"PENDING","dueDate":"2027-01-15"}
        self.sub={"id":"sub_1","customer":"cus_1","billingType":"CREDIT_CARD","cycle":"MONTHLY","status":"ACTIVE","value":11.97}
    def test_payload_no_immediate_charge(self):
        for tier,cents in (("individual",697),("duo",1197),("family",2897)):
            payload=b._sandbox_deferred_payload("ref",tier,"2027-01-15")
            self.assertEqual(payload["chargeTypes"],["RECURRENT"])
            self.assertEqual(payload["subscription"]["nextDueDate"],"2027-01-15")
            import base64
            item=payload["items"][0]
            self.assertLessEqual(len(item["name"]),30)
            self.assertLessEqual(len(item["description"]),150)
            self.assertTrue(base64.b64decode(item["imageBase64"],validate=True).startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertEqual(round(payload["items"][0]["value"]*100),cents)
    def test_production_payload_schema(self):
        import base64
        from datetime import date
        for plan in ("individual","duo","family"):
            payload=b._asaas_checkout_payload(str(uuid.uuid4()),plan)
            self.assertEqual(date.fromisoformat(payload["subscription"]["nextDueDate"]).isoformat(),payload["subscription"]["nextDueDate"])
            item=payload["items"][0]
            self.assertLessEqual(len(item["name"]),30)
            self.assertTrue(base64.b64decode(item["imageBase64"],validate=True).startswith(b"\x89PNG"))
        self.assertFalse(b._asaas_sales_enabled())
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
    def test_unbound_reservation_survives_restart_and_blocks_retry(self):
        import time
        b._sandbox_lock=asyncio.Lock()
        ref=str(uuid.uuid4())
        self.store.seed("renewal",self.owner["id"],ref,"duo",1197,"2027-01-15",created_at=time.time()-180)
        upstream=AsyncMock();upstream.__aenter__.return_value=upstream
        with patch.object(b,"_verified_identity",AsyncMock(return_value=self.owner)),patch.object(b.httpx,"AsyncClient",return_value=upstream):
            self.assertEqual(self.client.post(self.path,json={"plan":"duo"}).status_code,409)
            upstream.post.assert_not_awaited()
            self.assertEqual(self.store.rows[ref]["state"],"creating")
        self.assertFalse(self.db.exists())
    def test_unbound_with_provider_record_stays_blocked(self):
        import time
        b._sandbox_lock=asyncio.Lock()
        self.store.seed("renewal",self.owner["id"],str(uuid.uuid4()),"duo",1197,"2027-01-15",created_at=time.time()-180)
        upstream=AsyncMock();upstream.__aenter__.return_value=upstream
        with patch.object(b,"_verified_identity",AsyncMock(return_value=self.owner)),patch.object(b.httpx,"AsyncClient",return_value=upstream):
            self.assertEqual(self.client.post(self.path,json={"plan":"duo"}).status_code,409)
            upstream.post.assert_not_awaited()
    def test_rejected_request_releases_and_redacts(self):
        b._sandbox_lock=asyncio.Lock()
        upstream=AsyncMock();upstream.__aenter__.return_value=upstream
        upstream.post.side_effect=[httpx.Response(400,json={"errors":[{"code":"invalid_object","description":"nextDueDate invalid private@example.test"}]},request=httpx.Request("POST",b.ASAAS_SANDBOX_URL+"/checkouts")),
            httpx.Response(200,json={"id":"chk_2"},request=httpx.Request("POST",b.ASAAS_SANDBOX_URL+"/checkouts"))]
        with patch.object(b,"_verified_identity",AsyncMock(return_value=self.owner)),patch.object(b.httpx,"AsyncClient",return_value=upstream):
            r=self.client.post(self.path,json={"plan":"duo"})
            self.assertEqual(r.status_code,502,r.text)
            self.assertEqual(r.json()["detail"]["providerCodes"],["invalid_object"])
            self.assertIn("due_date",r.json()["detail"]["fields"])
            self.assertNotIn("private@example.test",r.text)
            self.assertEqual(self.client.post(self.path,json={"plan":"duo"}).status_code,200)
            self.assertEqual(upstream.post.await_count,2)
    def test_conventional_evidence_is_linked_and_redacted(self):
        import time
        with b._sandbox_db() as conn:
            conn.execute("INSERT INTO sandbox_checkout(ref,user_id,plan,amount,status,checkout_id,created_at) VALUES(?,?,?,?,?,?,?)",
                (str(uuid.uuid4()),self.owner["id"],"duo",11.97,"paid","chk_1",time.time()))
            conn.execute("INSERT INTO sandbox_checkout(ref,user_id,plan,amount,status,checkout_id,created_at) VALUES(?,?,?,?,?,?,?)",
                (str(uuid.uuid4()),"other","duo",11.97,"paid","chk_other",time.time()))
        upstream=AsyncMock();upstream.__aenter__.return_value=upstream
        pay={**self.payment,"id":"pay_1","status":"CONFIRMED","paymentDate":"2027-01-15","creditCard":{"creditCardNumber":"private"}}
        sub={**self.sub,"nextDueDate":"2027-02-15"}
        upstream.get.side_effect=[httpx.Response(200,json={"data":[pay,{**pay,"checkoutSession":"chk_other"}],"hasMore":False},request=httpx.Request("GET",b.ASAAS_SANDBOX_URL+"/payments")),
            httpx.Response(200,json=sub,request=httpx.Request("GET",b.ASAAS_SANDBOX_URL+"/subscriptions/sub_1"))]
        with patch.object(b.httpx,"AsyncClient",return_value=upstream):
            result=asyncio.run(b._sandbox_conventional_evidence(self.owner["id"]))
        self.assertEqual(len(result),1)
        self.assertEqual(result[0]["amountCents"],1197)
        self.assertEqual(result[0]["paymentStatus"],"CONFIRMED")
        self.assertEqual(result[0]["nextDueDate"],"2027-02-15")
        self.assertNotIn("private",str(result))
        self.assertEqual(upstream.get.await_count,2)
    def test_full_recurrence_evidence_and_switch_date_guard(self):
        row={**self.row,"plan":"duo"}
        pay={**self.payment,"id":"pay_1"}
        sub={**self.sub,"nextDueDate":"2027-02-15"}
        evidence=b._sandbox_renewal_assessment(row,[pay],sub,[pay])
        self.assertTrue(evidence["pendingWithoutCaptureObserved"])
        self.assertFalse(evidence["authorizationVerified"])
        self.assertEqual(evidence["firstPaymentStatus"],"PENDING")
        old={"plan":"individual","paymentStatus":"CONFIRMED","subscriptionStatus":"ACTIVE","nextDueDate":"2027-01-20"}
        result=b._sandbox_switch_preflight(row,evidence,[old])
        self.assertEqual(result["reason"],"BILLING_DATE_MISMATCH")
        self.assertFalse(result["executionEnabled"])
        self.assertTrue(result["oldRecurrencePreserved"])
        aligned=b._sandbox_switch_preflight(row,evidence,[{**old,"nextDueDate":"2027-01-15"}])
        self.assertTrue(aligned["alignedPaidPeriod"])
        self.assertFalse(aligned["executionEnabled"])
    def test_full_recurrence_rejects_hidden_capture_or_wrong_schedule(self):
        row={**self.row,"plan":"duo"}
        pay={**self.payment,"id":"pay_1"}
        sub={**self.sub,"nextDueDate":"2027-02-15"}
        for other in ({**pay,"paymentDate":"2027-01-01"},{**pay,"status":"CONFIRMED"},
                      {**pay,"id":"pay_2","dueDate":"2027-01-01"},
                      {**pay,"customer":"other"}):
            with self.subTest(other=other):
                result=b._sandbox_renewal_assessment(row,[pay],sub,[pay,other] if other["id"]!="pay_1" else [other])
                self.assertFalse(result["pendingWithoutCaptureObserved"])
        result=b._sandbox_renewal_assessment(row,[pay],{**sub,"nextDueDate":"2027-02-16"},[pay])
        self.assertFalse(result["pendingWithoutCaptureObserved"])
    def test_full_provider_read_only(self):
        pay={**self.payment,"id":"pay_1"}
        sub={**self.sub,"nextDueDate":"2027-02-15"}
        upstream=AsyncMock();upstream.__aenter__.return_value=upstream
        upstream.get.side_effect=[
            httpx.Response(200,json={"data":[pay],"hasMore":False},request=httpx.Request("GET",b.ASAAS_SANDBOX_URL+"/payments")),
            httpx.Response(200,json=sub,request=httpx.Request("GET",b.ASAAS_SANDBOX_URL+"/subscriptions/sub_1")),
            httpx.Response(200,json={"data":[pay],"hasMore":False},request=httpx.Request("GET",b.ASAAS_SANDBOX_URL+"/payments"))]
        with patch.object(b.httpx,"AsyncClient",return_value=upstream):
            evidence=asyncio.run(b._sandbox_read_deferred_evidence(self.row))
        self.assertTrue(evidence["pendingWithoutCaptureObserved"])
        self.assertEqual(upstream.get.call_args.kwargs["params"]["subscription"],"sub_1")
        upstream.post.assert_not_awaited()
        upstream.delete.assert_not_awaited()
    def test_historical_family_recovery_requires_unique_matching_provider_record(self):
        pay={**self.payment,"id":"pay_family","dateCreated":"2026-12-02","dueDate":"2026-12-16",
            "value":28.97,"externalReference":str(uuid.uuid4())}
        upstream=AsyncMock();upstream.__aenter__.return_value=upstream
        upstream.get.return_value=httpx.Response(200,json={"data":[pay],"hasMore":False},
            request=httpx.Request("GET",b.ASAAS_SANDBOX_URL+"/payments"))
        with patch.object(b.httpx,"AsyncClient",return_value=upstream),patch.object(b,"_sandbox_read_deferred_evidence",AsyncMock(return_value={"pendingWithoutCaptureObserved":True})):
            row=asyncio.run(b._sandbox_recovery_candidate())
            self.assertEqual(row["ref"],pay["externalReference"])
            self.assertEqual(row["first_due"],"2026-12-16")
            self.assertEqual(row["amount_cents"],2897)
            self.assertEqual(upstream.get.call_args.kwargs["params"]["dueDate[ge]"],"2026-12-16")
            upstream.post.assert_not_awaited()
            upstream.get.return_value=httpx.Response(200,json={"data":[pay,{**pay,"id":"pay_other"}],"hasMore":False},
                request=httpx.Request("GET",b.ASAAS_SANDBOX_URL+"/payments"))
            from fastapi import HTTPException
            with self.assertRaises(HTTPException) as error:
                asyncio.run(b._sandbox_recovery_candidate())
            self.assertEqual(error.exception.status_code,409)
    def test_due_date_fallback_requires_exact_checkout_match(self):
        pay={**self.payment,"id":"pay_1"}
        sub={**self.sub,"nextDueDate":"2027-02-15"}
        upstream=AsyncMock();upstream.__aenter__.return_value=upstream
        def response(data):
            return httpx.Response(200,json=data,request=httpx.Request("GET",b.ASAAS_SANDBOX_URL+"/payments"))
        upstream.get.side_effect=[
            response({"data":[],"hasMore":False}),
            response({"data":[{**pay,"checkoutSession":"other","id":"pay_other"},pay],"hasMore":False}),
            response(sub),response({"data":[pay],"hasMore":False})]
        with patch.object(b.httpx,"AsyncClient",return_value=upstream):
            evidence=asyncio.run(b._sandbox_read_deferred_evidence(self.row))
        self.assertTrue(evidence["pendingWithoutCaptureObserved"])
        self.assertEqual(upstream.get.call_args_list[1].kwargs["params"]["dueDate[ge]"],self.row["first_due"])
        upstream.get.side_effect=[response({"data":[],"hasMore":False}),
            response({"data":[{**pay,"checkoutSession":"other"}],"hasMore":False})]
        with patch.object(b.httpx,"AsyncClient",return_value=upstream):
            evidence=asyncio.run(b._sandbox_read_deferred_evidence(self.row))
        self.assertEqual(evidence["evidence"],"awaiting_provider_records")
        self.assertFalse(evidence["authorizationVerified"])
    def test_owner_and_environment_required(self):
        with patch.object(b,"_verified_identity",AsyncMock(return_value={**self.owner,"developer":False})):
            self.assertEqual(self.client.post(self.path,json={"plan":"duo"}).status_code,403)
        with patch.object(b,"_verified_identity",AsyncMock(return_value=self.owner)),patch.object(b,"ASAAS_API","https://api.asaas.com/v3"):
            self.assertEqual(self.client.post(self.path,json={"plan":"duo"}).status_code,503)
        self.assertFalse(self.db.exists())
