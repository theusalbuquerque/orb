import asyncio,unittest
from unittest.mock import AsyncMock,patch
from fastapi import HTTPException
import billing_api as b

class LifecycleTests(unittest.TestCase):
    def test_actual_event_id_format(self):
        value=b._asaas_event_identifiers({"id":"evt_abc&9193","event":"PAYMENT_OVERDUE","payment":{"id":"pay_1","subscription":"sub_1"}})
        self.assertEqual(value["p_event_id"],"evt_abc&9193")
        self.assertEqual(b.AsaasReconcileRequest(eventId="evt_abc&9193").eventId,"evt_abc&9193")
        with self.assertRaises(HTTPException):
            b._asaas_event_identifiers({"id":"bad/path","event":"PAYMENT_OVERDUE"})
    def run_event(self,event,obj):
        rpc=AsyncMock(side_effect=[event,{"processed":True}])
        with patch.object(b,"_billing_rpc",rpc),patch.object(b,"_asaas_verified_object",AsyncMock(return_value=obj)):
            result=asyncio.run(b._reconcile_asaas_lifecycle("evt_1"))
        self.assertTrue(result["processed"])
        return rpc.call_args.args[1]
    def test_refund(self):
        fields=self.run_event({"eventType":"PAYMENT_REFUNDED","paymentId":"pay_1","subscriptionId":"sub_1"},{"subscription":"sub_1","status":"REFUNDED"})
        self.assertEqual(fields["p_provider_status"],"REFUNDED")
    def test_overdue_late_event(self):
        fields=self.run_event({"eventType":"PAYMENT_OVERDUE","paymentId":"pay_1","subscriptionId":"sub_1"},{"subscription":"sub_1","status":"RECEIVED"})
        self.assertEqual(fields["p_provider_status"],"RECEIVED")
    def test_cancel_removed(self):
        fields=self.run_event({"eventType":"SUBSCRIPTION_DELETED","subscriptionId":"sub_1"},None)
        self.assertEqual(fields["p_provider_status"],"DELETED")
    def test_stale_or_wrong_event_does_not_write(self):
        for obj in ({"subscription":"other","status":"REFUNDED"},{"subscription":"sub_1","status":"RECEIVED"}):
            rpc=AsyncMock(return_value={"eventType":"PAYMENT_REFUNDED","paymentId":"pay_1","subscriptionId":"sub_1"})
            with patch.object(b,"_billing_rpc",rpc),patch.object(b,"_asaas_verified_object",AsyncMock(return_value=obj)):
                with self.assertRaises(HTTPException): asyncio.run(b._reconcile_asaas_lifecycle("evt_1"))
                self.assertEqual(rpc.await_count,1)
    def test_worker_dispatch_no_activation(self):
        rpc=AsyncMock(return_value=[{"eventId":"evt_1","eventType":"PAYMENT_CONFIRMED"},{"eventId":"evt_2","eventType":"PAYMENT_REFUNDED"}])
        settle=AsyncMock(return_value={"recorded":True,"entitlementGranted":False})
        lifecycle=AsyncMock(return_value={"processed":True})
        with patch.object(b,"_billing_rpc",rpc),patch.object(b,"_reconcile_verified_asaas_payment",settle),patch.object(b,"_reconcile_asaas_lifecycle",lifecycle):
            r=asyncio.run(b._asaas_reconciliation_batch())
        self.assertEqual(r,{"claimed":2,"processed":2})
        self.assertEqual(rpc.await_count,1)
        settle.assert_awaited_once_with("evt_1")
        lifecycle.assert_awaited_once_with("evt_2")
