import os, unittest, uuid
from unittest.mock import AsyncMock, patch
from fastapi import HTTPException
import billing_api as b

class PilotReadinessGuard(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.actor=str(uuid.uuid4())
        self.identity={"id":self.actor,"developer":False}
        self.env={"ORB_ASAAS_PILOT_OWNER":self.actor,"ORB_ASAAS_PILOT_CHECKOUT":"APPROVED_INDIVIDUAL_PILOT"}
        self.hook=dict(status="found",matches=1,enabled=True,interrupted=False,tokenMatches=True,missingEvents=[])
    async def test_approved(self):
        with patch.object(b,"_asaas_production_probe",AsyncMock(return_value="APPROVED")),patch.object(b,"_asaas_production_webhook_configuration",AsyncMock(return_value=self.hook)):
            await b._require_pilot_readiness()
    async def test_account_pending(self):
        with patch.object(b,"_asaas_production_probe",AsyncMock(return_value="PENDING")),patch.object(b,"_asaas_production_webhook_configuration",AsyncMock()) as hook:
            with self.assertRaises(HTTPException): await b._require_pilot_readiness()
            hook.assert_not_awaited()
    async def test_bad_hook_cannot_reserve_checkout(self):
        for change in (dict(matches=2),dict(enabled=False),dict(interrupted=True),dict(tokenMatches=None),dict(tokenMatches=False),dict(missingEvents=["PAYMENT_RECEIVED"]),dict(status="unavailable")):
            with self.subTest(change=change),patch.dict(os.environ,self.env),patch.object(b,"_asaas_production_credentials",return_value=("key","token")),patch.object(b,"_asaas_production_probe",AsyncMock(return_value="APPROVED")),patch.object(b,"_asaas_production_webhook_configuration",AsyncMock(return_value={**self.hook,**change})),patch.object(b,"_asaas_checkout_preflight",AsyncMock()) as pre,patch.object(b,"_billing_rpc",AsyncMock()) as rpc:
                with self.assertRaises(HTTPException) as exc: await b._create_production_checkout(self.identity,None,"individual")
                self.assertEqual(exc.exception.detail["code"],"ASAAS_PILOT_WEBHOOK_REVIEW_REQUIRED")
                pre.assert_not_awaited()
                rpc.assert_not_awaited()
