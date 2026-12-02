import unittest,uuid,asyncio
from datetime import datetime,timezone
from unittest.mock import AsyncMock,patch
import httpx
from fastapi import HTTPException
import billing_api as b

class RecoverySafety(unittest.IsolatedAsyncioTestCase):
    async def test_lost_cancel_response_verified_without_second_delete(self):
        req=httpx.Request("DELETE","https://api.asaas.com/v3/subscriptions/sub_1")
        for state in (None,{"id":"sub_1","deleted":True}):
            client=AsyncMock();client.__aenter__.return_value=client
            client.delete.side_effect=httpx.ReadTimeout("lost response",request=req)
            read=AsyncMock(side_effect=[{"id":"sub_1","status":"ACTIVE"},state])
            with patch.object(b,"_asaas_production_credentials",return_value=("key","token")),patch.object(b,"_asaas_verified_object",read),patch.object(b.httpx,"AsyncClient",return_value=client):
                await b._asaas_remove_recurrence("sub_1")
            client.delete.assert_awaited_once()
            self.assertEqual(read.await_count,2)
    async def test_lost_cancel_response_not_confirmed(self):
        req=httpx.Request("DELETE","https://api.asaas.com/v3/subscriptions/sub_1")
        for state in ({"id":"sub_1","status":"INACTIVE"},HTTPException(503)):
            client=AsyncMock();client.__aenter__.return_value=client
            client.delete.side_effect=httpx.ReadTimeout("lost response",request=req)
            read=AsyncMock(side_effect=[{"id":"sub_1","status":"ACTIVE"},state])
            with patch.object(b,"_asaas_production_credentials",return_value=("key","token")),patch.object(b,"_asaas_verified_object",read),patch.object(b.httpx,"AsyncClient",return_value=client):
                with self.assertRaises(HTTPException) as exc: await b._asaas_remove_recurrence("sub_1")
                self.assertEqual(exc.exception.detail["code"],"ASAAS_CANCELLATION_REVIEW_REQUIRED")
            client.delete.assert_awaited_once()
    async def test_event_failure_does_not_starve_other_event(self):
        batch=[{"eventId":"evt_1","eventType":"PAYMENT_CONFIRMED"},{"eventId":"evt_2","eventType":"PAYMENT_REFUNDED"}]
        with patch.object(b,"_billing_rpc",AsyncMock(return_value=batch)),patch.object(b,"_reconcile_verified_asaas_payment",AsyncMock(side_effect=ValueError("sensitive mock"))),patch.object(b,"_reconcile_asaas_lifecycle",AsyncMock(return_value={"processed":True})) as lifecycle:
            result=await b._asaas_reconciliation_batch()
            self.assertEqual(result,{"claimed":2,"processed":1})
            lifecycle.assert_awaited_once_with("evt_2")
    async def test_worker_cancellation_propagates(self):
        batch=[{"eventId":"evt_1","eventType":"PAYMENT_CONFIRMED"},{"eventId":"evt_2","eventType":"PAYMENT_REFUNDED"}]
        with patch.object(b,"_billing_rpc",AsyncMock(return_value=batch)),patch.object(b,"_reconcile_verified_asaas_payment",AsyncMock(side_effect=asyncio.CancelledError)),patch.object(b,"_reconcile_asaas_lifecycle",AsyncMock()) as lifecycle:
            with self.assertRaises(asyncio.CancelledError): await b._asaas_reconciliation_batch()
            lifecycle.assert_not_awaited()
    async def test_ambiguous_bind_retry_does_not_recreate(self):
        actor=str(uuid.uuid4());intent=str(uuid.uuid4())
        identity={"id":actor,"developer":False}
        first={"id":intent,"created":True,"amountCents":697}
        reserved={"id":intent,"created":False,"amountCents":697,"state":"reserved"}
        rpc=AsyncMock(side_effect=[first,HTTPException(503),reserved])
        client=AsyncMock();client.__aenter__.return_value=client
        client.post.return_value=httpx.Response(200,json={"id":"chk_1"},request=httpx.Request("POST","https://api.asaas.com/v3/checkouts"))
        with patch.object(b,"_asaas_sales_enabled",return_value=True),patch.object(b,"_asaas_production_credentials",return_value=("key","token")),patch.object(b,"_asaas_checkout_preflight",AsyncMock()),patch.object(b,"_billing_rpc",rpc),patch.object(b.httpx,"AsyncClient",return_value=client):
            with self.assertRaises(HTTPException) as exc: await b._create_production_checkout(identity,None,"individual")
            self.assertEqual(exc.exception.detail["code"],"ASAAS_CHECKOUT_LINK_FAILED")
            with self.assertRaises(HTTPException) as exc: await b._create_production_checkout(identity,None,"individual")
            self.assertEqual(exc.exception.detail["code"],"ASAAS_CHECKOUT_REVIEW_REQUIRED")
            client.post.assert_awaited_once()
