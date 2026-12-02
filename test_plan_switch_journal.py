import unittest,uuid
from unittest.mock import patch,AsyncMock
from fastapi import FastAPI
from fastapi.testclient import TestClient
import billing_api as b

class JournalTests(unittest.TestCase):
    def setUp(self):
        app=FastAPI();app.include_router(b.router)
        self.client=TestClient(app)
        self.actor=str(uuid.uuid4());self.quote=str(uuid.uuid4())
        self.path="/api/billing/premium/plan-change/journal/"+self.quote
        self.value={"id":str(uuid.uuid4()),"state":"prepared","revision":0,"executionEnabled":False}
        self.auth=patch.object(b,"_verified_identity",AsyncMock(return_value={"id":self.actor,"developer":False}))
        self.auth.start();self.addCleanup(self.auth.stop)
    def test_prepare_and_read(self):
        with patch.object(b,"_billing_rpc",AsyncMock(return_value=self.value)) as rpc:
            for method,action in [(self.client.post,"prepare"),(self.client.get,"read")]:
                r=method(self.path);self.assertEqual(r.status_code,200,r.text)
                self.assertFalse(r.json()["executionEnabled"])
                rpc.assert_awaited_with("orb_switch_journal_draft",{"p_actor":self.actor,"p_quote":self.quote,"p_action":action})
    def test_missing(self):
        with patch.object(b,"_billing_rpc",AsyncMock(return_value=None)):
            self.assertEqual(self.client.get(self.path).status_code,404)
    def test_fail_closed(self):
        for change in [{"executionEnabled":True},{"state":"applied"},{"revision":-1},{"id":"bad"}]:
            with patch.object(b,"_billing_rpc",AsyncMock(return_value={**self.value,**change})):
                self.assertEqual(self.client.post(self.path).status_code,503)
    def test_developer(self):
        with patch.object(b,"_verified_identity",AsyncMock(return_value={"id":self.actor,"developer":True})),patch.object(b,"_billing_rpc",AsyncMock()) as rpc:
            self.assertEqual(self.client.post(self.path).status_code,409)
            rpc.assert_not_awaited()
