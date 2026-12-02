"""Restricted adapter for the persistent Supabase switch journal."""
import uuid

class JournalUnavailable(RuntimeError):
    pass

class SwitchJournal:
    def __init__(self,rpc,actor,quote_id):
        self.rpc=rpc
        self.actor=str(uuid.UUID(str(actor)))
        self.quote_id=str(uuid.UUID(str(quote_id)))
        self._id=None

    async def _call(self,action,revision=None):
        fields={"p_actor":self.actor,"p_quote":self.quote_id,"p_action":action}
        if revision is not None:
            fields["p_revision"]=revision
        value=await self.rpc("orb_switch_journal_draft",fields)
        if (not isinstance(value,dict) or value.get("executionEnabled") is not False
            or value.get("state") not in ("prepared","authorization_review","manual_review","abandoned")
            or type(value.get("revision")) is not int or value["revision"]<0):
            raise JournalUnavailable("Invalid journal response")
        try:
            jid=str(uuid.UUID(value["id"]))
        except (ValueError,TypeError,KeyError,AttributeError):
            raise JournalUnavailable("Invalid journal identity") from None
        if self._id is not None and self._id!=jid:
            raise JournalUnavailable("Journal identity changed")
        self._id=jid
        return value

    async def read(self):
        return await self._call("read")

    async def compare_and_set(self,revision,target):
        if type(revision) is not int or revision<0:
            raise JournalUnavailable("Invalid revision")
        action={"authorization_review":"review_authorization","manual_review":"review"}.get(target)
        if action is None:
            raise JournalUnavailable("Financial transition disabled")
        # An ambiguous response is not retried; the next run must read again.
        value=await self._call(action,revision)
        return value["state"]==target and value["revision"]==revision+1
