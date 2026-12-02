import os,unittest,uuid
from unittest.mock import AsyncMock,patch
from fastapi import HTTPException
import billing_api as b

class ProductionPilot(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.actor=str(uuid.uuid4())
        self.identity={"id":self.actor,"developer":False}
        self.env={"ORB_ASAAS_PILOT_OWNER":self.actor,"ORB_ASAAS_PILOT_CHECKOUT":"APPROVED_INDIVIDUAL_PILOT"}
    def test_exact_scope(self):
        with patch.dict(os.environ,self.env):
            self.assertTrue(b._asaas_pilot_checkout_enabled(self.identity,"individual"))
            self.assertFalse(b._asaas_pilot_checkout_enabled(self.identity,"duo"))
            self.assertFalse(b._asaas_pilot_checkout_enabled({**self.identity,"developer":True},"individual"))
            self.assertFalse(b._asaas_pilot_checkout_enabled({**self.identity,"id":str(uuid.uuid4())},"individual"))
            self.assertFalse(b._asaas_sales_enabled())
            self.assertFalse(b._reprice_execution_enabled())
    def test_disabled_checkout_preserves_scope(self):
        with patch.dict(os.environ,{**self.env,"ORB_ASAAS_PILOT_CHECKOUT":""}):
            self.assertTrue(b._asaas_pilot_identity(self.identity))
            self.assertFalse(b._asaas_pilot_checkout_enabled(self.identity,"individual"))
        with patch.dict(os.environ,{"ORB_ASAAS_PILOT_OWNER":"invalid","ORB_ASAAS_PILOT_CHECKOUT":"APPROVED_INDIVIDUAL_PILOT"}):
            self.assertIsNone(b._asaas_pilot_owner())
    async def test_other_account_cannot_checkout(self):
        with patch.dict(os.environ,self.env),patch.object(b,"_billing_rpc",AsyncMock()) as rpc:
            with self.assertRaises(HTTPException): await b._create_production_checkout({"id":str(uuid.uuid4()),"developer":False},None,"individual")
            with self.assertRaises(HTTPException): await b._create_production_checkout(self.identity,None,"family")
            rpc.assert_not_awaited()
    async def test_pilot_activation_batch_scoped(self):
        with patch.dict(os.environ,self.env),patch.object(b,"_billing_rpc",AsyncMock(return_value=[])) as rpc:
            r=await b._asaas_activation_batch()
            self.assertTrue(r["enabled"])
            rpc.assert_awaited_once_with("orb_premium_v2_claim_pilot_activation",{"p_limit":1,"p_actor":self.actor})
    async def test_wrong_receipt_rejected_before_lookup(self):
        with patch.dict(os.environ,self.env),patch.object(b,"_asaas_activation_identity",AsyncMock()) as auth:
            for row in ({"ownerId":str(uuid.uuid4()),"planId":"individual","amountCents":697},{"ownerId":self.actor,"planId":"duo","amountCents":1197},{"ownerId":self.actor,"planId":"individual","amountCents":1197}):
                with self.assertRaises(HTTPException): await b._asaas_activate_claim(row)
            auth.assert_not_awaited()
    async def test_legacy_checkout_blocked_for_pilot(self):
        with patch.dict(os.environ,self.env),patch.object(b,"_verified_courtesy_entitlement",AsyncMock()) as courtesy:
            with self.assertRaises(HTTPException) as exc: await b._checkout_for_identity(None,self.identity,None)
            self.assertEqual(exc.exception.detail["code"],"USE_ASAAS_CHECKOUT")
            courtesy.assert_not_awaited()
