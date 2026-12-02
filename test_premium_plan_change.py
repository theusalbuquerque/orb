import unittest
from datetime import datetime,timedelta,timezone
from unittest.mock import patch,AsyncMock
import uuid
from fastapi import FastAPI
from fastapi.testclient import TestClient
import billing_api as b

class PlanChange(unittest.TestCase):
    def setUp(self):
        self.start=datetime(2026,12,1,tzinfo=timezone.utc)
        self.end=self.start+timedelta(days=30)
        self.mid=self.start+timedelta(days=15)
    def quote(self,old,new,paid,at=None):
        return b._quote_plan_change(old,new,paid,self.start,self.end,at or self.mid)
    def test_free_duo(self):
        q=self.quote("individual","duo",697)
        self.assertEqual(q["chargeNowCents"],0)
        self.assertEqual(q["nextRenewalCents"],1197)
        self.assertEqual(q["effective"],"after_authorization")
    def test_family(self):
        self.assertEqual(self.quote("individual","family",697)["chargeNowCents"],1100)
        self.assertEqual(self.quote("duo","family",1197)["chargeNowCents"],850)
        self.assertEqual(self.quote("duo","family",697)["chargeNowCents"],1100)
    def test_full_cycle_and_rounding(self):
        self.assertEqual(self.quote("individual","family",697,self.start)["chargeNowCents"],2200)
        q=self.quote("individual","family",697,self.end-timedelta(days=1))
        self.assertEqual(q["chargeNowCents"],73)
    def test_downgrades(self):
        for old,new,paid in (("family","duo",2897),("family","individual",2897),("duo","individual",1197)):
            q=self.quote(old,new,paid)
            self.assertEqual(q["chargeNowCents"],0)
            self.assertEqual(q["effective"],"next_renewal")
    def test_ineligible_and_invalid(self):
        for args in (("individual","duo",0),("individual","individual",697),("unknown","duo",697)):
            with self.assertRaises(ValueError): self.quote(*args)
        with self.assertRaises(ValueError): self.quote("individual","family",697,self.end)
        with self.assertRaises(ValueError):
            b._quote_plan_change("individual","family",8000,self.start,self.start+timedelta(days=365),self.mid)
    def test_mutations_fail_closed(self):
        app=FastAPI();app.include_router(b.router);client=TestClient(app)
        user=str(uuid.uuid4());other=str(uuid.uuid4());sub=str(uuid.uuid4())
        with patch.object(b,"_verified_identity",AsyncMock(return_value={"id":user})) as verify:
            for route,payload in (("invite",{"subscriptionId":sub,"recipientId":other}),
                                  ("respond",{"inviteId":sub,"accept":True}),
                                  ("remove",{"subscriptionId":sub,"memberId":other}),
                                  ("revoke",{"inviteId":sub})):
                r=client.post("/api/billing/premium/group/"+route,json=payload)
                self.assertEqual(r.status_code,409,r.text)
                self.assertEqual(r.json()["detail"]["code"],"PREMIUM_GROUPS_NOT_LIVE")
            self.assertEqual(verify.await_count,4)
            r=client.post("/api/billing/premium/group/invite",json={"subscriptionId":sub,"recipientId":other,"actor":other})
            self.assertEqual(r.status_code,422)
