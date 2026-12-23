import unittest, httpx,json
from orb_token import subscribe,PaymentError

class CheckoutTest(unittest.IsolatedAsyncioTestCase):
 async def run_flow(self,tier,cents,fault=None):
    events=[]
    async def reserve():
        events.append("reserve")
        if fault=="duplicate":raise PaymentError("duplicate")
        return "intent"
    def respond(r):
        path=r.url.path.split("/")[-1]
        events.append(path)
        self.assertEqual(r.url.host,"api-sandbox.asaas.com")
        data=json.loads(r.content)
        if path=="customers":
            self.assertNotIn("number",data)
            return httpx.Response(200,json={"id":"cus_1"})
        self.assertEqual(data["customer"],"cus_1")
        if path=="tokenizeCreditCard":
            self.assertEqual(data["creditCard"]["ccv"],"123")
            if fault=="declined": return httpx.Response(400,json={"errors":[{"code":"invalid_card"}]})
            return httpx.Response(200,json={"creditCardToken":"test_value"})
        self.assertEqual(path,"subscriptions")
        self.assertEqual(data["creditCardToken"],"test_value")
        self.assertEqual(data["value"],cents/100)
        self.assertNotIn("creditCard",data)
        self.assertNotIn("ccv",str(data))
        if fault=="timeout": raise httpx.ReadTimeout("test")
        return httpx.Response(200,json={**data,"status":"ACTIVE","id":"sub_test","customer":"cus_bad" if fault=="mismatch" else "cus_1"})
    async def run():
        return await subscribe(sandbox=True,key="test",ip="192.0.2.1",tier=tier,cents=cents,
            reference="test",reserve=reserve,transport=httpx.MockTransport(respond),details={
            "number":"4539656048392220","ccv":"123","expiryMonth":"12","expiryYear":"2032",
            "holderName":"Teste Orb Sandbox","email":"orb-test@example.com","cpfCnpj":"24971563792",
            "postalCode":"89223005","addressNumber":"10","phone":"4738011234"})
    if fault:
        with self.assertRaises(PaymentError):
            await run()
        self.assertEqual(events.count("subscriptions"),int(fault in ("timeout","mismatch")))
    else:
        self.assertEqual(await run(),"sub_test")
        self.assertEqual(events,["customers","tokenizeCreditCard","reserve","subscriptions"])
 async def test_individual(self):await self.run_flow("individual",697)
 async def test_duo(self):await self.run_flow("duo",1197)
 async def test_family(self):await self.run_flow("family",2897)
 async def test_declined(self):await self.run_flow("individual",697,"declined")
 async def test_duplicate(self):await self.run_flow("individual",697,"duplicate")
 async def test_timeout(self):await self.run_flow("individual",697,"timeout")
 async def test_mismatch(self):await self.run_flow("individual",697,"mismatch")
