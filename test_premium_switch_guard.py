import unittest
from dataclasses import replace
from datetime import datetime, timezone, timedelta
from premium_switch_guard import SwitchQuote, SwitchEvidence, decide_switch

class SwitchGuardTest(unittest.TestCase):
    def setUp(self):
        self.start=datetime(2026,12,1,tzinfo=timezone.utc)
        self.end=self.start+timedelta(days=30)
        self.now=self.start+timedelta(days=16)
        self.q=SwitchQuote("owner","group","asaas","old","receipt","duo","family",1197,793,2897,
            self.start,self.end,self.now,self.now+timedelta(minutes=10),self.now)
        self.e=SwitchEvidence("owner","group","asaas","old","receipt","duo",1197,self.start,self.end,
            members=("owner","guest"),old_receipt_valid=True,old_recurrence_active=True,
            new_owner="owner",new_contract="new",new_amount_cents=2897,new_first_due=self.end,
            new_authorization_verified=True,new_recurrence_active=True,new_no_early_capture=True,
            proration_owner="owner",proration_receipt="proration",proration_cents=793,
            proration_confirmed=True,proration_unused=True)
    def decision(self,q=None,e=None,now=None):
        r=decide_switch(q or self.q,e or self.e,now or self.now)
        self.assertIs(r["executionEnabled"],False)
        return r["step"],r["reason"]
    def retired(self):
        return replace(self.e,old_recurrence_active=False,old_recurrence_retired=True,old_pending_clear=True)
    def test_full_upgrade(self):
        self.assertEqual(self.decision()[0],"retire_old")
        self.assertEqual(self.decision(e=self.retired())[0],"apply_once")
        self.assertEqual(self.decision(e=replace(self.retired(),switch_applied=True))[0],"complete")
    def test_pending_is_not_authorization(self):
        self.assertEqual(self.decision(e=replace(self.e,new_authorization_verified=False))[0],"await_authorization")
    def test_mismatched_due(self):
        self.assertEqual(self.decision(e=replace(self.e,new_first_due=self.end-timedelta(days=17)))[1],"BILLING_DATE_MISMATCH")
    def test_owner_and_receipt_mismatch(self):
        for field,value in [("owner","other"),("group","other"),("old_receipt","other"),("old_contract","other"),("paid_cents",697)]:
            with self.subTest(field=field):
                self.assertEqual(self.decision(e=replace(self.e,**{field:value}))[1],"OLD_SNAPSHOT_CHANGED")
    def test_refund(self):
        self.assertEqual(self.decision(e=replace(self.e,old_receipt_valid=False))[1],"OLD_RECEIPT_NOT_VERIFIED")
    def test_new_owner_and_contract(self):
        for field,value in [("new_owner","other"),("new_contract","old"),("new_amount_cents",1197)]:
            self.assertEqual(self.decision(e=replace(self.e,**{field:value}))[1],"NEW_CONTRACT_MISMATCH")
    def test_proration_replay_wrong_amount_pending(self):
        for field,value in [("proration_unused",False),("proration_cents",792),("proration_confirmed",False),("proration_receipt","receipt"),("proration_owner","other")]:
            self.assertEqual(self.decision(e=replace(self.e,**{field:value}))[0],"await_proration")
    def test_unverified_retirement(self):
        self.assertEqual(self.decision(e=replace(self.e,old_recurrence_active=False))[1],"OLD_RETIREMENT_UNKNOWN")
        self.assertEqual(self.decision(e=replace(self.retired(),old_pending_clear=False))[1],"OLD_PENDING_CHARGES_UNVERIFIED")
    def test_retired_authorization_lost(self):
        self.assertEqual(self.decision(e=replace(self.retired(),new_authorization_verified=False))[0],"review")
    def test_quote_tamper(self):
        self.assertEqual(self.decision(q=replace(self.q,charge_cents=1))[1],"QUOTE_PRICE_MISMATCH")
    def test_quote_expired_at_acceptance(self):
        self.assertEqual(self.decision(q=replace(self.q,accepted_at=self.q.expires_at+timedelta(seconds=1)))[1],"INVALID_QUOTE")
    def test_recovery_after_accepted_quote_expires(self):
        self.assertEqual(self.decision(now=self.now+timedelta(hours=1))[0],"retire_old")
    def test_individual_to_duo_free(self):
        q=replace(self.q,current="individual",target="duo",paid_cents=697,charge_cents=0,renewal_cents=1197)
        e=replace(self.e,current="individual",paid_cents=697,members=("owner",),new_amount_cents=1197,
            proration_receipt=None,proration_confirmed=False,proration_cents=None)
        self.assertEqual(self.decision(q,e)[0],"retire_old")
        self.assertEqual(self.decision(q,replace(e,proration_receipt="extra"))[1],"UNEXPECTED_PRORATION")
    def test_downgrade_preserves_members(self):
        q=replace(self.q,current="family",target="duo",paid_cents=2897,charge_cents=0,renewal_cents=1197,retained=("owner","guest"))
        e=replace(self.retired(),current="family",paid_cents=2897,members=("owner","guest","guest2"),new_amount_cents=1197,
            proration_receipt=None,proration_confirmed=False,proration_cents=None)
        self.assertEqual(self.decision(q,e)[0],"await_renewal")
        self.assertEqual(self.decision(q,e,self.end)[1],"NEW_RENEWAL_NOT_PAID")
        self.assertEqual(self.decision(q,replace(e,new_renewal_paid=True),self.end)[0],"apply_once")
        self.assertEqual(self.decision(replace(q,retained=("guest",)),e)[1],"RETAINED_MEMBERS_INVALID")
    def test_no_cutover_after_expiry_without_paid_renewal(self):
        self.assertEqual(self.decision(e=self.retired(),now=self.end)[1],"NEW_RENEWAL_NOT_PAID")
    def test_no_unbound_restart_after_retirement(self):
        self.assertEqual(self.decision(e=replace(self.retired(),new_contract=None))[0],"review")
    def test_conflicting_old_state(self):
        self.assertEqual(self.decision(e=replace(self.e,old_recurrence_retired=True))[1],"OLD_RECURRENCE_CONFLICT")
