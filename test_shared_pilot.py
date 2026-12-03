import os,uuid,unittest
from unittest.mock import AsyncMock,patch
from fastapi import HTTPException
import billing_api as b

class SharedPilotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.individual=str(uuid.uuid4()); self.duo=str(uuid.uuid4()); self.family=str(uuid.uuid4()); self.member=str(uuid.uuid4())
        self.group=str(uuid.uuid4()); self.invite=str(uuid.uuid4())
        self.env={"ORB_ASAAS_PILOT_OWNER":self.individual,"ORB_ASAAS_PILOT_CHECKOUT":"APPROVED_INDIVIDUAL_PILOT",
          "ORB_ASAAS_DUO_PILOT_OWNER":self.duo,"ORB_ASAAS_DUO_PILOT_CHECKOUT":"APPROVED_DUO_PILOT",
          "ORB_ASAAS_FAMILY_PILOT_OWNER":self.family,"ORB_ASAAS_FAMILY_PILOT_CHECKOUT":"APPROVED_FAMILY_PILOT"}
        self.snapshot={"group":{"tier":"duo","id":self.group,"role":"member","members":[{"userId":self.duo,"slot":1},{"userId":self.member,"slot":2}]},"invites":[]}
    def identity(self,actor):
        return {"id":actor,"developer":False}
    def test_separate_scope_and_no_reprice(self):
        with patch.dict(os.environ,self.env,clear=True):
            for owner,tier in ((self.individual,"individual"),(self.duo,"duo"),(self.family,"family")):
                for requested in ("individual","duo","family"):
                    self.assertEqual(b._asaas_pilot_checkout_enabled(self.identity(owner),requested),requested==tier)
            self.assertFalse(b._asaas_pilot_checkout_enabled(self.identity(self.member),"duo"))
            self.assertFalse(b._reprice_execution_enabled())
            self.assertFalse(b._asaas_sales_enabled())
    def test_close_checkout_preserve_paid_scope(self):
        with patch.dict(os.environ,{**self.env,"ORB_ASAAS_DUO_PILOT_CHECKOUT":""},clear=True):
            self.assertTrue(b._asaas_pilot_identity(self.identity(self.duo)))
            self.assertFalse(b._asaas_pilot_checkout_enabled(self.identity(self.duo),"duo"))
    def test_duplicate_does_not_replace_individual(self):
        with patch.dict(os.environ,{**self.env,"ORB_ASAAS_DUO_PILOT_OWNER":self.individual},clear=True):
            self.assertEqual(b._asaas_pilot_plan(self.individual),"individual")
            self.assertFalse(b._asaas_pilot_checkout_enabled(self.identity(self.individual),"duo"))
    async def test_lease_uses_individual_then_exact_shared_owner(self):
        with patch.dict(os.environ,self.env,clear=True),patch.object(b,"_billing_rpc",AsyncMock(side_effect=[[],[],[]])) as rpc:
            result=await b._asaas_activation_batch()
            self.assertEqual(result["claimed"],0)
            self.assertEqual(rpc.await_args_list[0].args,("orb_premium_v2_claim_pilot_activation",{"p_limit":1,"p_actor":self.individual}))
            self.assertEqual(rpc.await_args_list[1].args,("orb_premium_v2_claim_scoped_activation",{"p_limit":1,"p_actor":self.duo,"p_tier":"duo"}))
            self.assertEqual(rpc.await_args_list[2].args,("orb_premium_v2_claim_scoped_activation",{"p_limit":1,"p_actor":self.family,"p_tier":"family"}))
    async def test_wrong_receipt_never_activates(self):
        with patch.dict(os.environ,self.env,clear=True),patch.object(b,"_asaas_activation_identity",AsyncMock()) as auth:
            for owner,tier,cents in ((self.individual,"duo",1197),(self.duo,"family",2897),(self.duo,"duo",697),(self.member,"duo",1197)):
                with self.assertRaises(HTTPException):
                    await b._asaas_activate_claim({"ownerId":owner,"planId":tier,"amountCents":cents})
            auth.assert_not_awaited()
    async def test_member_scope_and_foreign_group(self):
        with patch.dict(os.environ,self.env,clear=True),patch.object(b,"_billing_rpc",AsyncMock(return_value=self.snapshot)):
            self.assertTrue(await b._pilot_group_member(self.identity(self.member)))
            self.assertFalse(await b._pilot_group_member(self.identity(str(uuid.uuid4()))))
            self.assertTrue(await b._pilot_group_action(self.identity(self.member),"leave",{"p_subscription":self.group}))
            self.assertFalse(await b._pilot_group_action(self.identity(self.member),"leave",{"p_subscription":str(uuid.uuid4())}))
    async def test_invite_scope(self):
        snap={"group":None,"invites":[{"id":self.invite,"tier":"duo","inviterId":self.duo}]}
        with patch.dict(os.environ,self.env,clear=True),patch.object(b,"_billing_rpc",AsyncMock(return_value=snap)):
            self.assertTrue(await b._pilot_group_action(self.identity(self.member),"respond",{"p_invite":self.invite,"p_accept":True}))
            self.assertFalse(await b._pilot_group_action(self.identity(self.member),"respond",{"p_invite":str(uuid.uuid4()),"p_accept":True}))
            self.assertFalse(await b._pilot_group_action(self.identity(self.member),"invite",{"p_subscription":self.group}))
