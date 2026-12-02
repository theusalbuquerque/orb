import unittest
from datetime import date
import httpx
from sandbox_retirement_provider import SandboxRetirementProvider
class ProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_delete_fixture(self):
        calls=[]
        def handler(req):
            calls.append((req.method,req.url.host))
            return httpx.Response(200,json={"id":"sub_test","customer":"cus_test","externalReference":"orb-retirement-fixture-test"})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            p=SandboxRetirementProvider(client,"fake","sub_test","cus_test",date(2027,1,1),"orb-retirement-fixture-test")
            await p.retire("sub_test")
        self.assertEqual(calls,[("GET","api-sandbox.asaas.com"),("DELETE","api-sandbox.asaas.com")])
    async def test_wrong_fixture(self):
        def handler(req):
            self.assertEqual(req.method,"GET")
            return httpx.Response(200,json={"id":"sub_test","customer":"cus_test","externalReference":"existing"})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            p=SandboxRetirementProvider(client,"fake","sub_test","cus_test",date(2027,1,1),"orb-retirement-fixture-test")
            with self.assertRaises(ValueError): await p.retire("sub_test")
    async def test_missing_not_confirmed(self):
        def handler(req):
            if req.url.path.endswith("/payments"):
                return httpx.Response(200,json={"data":[],"hasMore":False})
            return httpx.Response(404)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            p=SandboxRetirementProvider(client,"fake","sub_test","cus_test",date(2027,1,1),"orb-retirement-fixture-test")
            self.assertFalse((await p.inspect_retirement("sub_test"))["retired"])
