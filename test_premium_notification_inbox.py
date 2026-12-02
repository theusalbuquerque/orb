import unittest,uuid
from unittest.mock import AsyncMock,patch
from fastapi import FastAPI
from fastapi.testclient import TestClient
import billing_api as b

class NotificationsInboxTests(unittest.TestCase):
    def setUp(self):
        self.actor=str(uuid.uuid4())
        self.event=str(uuid.uuid4())
        app=FastAPI();app.include_router(b.router)
        self.client=TestClient(app)
        self.identity={"id":self.actor,"developer":False}
    def test_account_scoped_inbox(self):
        data={"items":[{"id":self.event,"type":"premium_invite","actionable":True}],"unreadCount":1}
        with patch.object(b,"_verified_identity",AsyncMock(return_value=self.identity)),patch.object(b,"_billing_rpc",AsyncMock(return_value=data)) as rpc:
            r=self.client.get("/api/billing/premium/group/notifications?limit=5")
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(r.json()["userId"],self.actor)
        self.assertFalse(r.json()["managementEnabled"])
        rpc.assert_awaited_once_with("orb_premium_v2_notifications",{"p_actor":self.actor,"p_limit":5})
    def test_read_account_scope_and_dedup(self):
        with patch.object(b,"_verified_identity",AsyncMock(return_value=self.identity)),patch.object(b,"_billing_rpc",AsyncMock(return_value=1)) as rpc:
            r=self.client.post("/api/billing/premium/group/notifications/read",json={"ids":[self.event,self.event]})
        self.assertEqual(r.status_code,200,r.text)
        rpc.assert_awaited_once_with("orb_premium_v2_notifications_read",{"p_actor":self.actor,"p_ids":[self.event]})
    def test_invalid_input_rejected(self):
        for payload in ({"ids":[]},{"ids":["invalid"]},{"ids":[self.event],"actor":str(uuid.uuid4())}):
            r=self.client.post("/api/billing/premium/group/notifications/read",json=payload)
            self.assertEqual(r.status_code,422)
        self.assertEqual(self.client.get("/api/billing/premium/group/notifications?limit=101").status_code,422)
    def test_invalid_backend_response_fails_closed(self):
        with patch.object(b,"_verified_identity",AsyncMock(return_value=self.identity)),patch.object(b,"_billing_rpc",AsyncMock(return_value={"items":[],"unreadCount":-1})):
            r=self.client.get("/api/billing/premium/group/notifications")
        self.assertEqual(r.status_code,503)
