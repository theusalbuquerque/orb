import unittest
from datetime import date
from copy import deepcopy
from premium_reprice import prepare_reprice,verify_reprice

class RepriceTest(unittest.TestCase):
    def setUp(self):
        self.sub=dict(id="sub_test",customer="cus_test",status="ACTIVE",cycle="MONTHLY",billingType="CREDIT_CARD",value=11.97,nextDueDate="2027-01-16")
        self.p=dict(id="pay_test",subscription="sub_test",customer="cus_test",billingType="CREDIT_CARD",value=11.97,status="PENDING",dueDate="2026-12-16")
        self.kw=dict(contract="sub_test",customer="cus_test",current="duo",target="family",renewal=date(2026,12,16),now=date(2026,12,2))
    def prepare(self,rows=None):
        return prepare_reprice(self.sub,[self.p] if rows is None else rows,**self.kw)
    def test_sandbox_success(self):
        plan=self.prepare()
        self.assertEqual(plan["payload"],{"value":28.97,"updatePendingPayments":True})
        self.sub["value"]=self.p["value"]=28.97
        self.assertTrue(verify_reprice(plan,self.sub,[self.p])["priceUpdateVerified"])
    def test_no_existing_pending(self):
        self.sub["nextDueDate"]="2026-12-16"
        self.assertFalse(self.prepare([])["payload"]["updatePendingPayments"])
    def test_prior_pending_blocks(self):
        self.p["dueDate"]="2026-12-03"
        with self.assertRaises(ValueError): self.prepare()
    def test_future_paid_blocks(self):
        self.p["status"]="CONFIRMED"
        with self.assertRaises(ValueError): self.prepare()
    def test_wrong_customer_blocks(self):
        self.p["customer"]="cus_other"
        with self.assertRaises(ValueError): self.prepare()
    def test_missing_payment_blocks(self):
        plan=self.prepare()
        self.sub["value"]=28.97
        with self.assertRaises(ValueError): verify_reprice(plan,self.sub,[])
    def test_old_paid_preserved(self):
        paid=dict(self.p,id="paid",dueDate="2026-11-16",status="CONFIRMED",paymentDate="2026-11-16")
        plan=self.prepare([paid,self.p])
        self.sub["value"]=self.p["value"]=28.97
        self.assertTrue(verify_reprice(plan,self.sub,[paid,self.p])["priceUpdateVerified"])
        paid["value"]=28.97
        with self.assertRaises(ValueError): verify_reprice(plan,self.sub,[paid,self.p])
    def test_downgrade(self):
        self.kw["target"]="individual"
        self.assertEqual(self.prepare()["payload"]["value"],6.97)
    def test_capture_during_update_blocks(self):
        plan=self.prepare()
        self.sub["value"]=self.p["value"]=28.97
        self.p["status"]="CONFIRMED"
        with self.assertRaises(ValueError): verify_reprice(plan,self.sub,[self.p])
