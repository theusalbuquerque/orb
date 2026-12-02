import unittest
from unittest.mock import AsyncMock,patch
import httpx
import billing_api as b
class ReadinessTests(unittest.IsolatedAsyncioTestCase):
    async def test_non_developer(self):
        with patch.object(b,"_verified_identity",AsyncMock(return_value={"developer":False})):
            with self.assertRaises(b.HTTPException) as e:
                await b.sandbox_retirement_readiness("Bearer fake")
            self.assertEqual(e.exception.status_code,403)
    async def test_read_only(self):
        client=AsyncMock()
        client.get.return_value=httpx.Response(200,json={"data":[]},request=httpx.Request("GET","https://api-sandbox.asaas.com/v3/subscriptions"))
        ctx=AsyncMock()
        ctx.__aenter__.return_value=client
        with patch.object(b,"_verified_identity",AsyncMock(return_value={"developer":True,"id":"00000000-0000-4000-8000-000000000001"})),patch.object(b,"_asaas_sandbox_ready",return_value=True),patch.object(b.httpx,"AsyncClient",return_value=ctx),patch.object(b,"_retirement_fixture_status",AsyncMock(return_value={"evidence":"missing_checkout"})):
            result=await b.sandbox_retirement_readiness("Bearer fake")
        self.assertTrue(result["providerReachable"])
        self.assertFalse(result["executionEnabled"])
        client.post.assert_not_awaited()
        client.delete.assert_not_awaited()
