import unittest,uuid
from unittest.mock import AsyncMock
from sandbox_retirement_adapter import SandboxRetirementJournal
class JournalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.owner=str(uuid.uuid4());self.op=str(uuid.uuid4())
        self.row={"id":self.op,"owner":self.owner,"contract":"sub_test","state":"prepared","revision":0}
        self.rpc=AsyncMock(return_value=self.row)
        self.j=SandboxRetirementJournal(self.rpc,self.owner,self.op)
    async def test_read(self):
        self.assertEqual(await self.j.read(),self.row)
    async def test_claim(self):
        self.rpc.return_value={**self.row,"state":"retirement_requested","revision":1}
        self.assertTrue(await self.j.claim(0,"sub_test"))
    async def test_conflict(self):
        self.rpc.return_value=None
        self.assertFalse(await self.j.claim(0,"sub_test"))
    async def test_wrong_owner(self):
        self.row["owner"]=str(uuid.uuid4())
        with self.assertRaises(RuntimeError): await self.j.read()
    async def test_confirm(self):
        self.rpc.return_value={**self.row,"state":"retirement_verified","revision":2}
        self.assertTrue(await self.j.confirm("sub_test"))
