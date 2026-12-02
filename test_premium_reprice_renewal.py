import unittest
from unittest.mock import AsyncMock
from premium_reprice_renewal import inspect_renewal_terms

class RenewalTermsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.payment=dict(subscription="sub_test",customer="cus_test",billingType="CREDIT_CARD",status="CONFIRMED",value=28.97,dueDate="2027-01-16",checkoutSession="checkout_test")
        self.sub=dict(id="sub_test",customer="cus_test",billingType="CREDIT_CARD",cycle="MONTHLY",value=28.97)
        self.intent=dict(subscriptionId="sub_test",checkoutId="checkout_test",planId="duo",amountCents=1197)
        self.terms=dict(source="verified_change",planId="family",amountCents=2897,termsId="test_terms",effectiveAt="2027-01-16T03:00:00+00:00",executionEnabled=False)
        self.rpc=AsyncMock(return_value=self.terms)
    async def inspect(self):
        return await inspect_renewal_terms(self.rpc,self.payment,self.sub,self.intent)
    async def test_verified_change(self):
        out=await self.inspect()
        self.assertEqual(out["planId"],"family")
        self.assertFalse(out["executionEnabled"])
        self.rpc.assert_awaited_once_with("orb_reprice_renewal_terms",{"p_contract":"sub_test","p_period_start":"2027-01-16T00:00:00-03:00"})
    async def test_original_historical(self):
        self.payment["value"]=11.97
        self.rpc.return_value=dict(source="original",planId="duo",amountCents=1197,executionEnabled=False)
        self.assertEqual((await self.inspect())["amountCents"],1197)
    async def test_unconfirmed_change(self):
        self.terms["source"]="review"
        with self.assertRaises(ValueError): await self.inspect()
    async def test_wrong_amount(self):
        self.payment["value"]=11.97
        with self.assertRaises(ValueError): await self.inspect()
    async def test_wrong_checkout(self):
        self.payment["checkoutSession"]="another"
        with self.assertRaises(ValueError): await self.inspect()
        self.rpc.assert_not_awaited()
    async def test_refund(self):
        self.payment["status"]="REFUNDED"
        with self.assertRaises(ValueError): await self.inspect()
        self.rpc.assert_not_awaited()
    async def test_future_terms(self):
        self.terms["effectiveAt"]="2027-02-16T03:00:00+00:00"
        with self.assertRaises(ValueError): await self.inspect()
    async def test_original_due_date(self):
        self.payment["originalDueDate"]="2027-01-16"
        self.payment["dueDate"]="2027-01-20"
        await self.inspect()
        self.rpc.assert_awaited_once_with("orb_reprice_renewal_terms",{"p_contract":"sub_test","p_period_start":"2027-01-16T00:00:00-03:00"})
