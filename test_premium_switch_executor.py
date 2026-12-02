import unittest
from unittest.mock import AsyncMock,patch
from premium_switch_executor import execute_switch_step

class ExecutorTests(unittest.IsolatedAsyncioTestCase):
    async def run_step(self,step,state="prepared",cas=True):
        journal=AsyncMock()
        journal.read.return_value={"state":state,"revision":4}
        journal.compare_and_set.return_value=cas
        with patch("premium_switch_executor.decide_switch",return_value={"step":step,"reason":"fixture","executionEnabled":False}):
            result=await execute_switch_step(None,None,None,journal)
        return result,journal
    async def test_financial_steps_blocked(self):
        for step in ("retire_old","apply_once","complete"):
            result,journal=await self.run_step(step)
            self.assertEqual(result["reason"],"FINANCIAL_EXECUTION_DISABLED")
            self.assertFalse(result["executionEnabled"])
            journal.compare_and_set.assert_awaited_once_with(4,"manual_review")
    async def test_authorization(self):
        result,journal=await self.run_step("await_authorization")
        journal.compare_and_set.assert_awaited_once_with(4,"authorization_review")
    async def test_conflict(self):
        result,_=await self.run_step("retire_old",cas=False)
        self.assertEqual(result["reason"],"JOURNAL_REVISION_CONFLICT")
    async def test_abandoned(self):
        result,journal=await self.run_step("retire_old","abandoned")
        self.assertEqual(result["reason"],"JOURNAL_ABANDONED")
        journal.compare_and_set.assert_not_awaited()
    async def test_manual_review_sticky(self):
        result,journal=await self.run_step("await_authorization","manual_review")
        journal.compare_and_set.assert_not_awaited()
