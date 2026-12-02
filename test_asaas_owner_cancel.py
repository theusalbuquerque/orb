import asyncio,unittest,uuid
from unittest.mock import AsyncMock,patch
from fastapi import HTTPException
import httpx
import billing_api as b

class OwnerCancellation(unittest.TestCase):
    def setUp(self):
        self.actor=str(uuid.uuid4())
        self.group=str(uuid.uuid4())
        self.identity={"id":self.actor,"developer":False}
        self.ctx={"groupId":self.group,"role":"owner","providerId":"sub_1","status":"active"}
    def test_owner_keeps_paid_benefits(self):
        rpc=AsyncMock(side_effect=[self.ctx,{"cancelled":True,"groupId":self.group}])
        remove=AsyncMock()
        with patch.object(b,"_billing_rpc",rpc),patch.object(b,"_asaas_remove_recurrence",remove),patch.object(b,"_verified_shared_entitlement",AsyncMock(return_value={"userId":self.actor,"premium":True,"premiumExpiresAt":"2027-01-01T00:00:00Z","billingActive":False})):
            r=asyncio.run(b._cancel_asaas_for_identity(self.identity))
        self.assertTrue(r["premium"])
        self.assertEqual(r["status"],"canceled")
        self.assertFalse(r["billingActive"])
        self.assertIsNone(r["nextRenewalAt"])
        remove.assert_awaited_once_with("sub_1")
        self.assertEqual(rpc.call_args.args[0],"orb_premium_v2_confirm_cancel")
    def test_member_cannot_cancel(self):
        rpc=AsyncMock(return_value={**self.ctx,"role":"member","providerId":None})
        with patch.object(b,"_billing_rpc",rpc),patch.object(b,"_asaas_remove_recurrence",AsyncMock()) as remove:
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(b._cancel_asaas_for_identity(self.identity))
            self.assertEqual(ctx.exception.status_code,403)
            remove.assert_not_awaited()
    def test_provider_failure_does_not_commit(self):
        rpc=AsyncMock(return_value=self.ctx)
        with patch.object(b,"_billing_rpc",rpc),patch.object(b,"_asaas_remove_recurrence",AsyncMock(side_effect=HTTPException(503))):
            with self.assertRaises(HTTPException): asyncio.run(b._cancel_asaas_for_identity(self.identity))
        self.assertEqual(rpc.await_count,1)
    def test_missing_group_keeps_legacy_route(self):
        with patch.object(b,"_billing_rpc",AsyncMock(return_value=None)),patch.object(b,"_asaas_remove_recurrence",AsyncMock()) as remove:
            self.assertIsNone(asyncio.run(b._cancel_asaas_for_identity(self.identity)))
            remove.assert_not_awaited()
    def test_provider_removal_verified(self):
        mock=AsyncMock();mock.__aenter__.return_value=mock
        mock.delete.return_value=httpx.Response(200,json={"deleted":True},request=httpx.Request("DELETE","https://api.asaas.com/v3/subscriptions/sub_1"))
        with patch.object(b,"_asaas_production_credentials",return_value=("test-key","test-token")),patch.object(b,"_asaas_verified_object",AsyncMock(side_effect=[{"id":"sub_1","status":"ACTIVE"},None])),patch.object(b.httpx,"AsyncClient",return_value=mock):
            asyncio.run(b._asaas_remove_recurrence("sub_1"))
        self.assertEqual(mock.delete.await_count,1)
        self.assertEqual(mock.delete.call_args.args[0],"https://api.asaas.com/v3/subscriptions/sub_1")
    def test_inactive_not_permanent_cancel(self):
        mock=AsyncMock();mock.__aenter__.return_value=mock
        mock.delete.return_value=httpx.Response(200,json={},request=httpx.Request("DELETE","https://api.asaas.com/v3/subscriptions/sub_1"))
        with patch.object(b,"_asaas_production_credentials",return_value=("test-key","test-token")),patch.object(b,"_asaas_verified_object",AsyncMock(return_value={"id":"sub_1","status":"INACTIVE"})),patch.object(b.httpx,"AsyncClient",return_value=mock):
            with self.assertRaises(HTTPException): asyncio.run(b._asaas_remove_recurrence("sub_1"))
        self.assertEqual(mock.delete.await_count,1)
