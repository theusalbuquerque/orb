import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock,patch
from premium_switch_retirement import retire_in_sandbox

class RetirementTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.q=SimpleNamespace(old_contract="old",owner="owner")
        self.j=AsyncMock()
        self.j.read.return_value={"contract":"old","owner":"owner","state":"prepared","revision":0}
        self.j.claim.return_value=True
        self.j.confirm.return_value=True
        self.p=AsyncMock()
        self.p.environment="sandbox"
        self.p.inspect_retirement.return_value={"contract":"old","retired":True,"pendingClear":True}
    async def run_protocol(self,step="retire_old"):
        with patch("premium_switch_retirement.decide_switch",return_value={"step":step,"reason":"fixture"}):
            return await retire_in_sandbox(self.q,None,None,self.j,self.p)
    async def test_success(self):
        self.assertEqual((await self.run_protocol())["state"],"retirement_verified")
        self.j.claim.assert_awaited_once_with(0,"old")
        self.p.retire.assert_awaited_once_with("old")
    async def test_timeout_no_retry(self):
        self.p.retire.side_effect=TimeoutError()
        self.assertEqual((await self.run_protocol())["state"],"retirement_requested")
        self.j.read.return_value["state"]="retirement_requested"
        self.assertEqual((await self.run_protocol())["state"],"retirement_verified")
        self.p.retire.assert_awaited_once()
    async def test_conflict(self):
        self.j.claim.return_value=False
        self.assertEqual((await self.run_protocol())["reason"],"CLAIM_CONFLICT")
        self.p.retire.assert_not_awaited()
    async def test_pending(self):
        self.p.inspect_retirement.return_value["pendingClear"]=False
        self.assertEqual((await self.run_protocol())["state"],"retirement_requested")
        self.j.confirm.assert_not_awaited()
    async def test_production_block(self):
        self.p.environment="production"
        self.assertEqual((await self.run_protocol())["reason"],"SANDBOX_ONLY")
        self.p.retire.assert_not_awaited()
    async def test_guard(self):
        self.assertEqual((await self.run_protocol("await_authorization"))["state"],"blocked")
        self.p.retire.assert_not_awaited()
    async def test_wrong_owner(self):
        self.j.read.return_value["owner"]="other"
        self.assertEqual((await self.run_protocol())["reason"],"JOURNAL_LINK_MISMATCH")
        self.p.retire.assert_not_awaited()
