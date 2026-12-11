import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock
from checkout_switch import Switcher
from mp_shared_checkout import CheckoutReview
from test_checkout_choice import A,REF,ChoiceTest
SID="fixture-switch"
REFERENCE="fixture-ref"
def ctx():
 return dict(id=REF,userId=A,tier="individual",reference=REFERENCE,subscriptionId=SID,amountCents=697,provider="mercadopago",created=False)
def sub(status):
 return dict(id=SID,status=status,external_reference=REFERENCE,reason="Orb Premium Individual",
  auto_recurring={"frequency":1,"frequency_type":"months","transaction_amount":6.97,"currency_id":"BRL"})
class SwitchTests(unittest.IsolatedAsyncioTestCase):
 def setUp(self):
  self.state="pending"
  self.invoices=AsyncMock(return_value=[])
  self.payments=AsyncMock(return_value={"results":[],"paging":{"total":0}})
  async def mp(method,path,payload=None):
   if method=="PUT":
    self.state="cancelled"
    return sub(self.state)
   return sub(self.state)
  async def mp_get(method,path,params):
   if path=="/authorized_payments/search":
    self.assertEqual(params,{"preapproval_id":SID})
    rows=await self.invoices()
    return {"results":rows,"paging":{"total":len(rows)}}
   return await self.payments(method,path,params)
  self.m=SimpleNamespace(runtime=SimpleNamespace(mp_get=AsyncMock(side_effect=mp_get)),owner_of=lambda ref:A if ref==REFERENCE else None,mp=AsyncMock(side_effect=mp))
  self.rpc=AsyncMock(side_effect=lambda name,args:ctx() if name=="orb_mp_v2_switch_context" else True)
  self.s=Switcher(self.m,self.rpc,AsyncMock())
 async def test_cancellation_requires_remote_confirmation_and_empty_charges(self):
  await self.s.close_mp(A,REF)
  self.assertEqual(self.state,"cancelled")
  self.assertEqual(self.invoices.await_count,2)
  self.assertEqual(self.payments.await_count,2)
  self.rpc.assert_awaited_with("orb_mp_v2_finish_unpaid_switch",{"p_actor":A,"p_intent":REF,"p_subscription_id":SID})
 async def test_authorized_contract_not_cancelled(self):
  self.state="authorized"
  with self.assertRaises(CheckoutReview):await self.s.close_mp(A,REF)
  self.assertEqual(self.m.mp.await_count,1)
  self.assertEqual(self.rpc.await_count,1)
 async def test_invoice_blocks_cancel(self):
  self.invoices.return_value=[{"id":"1"}]
  with self.assertRaises(CheckoutReview):await self.s.close_mp(A,REF)
  self.assertEqual(self.m.mp.await_count,1)
  self.assertEqual(self.rpc.await_count,1)
 async def test_payment_blocks_cancel(self):
  self.payments.return_value={"results":[{"id":"2"}],"paging":{"total":1}}
  with self.assertRaises(CheckoutReview):await self.s.close_mp(A,REF)
  self.assertEqual(self.m.mp.await_count,1)
 async def test_late_invoice_blocks_release(self):
  self.invoices.side_effect=[[],[{"id":"1"}]]
  with self.assertRaises(CheckoutReview):await self.s.close_mp(A,REF)
  self.assertEqual(self.state,"cancelled")
  self.assertEqual(self.rpc.await_count,1)
 async def test_not_confirmed_blocks_release(self):
  self.m.mp.side_effect=lambda *a:sub("pending")
  with self.assertRaises(CheckoutReview):await self.s.close_mp(A,REF)
  self.assertEqual(self.rpc.await_count,1)
 async def test_incomplete_search_blocks(self):
  self.payments.return_value={"results":[]}
  with self.assertRaises(CheckoutReview):await self.s.close_mp(A,REF)
  self.assertEqual(self.m.mp.await_count,1)
class ChooserSwitchTests(ChoiceTest):
 async def test_explicit_switch_releases_options(self):
  self.ctx={"routing":self.ctx["routing"],"openIntent":{"provider":"mercadopago","state":"created","tier":"individual","id":REF}}
  async def close(actor,pending):self.ctx["openIntent"]=None
  self.c.switcher=SimpleNamespace(close=AsyncMock(side_effect=close))
  token=await self.start()
  v=await self.c.describe(token)
  self.assertTrue(v["canSwitch"])
  self.assertEqual(v["providers"],["mercadopago"])
  r=await self.c.switch(token)
  self.assertEqual(r["providers"],["asaas","mercadopago"])
  self.m.checkout.assert_not_called()
if __name__=="__main__":unittest.main()
