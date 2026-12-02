import asyncio,unittest,uuid
from unittest.mock import AsyncMock,patch
from fastapi import HTTPException
import billing_api as b

class InvitationGuards(unittest.TestCase):
    def setUp(self):
        self.owner=str(uuid.uuid4())
        self.other=str(uuid.uuid4())
        self.group=str(uuid.uuid4())
        self.invite=str(uuid.uuid4())
        self.fields={"p_subscription":self.group,"p_recipient":self.other}
        self.paid={"userId":self.owner,"role":"owner","subscriptionId":self.group,"tier":"duo","status":"active"}
        self.identity={"id":self.other,"email":"test@example.invalid","developer":False}
        self.snapshot={"hasMembership":False,"hasCourtesy":False,"legacyLinks":[],"openIntent":None}
    def test_disabled_in_production(self):
        self.assertFalse(b._group_mutations_enabled())
    def test_owner_verified_before_recipient_lookup(self):
        with patch.object(b,"_billing_rpc",AsyncMock(return_value=None)),patch.object(b,"_asaas_activation_identity",AsyncMock()) as lookup:
            with self.assertRaises(HTTPException) as ctx: asyncio.run(b._group_check_invite(self.owner,self.fields))
            self.assertEqual(ctx.exception.status_code,403)
            lookup.assert_not_awaited()
    def test_eligible_invitation(self):
        with patch.object(b,"_billing_rpc",AsyncMock(side_effect=[self.paid,self.snapshot])),patch.object(b,"_asaas_activation_identity",AsyncMock(return_value=self.identity)),patch.object(b,"_asaas_assert_no_legacy_contract",AsyncMock()) as legacy:
            asyncio.run(b._group_check_invite(self.owner,self.fields))
            legacy.assert_awaited_once_with(self.identity,self.snapshot)
    def test_pending_checkout_and_existing_membership(self):
        for change in ({"openIntent":{"id":"x"}},{"hasMembership":True},{"hasCourtesy":True}):
            with self.subTest(change=change),patch.object(b,"_billing_rpc",AsyncMock(return_value={**self.snapshot,**change})),patch.object(b,"_asaas_assert_no_legacy_contract",AsyncMock()) as legacy:
                with self.assertRaises(HTTPException) as ctx: asyncio.run(b._group_candidate_eligible(self.identity))
                self.assertEqual(ctx.exception.detail["code"],"RECIPIENT_UNAVAILABLE")
                legacy.assert_not_awaited()
    def test_legacy_conflict_redacted(self):
        with patch.object(b,"_billing_rpc",AsyncMock(return_value=self.snapshot)),patch.object(b,"_asaas_assert_no_legacy_contract",AsyncMock(side_effect=HTTPException(409,detail={"code":"LEGACY_CONTRACT_REVIEW_REQUIRED"}))):
            with self.assertRaises(HTTPException) as ctx: asyncio.run(b._group_candidate_eligible(self.identity))
            self.assertEqual(ctx.exception.detail["code"],"RECIPIENT_UNAVAILABLE")
    def test_accept_only_recipient(self):
        fields={"p_invite":self.invite,"p_accept":True}
        with patch.object(b,"_billing_rpc",AsyncMock(return_value=None)),patch.object(b,"_group_candidate_eligible",AsyncMock()) as eligible:
            with self.assertRaises(HTTPException) as ctx: asyncio.run(b._group_check_accept(self.identity,fields))
            self.assertEqual(ctx.exception.status_code,403)
            eligible.assert_not_awaited()
    def test_acceptance_and_replay(self):
        fields={"p_invite":self.invite,"p_accept":True}
        for status in ("pending","accepted","declined"):
            with self.subTest(status=status),patch.object(b,"_billing_rpc",AsyncMock(return_value={"id":self.invite,"status":status})),patch.object(b,"_group_candidate_eligible",AsyncMock()) as eligible:
                asyncio.run(b._group_check_accept(self.identity,fields))
                self.assertEqual(eligible.await_count,int(status=="pending"))
