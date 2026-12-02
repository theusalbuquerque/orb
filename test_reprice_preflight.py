import unittest, uuid
from datetime import datetime, timezone, timedelta
from unittest.mock import patch, AsyncMock
from fastapi import FastAPI
from fastapi.testclient import TestClient
import billing_api as b

class RepricePreflightTests(unittest.TestCase):
    def setUp(self):
        app=FastAPI(); app.include_router(b.router)
        self.client=TestClient(app)
        self.actor=str(uuid.uuid4()); self.quote=str(uuid.uuid4())
        self.path="/api/billing/premium/plan-change/reprice/"+self.quote
        due=datetime.now(timezone.utc).date()+timedelta(days=14)
        self.ctx=dict(contract="sub_test",receipt="pay_paid",current="duo",target="family",
            renewal=due.isoformat()+"T03:00:00+00:00",paidCents=1197,chargeCents=793,renewalCents=2897,executionEnabled=False)
        self.sub=dict(id="sub_test",customer="cus_test",status="ACTIVE",cycle="MONTHLY",billingType="CREDIT_CARD",value=11.97,nextDueDate=(due+timedelta(days=31)).isoformat())
        self.paid=dict(id="pay_paid",subscription="sub_test",customer="cus_test",billingType="CREDIT_CARD",value=11.97,status="CONFIRMED",dueDate=(due-timedelta(days=30)).isoformat())
        self.pending=dict(self.paid,id="pay_pending",status="PENDING",dueDate=due.isoformat())
        self.auth=patch.object(b,"_verified_identity",AsyncMock(return_value={"id":self.actor,"developer":False}))
        self.auth.start(); self.addCleanup(self.auth.stop)
    def check(self,expected):
        with patch.object(b,"_billing_rpc",AsyncMock(return_value=self.ctx)) as rpc,patch.object(b,"_asaas_verified_object",AsyncMock(side_effect=[self.paid,self.sub])),patch.object(b,"_reprice_provider_payments",AsyncMock(return_value=[self.paid,self.pending])):
            r=self.client.get(self.path)
            self.assertEqual(r.status_code,expected,r.text)
            rpc.assert_awaited_once_with("orb_reprice_context",{"p_actor":self.actor,"p_quote":self.quote})
            return r.json()
    def test_preflight(self):
        out=self.check(200)
        self.assertTrue(out["providerPreflightPassed"])
        self.assertTrue(out["updatePendingPayments"])
        self.assertFalse(out["executionEnabled"])
        self.assertFalse(out["entitlementGranted"])
    def test_refund_blocks(self):
        self.paid["status"]="REFUNDED"
        self.check(409)
    def test_pending_before_renewal_blocks(self):
        self.pending["dueDate"]=self.paid["dueDate"]
        self.check(409)
    def test_invalid_quote_price_blocks(self):
        self.ctx["renewalCents"]=1
        self.check(409)
    def test_dev_blocked(self):
        with patch.object(b,"_verified_identity",AsyncMock(return_value={"id":self.actor,"developer":True})),patch.object(b,"_billing_rpc",AsyncMock()) as rpc:
            self.assertEqual(self.client.get(self.path).status_code,409)
            rpc.assert_not_awaited()
