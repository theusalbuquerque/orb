import unittest, os, asyncio, hashlib, base64
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit
from types import SimpleNamespace
from checkout_choice import Chooser, CheckoutReview, policy
from mp_shared_checkout import CATALOG
A="00000000-0000-0000-0000-000000000042";B="00000000-0000-0000-0000-000000000043";REF="00000000-0000-0000-0000-000000000044"
AUTH="Bearer fake-test-only"
ORIGIN="https://orb-4mrh.onrender.com"
ROUTE=dict(revision=1,individual="asaas",duo="asaas",family="asaas")
SETTINGS=dict(revision=1,individual=["asaas","mercadopago"],duo=["asaas"],family=[])
def identity(actor=A):return dict(id=actor,developer=False,email="test@example.invalid")
def result(actor=A,p="asaas"):
 return dict(userId=actor,checkoutRef=REF,provider=p,planTier="individual",currency="BRL",status="pending",requiresConfirmation=False,amount=6.97,checkoutUrl="https://asaas.com/checkoutSession/show?id=fixture" if p=="asaas" else "https://www.mercadopago.com.br/subscriptions/checkout?preapproval_id=fixture")
class ChoiceTest(unittest.IsolatedAsyncioTestCase):
 async def asyncSetUp(self):
  self.env=patch.dict(os.environ,{"ORB_PAYMENT_CHOOSER":"APPROVED_EXTERNAL_CHOOSER"});self.env.start();self.addCleanup(self.env.stop)
  self.now=0;self.user=identity();self.ctx={"routing":ROUTE,"openIntent":None};self.settings=SETTINGS.copy()
  async def rpc(name,args):
   if name=="orb_checkout_choice_policy":return self.settings
   if name=="orb_checkout_choice_set":return {"revision":args["p_revision"]+1,**{t:args["p_"+t] for t in CATALOG}}
   raise AssertionError(name)
  self.m=SimpleNamespace(enabled=lambda:True,sales=lambda:False,pilot=lambda a,t:a==A and t=="individual",asaas_ready=lambda:True,
    shared_released=lambda:False,context=AsyncMock(side_effect=lambda a:self.ctx),
    checkout=AsyncMock(side_effect=lambda i,a,t,chosen_provider:result(i["id"],chosen_provider)),
    check_owner=lambda i:None if i.get("developer") is True else (_ for _ in ()).throw(CheckoutReview("OWNER_ONLY")))
  self.c=Chooser(management=self.m,rpc=rpc,verify=AsyncMock(side_effect=lambda a:self.user),origin=ORIGIN,clock=lambda:self.now)
 async def start(self):
  v=await self.c.create(self.user,AUTH,"individual")
  self.assertEqual(v["amount"],6.97);self.assertEqual(v["status"],"select_provider");self.assertNotIn("checkoutRef",v)
  u=urlsplit(v["selectionUrl"]);self.assertEqual(u.netloc,"orb-4mrh.onrender.com");self.assertFalse(u.query)
  self.assertNotIn(u.fragment,self.c.sessions);self.assertNotIn(A,v["selectionUrl"]);self.assertNotIn(AUTH,v["selectionUrl"])
  return u.fragment
 async def test_choice_before_provider_call(self):
  t=await self.start()
  self.assertEqual((await self.c.describe(t))["providers"],["asaas","mercadopago"])
  self.m.checkout.assert_not_awaited()
  self.assertEqual((await self.c.choose(t,"mercadopago"))["checkoutUrl"],result(p="mercadopago")["checkoutUrl"])
  with self.assertRaises(CheckoutReview):await self.c.choose(t,"asaas")
  self.m.checkout.assert_awaited_once()
 async def test_public_mp_not_available(self):
  self.user=identity(B);t=await self.start()
  self.assertEqual((await self.c.describe(t))["providers"],["asaas"])
  with self.assertRaises(CheckoutReview):await self.c.choose(t,"mercadopago")
  self.m.checkout.assert_not_called()
 async def test_pinned_pending(self):
  self.ctx={"routing":ROUTE,"openIntent":{"provider":"mercadopago","state":"created","tier":"individual"}}
  t=await self.start();d=await self.c.describe(t)
  self.assertEqual(d["providers"],["mercadopago"]);self.assertTrue(d["locked"])
  with self.assertRaises(CheckoutReview):await self.c.choose(t,"asaas")
  self.m.checkout.assert_not_called()
 async def test_expired_token(self):
  t=await self.start();self.now=301
  with self.assertRaises(CheckoutReview):await self.c.choose(t,"asaas")
  self.m.checkout.assert_not_called()
 async def test_account_fence(self):
  t=await self.start();self.user=identity(B)
  with self.assertRaises(CheckoutReview):await self.c.choose(t,"asaas")
  self.m.checkout.assert_not_called()
 async def test_recheck_policy(self):
  t=await self.start();self.settings={**SETTINGS,"individual":[]}
  with self.assertRaises(CheckoutReview):await self.c.choose(t,"asaas")
  self.m.checkout.assert_not_called()
 async def test_bad_url(self):
  t=await self.start();self.m.checkout.side_effect=None
  self.m.checkout.return_value={**result(),"checkoutUrl":"https://asaas.com.evil.invalid/checkoutSession/show?id=fixture"}
  with self.assertRaises(CheckoutReview):await self.c.choose(t,"asaas")
 async def test_ambiguous_failure_pins(self):
  t=await self.start();self.m.checkout.side_effect=TimeoutError()
  with self.assertRaises(TimeoutError):await self.c.choose(t,"asaas")
  with self.assertRaises(CheckoutReview):await self.c.choose(t,"mercadopago")
 async def test_new_session_revokes_old(self):
  t=await self.start();u=await self.start();self.assertNotEqual(t,u)
  with self.assertRaises(CheckoutReview):await self.c.describe(t)
 async def test_owner_only(self):
  with self.assertRaises(CheckoutReview):await self.c.save(self.user,SETTINGS)
  self.assertEqual((await self.c.save({"developer":True},SETTINGS))["revision"],2)
 async def test_duplicate_policy(self):
  with self.assertRaises(CheckoutReview):policy({**SETTINGS,"individual":["asaas","asaas"]})
 async def test_shared_launch(self):
  with self.assertRaises(CheckoutReview):await self.c.create(self.user,AUTH,"duo")
 async def test_route_headers(self):
  import billing_api as b
  from fastapi import FastAPI
  import httpx
  app=FastAPI();app.include_router(b.router)
  with patch.object(b,"_checkout_chooser",self.c),patch.object(b,"_verified_identity",AsyncMock(return_value=self.user)):
   async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url=ORIGIN) as client:
    page=await client.get("/api/billing/premium/choose")
    self.assertEqual(page.status_code,200)
    script=page.text.split("<script>",1)[1].split("</script>",1)[0]
    digest=base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
    self.assertIn("sha256-"+digest,page.headers["content-security-policy"])
    self.assertEqual(page.headers["cache-control"],"no-store")
    t=await self.start()
    url="/api/billing/premium/choose/details"
    self.assertEqual((await client.post(url,json={"token":t})).status_code,403)
    self.assertEqual((await client.post(url,json={"token":t},headers={"Origin":ORIGIN})).status_code,200)
    self.assertEqual((await client.post(url,json={"token":t,"actor":B},headers={"Origin":ORIGIN})).status_code,422)
    self.m.checkout.assert_not_called()
if __name__=="__main__":unittest.main()
