import os,unittest,uuid
from unittest.mock import AsyncMock,patch
from fastapi import FastAPI
from fastapi.testclient import TestClient
import billing_api as b

class PilotOffer(unittest.TestCase):
    def setUp(self):
        self.owner=str(uuid.uuid4())
        self.env={"ORB_ASAAS_PILOT_OWNER":self.owner,"ORB_ASAAS_PILOT_CHECKOUT":"APPROVED_INDIVIDUAL_PILOT"}
        app=FastAPI();app.include_router(b.router);self.client=TestClient(app)
    def get(self,actor,developer=False,enabled=True,credentials=True):
        env={**self.env,"ORB_ASAAS_PILOT_CHECKOUT":self.env["ORB_ASAAS_PILOT_CHECKOUT"] if enabled else ""}
        with patch.dict(os.environ,env),patch.object(b,"_verified_identity",AsyncMock(return_value={"id":actor,"developer":developer})),patch.object(b,"_asaas_production_credentials",return_value=("key","token") if credentials else None),patch.object(b,"_billing_rpc",AsyncMock()) as rpc:
            r=self.client.get("/api/billing/premium/asaas/pilot-offer")
            self.assertEqual(r.status_code,200,r.text)
            rpc.assert_not_awaited()
            return r.json()
    def test_owner(self):
        r=self.get(self.owner)
        self.assertTrue(r["pilot"])
        self.assertTrue(r["checkoutEnabled"])
        self.assertEqual(r["amountCents"],697)
        self.assertEqual(r["plan"],"individual")
        self.assertFalse(r["publicSalesEnabled"])
    def test_ordinary_and_developer(self):
        for actor,developer in [(str(uuid.uuid4()),False),(self.owner,True)]:
            r=self.get(actor,developer)
            self.assertFalse(r["pilot"])
            self.assertFalse(r["checkoutEnabled"])
            self.assertIsNone(r["amountCents"])
            self.assertIsNone(r["plan"])
    def test_closed_but_scope_preserved(self):
        for enabled,credentials in [(False,True),(True,False)]:
            r=self.get(self.owner,enabled=enabled,credentials=credentials)
            self.assertTrue(r["pilot"])
            self.assertFalse(r["checkoutEnabled"])
