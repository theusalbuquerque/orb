import unittest,uuid
from datetime import date
from copy import deepcopy
from unittest.mock import AsyncMock,patch
from fastapi import FastAPI
from fastapi.testclient import TestClient
import billing_api as b
from premium_reprice_flow import advance
from premium_reprice import PRICES

class FlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.actor=str(uuid.uuid4());self.operation=str(uuid.uuid4())
        self.row=dict(operation=self.operation,owner=self.actor,contract="sub_test",current="duo",target="family",renewal="2026-12-16T03:00:00+00:00",
          receipt="pay_old",paidCents=1197,chargeCents=793,renewalCents=2897,prorationState="none",prorationPayment=None,
          prorationCheckout=None,prorationCustomer=None,upgradeApplied=False,state="prepared",revision=0,snapshot=None,executionEnabled=False)
        self.sub=dict(id="sub_test",customer="cus_test",status="ACTIVE",cycle="MONTHLY",billingType="CREDIT_CARD",value=11.97,nextDueDate="2027-01-16")
        self.old=dict(id="pay_old",subscription="sub_test",customer="cus_test",billingType="CREDIT_CARD",value=11.97,status="CONFIRMED",dueDate="2026-11-16",paymentDate="2026-11-16")
        self.pending=dict(self.old,id="pay_next",status="PENDING",dueDate="2026-12-16",paymentDate=None)
        self.proration=dict(id="pay_delta",customer="cus_test",checkoutSession="checkout_delta",billingType="CREDIT_CARD",value=7.93,status="CONFIRMED")
        self.provider=AsyncMock()
        self.provider.read.side_effect=lambda c:deepcopy((self.sub,[self.old,self.pending]))
        self.provider.payment.side_effect=lambda p:deepcopy(self.old if p=="pay_old" else self.proration)
        self.provider.create_proration.return_value="checkout_delta"
        self.ambiguous=False
        async def update(c,payload):
            self.sub["value"]=self.pending["value"]=payload["value"]
            if self.ambiguous: raise TimeoutError()
        self.provider.update.side_effect=update
        self.rpc=AsyncMock(side_effect=self.call)
    async def call(self,name,args):
        a=args.get("p_action")
        if name=="orb_reprice_dispatch":
            if a=="claim":
                self.assertEqual(self.row["state"],"prepared")
                self.row.update(state="requested",revision=1,snapshot=deepcopy(args["p_snapshot"]))
            elif a=="confirm":
                self.assertEqual(self.row["state"],"requested")
                self.assertEqual(args["p_snapshot"],self.row["snapshot"])
                self.row.update(state="verified",revision=2)
            return {**deepcopy(self.row),"won":True}
        if name=="orb_reprice_proration":
            won=False
            if a=="claim" and self.row["prorationState"]=="none":
                self.row.update(prorationState="requested",prorationCustomer=args["p_customer"]);won=True
            if a=="bind": self.row.update(prorationState="bound",prorationCheckout=args["p_checkout"])
            return dict(id=self.operation,state=self.row["prorationState"],chargeCents=self.row["chargeCents"],checkoutId=self.row["prorationCheckout"],won=won,executionEnabled=False)
        if name=="orb_reprice_apply_upgrade":
            self.row["upgradeApplied"]=True
            return dict(applied=True,planId=self.row["target"])
        raise AssertionError(name)
    async def run_step(self,enabled=True):
        return await advance(self.actor,self.operation,self.rpc,self.provider,date(2026,12,2),enabled=enabled)
    def paid(self):
        self.row.update(prorationState="verified",prorationPayment="pay_delta",prorationCheckout="checkout_delta",prorationCustomer="cus_test")
    async def test_full_proportional(self):
        self.assertEqual((await self.run_step())["state"],"awaiting_payment")
        self.assertEqual((await self.run_step())["state"],"awaiting_payment")
        self.provider.create_proration.assert_awaited_once()
        self.provider.update.assert_not_awaited()
        self.paid()
        self.assertEqual((await self.run_step())["state"],"completed")
        self.assertEqual((await self.run_step())["state"],"completed")
        self.provider.update.assert_awaited_once()
    async def test_timeout_no_retry(self):
        self.paid();self.ambiguous=True
        self.assertEqual((await self.run_step())["state"],"requested")
        self.assertEqual((await self.run_step())["state"],"completed")
        self.provider.update.assert_awaited_once()
    async def test_checkout_timeout(self):
        self.provider.create_proration.side_effect=TimeoutError()
        with self.assertRaises(TimeoutError): await self.run_step()
        self.assertEqual((await self.run_step())["state"],"review")
        self.provider.create_proration.assert_awaited_once()
    async def test_refunded_proration(self):
        self.paid();self.proration["status"]="REFUNDED"
        with self.assertRaises(ValueError): await self.run_step()
        self.provider.update.assert_not_awaited()
    async def test_invoice_changes_after_claim(self):
        self.paid()
        original=self.call
        async def changed(name,args):
            result=await original(name,args)
            if name=="orb_reprice_dispatch" and args.get("p_action")=="claim":
                self.pending["status"]="CONFIRMED"
                self.pending["paymentDate"]="2026-12-02"
            return result
        self.rpc.side_effect=changed
        with self.assertRaises(ValueError): await self.run_step()
        self.provider.update.assert_not_awaited()
        self.assertEqual(self.row["state"],"requested")
    async def test_proration_reversed_after_claim(self):
        self.paid()
        original=self.call
        async def changed(name,args):
            result=await original(name,args)
            if name=="orb_reprice_dispatch" and args.get("p_action")=="claim":
                self.proration["status"]="REFUNDED"
            return result
        self.rpc.side_effect=changed
        with self.assertRaises(ValueError): await self.run_step()
        self.provider.update.assert_not_awaited()
    async def test_free_duo_upgrade_cannot_charge(self):
        self.row.update(current="individual",target="duo",renewalCents=1197,chargeCents=100)
        with self.assertRaises(ValueError): await self.run_step()
        self.provider.create_proration.assert_not_awaited()
    async def test_downgrade_cannot_charge(self):
        self.row.update(current="family",target="duo",renewalCents=1197,chargeCents=100)
        with self.assertRaises(ValueError): await self.run_step()
        self.provider.create_proration.assert_not_awaited()
    async def test_charge_cannot_exceed_full_difference(self):
        self.row["chargeCents"]=1701
        with self.assertRaises(ValueError): await self.run_step()
        self.provider.create_proration.assert_not_awaited()
    async def test_gate(self):
        self.assertEqual((await self.run_step(False))["state"],"blocked")
        self.rpc.assert_not_awaited()
    async def test_all_six_transitions(self):
        for current in PRICES:
            for target in PRICES:
                if current==target:continue
                self.setUp()
                charge=793 if target=="family" else 0
                self.row.update(current=current,target=target,paidCents=PRICES[current],renewalCents=PRICES[target],chargeCents=charge)
                self.sub["value"]=self.old["value"]=self.pending["value"]=PRICES[current]/100
                if charge:self.paid()
                expected="completed" if PRICES[target]>PRICES[current] else "scheduled"
                self.assertEqual((await self.run_step())["state"],expected)
                self.provider.update.assert_awaited_once()
                self.assertEqual(self.old["value"],PRICES[current]/100)

class GateTests(unittest.TestCase):
    def test_routes_blocked(self):
        app=FastAPI();app.include_router(b.router);client=TestClient(app)
        with patch.object(b,"_verified_identity",AsyncMock(return_value={"id":str(uuid.uuid4()),"developer":False})),patch.object(b,"_billing_rpc",AsyncMock()) as rpc:
            for path in ("/premium/plan-change/reprice/"+str(uuid.uuid4())+"/accept","/premium/plan-change/operation/"+str(uuid.uuid4())+"/advance"):
                r=client.post("/api/billing"+path)
                self.assertEqual(r.status_code,503,r.text)
            rpc.assert_not_awaited()
