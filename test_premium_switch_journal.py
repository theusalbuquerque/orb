import unittest,uuid
from unittest.mock import AsyncMock
from premium_switch_journal import SwitchJournal,JournalUnavailable
from premium_switch_executor import execute_switch_step
from unittest.mock import patch

class AdapterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.actor=str(uuid.uuid4());self.quote=str(uuid.uuid4())
        self.value={"id":str(uuid.uuid4()),"state":"prepared","revision":0,"executionEnabled":False}
        self.rpc=AsyncMock(return_value=self.value)
        self.j=SwitchJournal(self.rpc,self.actor,self.quote)
    async def test_read(self):
        self.assertEqual(await self.j.read(),self.value)
        self.rpc.assert_awaited_once_with("orb_switch_journal_draft",{"p_actor":self.actor,"p_quote":self.quote,"p_action":"read"})
    async def test_executor_adapter(self):
        self.rpc.side_effect=[self.value,{**self.value,"state":"manual_review","revision":1}]
        with patch("premium_switch_executor.decide_switch",return_value={"step":"retire_old","executionEnabled":False}):
            r=await execute_switch_step(None,None,None,self.j)
        self.assertEqual(r["reason"],"FINANCIAL_EXECUTION_DISABLED")
        self.rpc.assert_awaited_with("orb_switch_journal_draft",{"p_actor":self.actor,"p_quote":self.quote,"p_action":"review","p_revision":0})
    async def test_identity_change(self):
        await self.j.read()
        self.rpc.return_value={**self.value,"id":str(uuid.uuid4())}
        with self.assertRaises(JournalUnavailable): await self.j.read()
    async def test_no_financial_action(self):
        with self.assertRaises(JournalUnavailable): await self.j.compare_and_set(0,"retirement_requested")
        self.rpc.assert_not_awaited()
    async def test_ambiguous_response(self):
        self.rpc.side_effect=TimeoutError()
        with self.assertRaises(TimeoutError): await self.j.compare_and_set(0,"manual_review")
        self.rpc.assert_awaited_once()
