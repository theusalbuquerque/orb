import unittest,uuid
from datetime import datetime,timezone,timedelta
from unittest.mock import AsyncMock,patch
from fastapi import FastAPI
from fastapi.testclient import TestClient
import billing_api as b

class GroupLifecycle(unittest.TestCase):
    def setUp(self):
        app=FastAPI();app.include_router(b.router);self.client=TestClient(app)
        self.actor=str(uuid.uuid4());self.group=str(uuid.uuid4());self.other=str(uuid.uuid4())
        self.identity={"id":self.actor,"developer":False}
        self.snapshot={"group":{"id":self.group,"role":"owner","status":"active"}}
        self.route="/api/billing/premium/group/"
    def test_leave_not_live(self):
        with patch.object(b,"_verified_identity",AsyncMock(return_value=self.identity)),patch.object(b,"_group_mutations_enabled",return_value=False),patch.object(b.httpx,"AsyncClient") as http:
            r=self.client.post(self.route+"leave",json={"subscriptionId":self.group})
            self.assertEqual(r.status_code,409);http.assert_not_called()
    def test_leave_never_accepts_other_member(self):
        r=self.client.post(self.route+"leave",json={"subscriptionId":self.group,"memberId":self.other})
        self.assertEqual(r.status_code,422)
    def test_leave_actor_only(self):
        with patch.object(b,"_group_mutation",AsyncMock(return_value={"userId":self.actor,"result":True})) as mutate:
            r=self.client.post(self.route+"leave",json={"subscriptionId":self.group})
            self.assertEqual(r.status_code,200)
            mutate.assert_awaited_once_with(None,"leave",{"p_subscription":self.group})
    def test_history_owner_scope(self):
        for group in (None,{"id":self.group,"role":"member","status":"active"},{"id":self.other,"role":"owner","status":"active"}):
            with patch.object(b,"_verified_identity",AsyncMock(return_value=self.identity)),patch.object(b,"_group_snapshot_for_actor",AsyncMock(return_value={"group":group})),patch.object(b,"_billing_rpc",AsyncMock()) as rpc:
                r=self.client.get(self.route+"expired-invites/"+self.group)
                self.assertEqual(r.status_code,403);rpc.assert_not_awaited()
    def test_history_sanitized(self):
        row={"id":str(uuid.uuid4()),"userId":self.other,"expiresAt":(datetime.now(timezone.utc)-timedelta(days=1)).isoformat(),"secret":"not exposed"}
        with patch.object(b,"_verified_identity",AsyncMock(return_value=self.identity)),patch.object(b,"_group_snapshot_for_actor",AsyncMock(return_value=self.snapshot)),patch.object(b,"_billing_rpc",AsyncMock(return_value=[row])) as rpc:
            r=self.client.get(self.route+"expired-invites/"+self.group)
            self.assertEqual(r.status_code,200,r.text)
            self.assertEqual(set(r.json()["items"][0]),{"id","userId","expiresAt"})
            self.assertFalse(r.json()["managementEnabled"])
            rpc.assert_awaited_once_with("orb_premium_v2_expired_invites",{"p_actor":self.actor,"p_subscription":self.group})
    def test_invalid_history(self):
        with patch.object(b,"_verified_identity",AsyncMock(return_value=self.identity)),patch.object(b,"_group_snapshot_for_actor",AsyncMock(return_value=self.snapshot)),patch.object(b,"_billing_rpc",AsyncMock(return_value=[{}])):
            self.assertEqual(self.client.get(self.route+"expired-invites/"+self.group).status_code,503)
