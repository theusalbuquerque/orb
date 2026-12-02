import unittest, uuid
from copy import deepcopy
from datetime import date
from unittest.mock import AsyncMock, patch
import httpx
from premium_reprice_executor import execute_reprice
from sandbox_reprice_adapter import SandboxRepriceJournal,SandboxRepriceProvider
from fastapi import FastAPI
from fastapi.testclient import TestClient
import billing_api as b

class SandboxIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_full_dispatch_and_recovery(self):
        owner=str(uuid.uuid4()); operation=str(uuid.uuid4())
        checkout=SandboxRepriceProvider.checkout
        row=dict(operation=operation,owner=owner,contract="sub_test",state="prepared",revision=0,snapshot=None,won=True)
        async def rpc(name,args):
            self.assertEqual(name,"orb_sandbox_reprice")
            self.assertEqual(args["p_owner"],owner)
            self.assertEqual(args["p_checkout"],checkout)
            a=args["p_action"]
            if a=="claim":
                if row["state"]!="prepared": return {"won":False}
                row.update(state="requested",revision=1,snapshot=deepcopy(args["p_snapshot"]))
            elif a=="confirm":
                self.assertEqual(args["p_snapshot"],row["snapshot"])
                self.assertEqual(args["p_revision"],1)
                row.update(state="verified",revision=2)
            return deepcopy(row)
        sub=dict(id="sub_test",customer="cus_test",status="ACTIVE",cycle="MONTHLY",billingType="CREDIT_CARD",value=28.97,nextDueDate="2027-01-16")
        pay=dict(id="pay_test",subscription="sub_test",customer="cus_test",billingType="CREDIT_CARD",value=28.97,status="PENDING",dueDate="2026-12-16",checkoutSession=checkout,invoiceNumber="23766757")
        calls=[]
        def handler(req):
            self.assertEqual(req.url.host,"api-sandbox.asaas.com")
            if req.method=="PUT":
                calls.append(req)
                sub["value"]=pay["value"]=11.97
                raise httpx.ReadTimeout("simulated",request=req)
            if req.url.path=="/v3/subscriptions/sub_test": return httpx.Response(200,json=sub)
            return httpx.Response(200,json={"data":[pay],"hasMore":False})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider=SandboxRepriceProvider(client,"test",checkout)
            contract,customer=await provider.resolve()
            journal=SandboxRepriceJournal(rpc,owner,checkout,contract,customer)
            await journal.reserve()
            ctx=dict(operation=operation,owner=owner,contract=contract,customer=customer,current="family",target="duo",renewal=date(2026,12,16),accepted=True,receiptVerified=True,chargeCents=0)
            self.assertEqual((await execute_reprice(ctx,journal,provider,date(2026,12,2)))["state"],"requested")
            # Simulate server restart: construct a fresh adapter.
            journal=SandboxRepriceJournal(rpc,owner,checkout,contract,customer)
            await journal.reserve()
            self.assertEqual((await execute_reprice(ctx,journal,provider,date(2026,12,2)))["state"],"verified")
            self.assertEqual(len(calls),1)
    async def test_wrong_fixture_rejected(self):
        async with httpx.AsyncClient() as client:
            with self.assertRaises(ValueError): SandboxRepriceProvider(client,"test","wrong")
    async def test_wrong_invoice_rejected(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r:httpx.Response(200,json={"data":[{"checkoutSession":SandboxRepriceProvider.checkout,"invoiceNumber":"other"}],"hasMore":False}))) as client:
            provider=SandboxRepriceProvider(client,"test",SandboxRepriceProvider.checkout)
            with self.assertRaises(ValueError): await provider.resolve()

class RouteTests(unittest.TestCase):
    def setUp(self):
        app=FastAPI();app.include_router(b.router);self.client=TestClient(app)
        self.path="/api/billing/sandbox/asaas/reprice/restore-duo"
    def test_non_developer(self):
        with patch.object(b,"_verified_identity",AsyncMock(return_value={"developer":False})),patch.object(b,"_billing_rpc",AsyncMock()) as rpc:
            self.assertEqual(self.client.post(self.path).status_code,403)
            rpc.assert_not_awaited()
    def test_wrong_checkout(self):
        with patch.object(b,"_verified_identity",AsyncMock(return_value={"developer":True,"id":str(uuid.uuid4())})),patch.object(b,"_asaas_sandbox_ready",return_value=True),patch.object(b,"_billing_rpc",AsyncMock(return_value={"checkout":"other"})):
            self.assertEqual(self.client.post(self.path).status_code,409)
