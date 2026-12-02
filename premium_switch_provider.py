"""Read-only provider evidence for recurrence replacement.
A pending payment or active subscription is never proof of authorization.
"""
class ProviderReview(RuntimeError):
    pass

async def inspect_asaas_contract(read_object, contract_id, expected_customer, expected_cents):
    if not all(isinstance(v,str) and v for v in (contract_id,expected_customer)):
        raise ProviderReview("INVALID_CONTRACT_LINK")
    if type(expected_cents) is not int or expected_cents<=0:
        raise ProviderReview("INVALID_AMOUNT")
    obj=await read_object("subscriptions",contract_id,allow_missing=True)
    if obj is None:
        return {"status":"missing","authorizationVerified":False,"retirementVerified":False}
    if not isinstance(obj,dict) or obj.get("id")!=contract_id or obj.get("customer")!=expected_customer:
        raise ProviderReview("CONTRACT_LINK_MISMATCH")
    from decimal import Decimal,InvalidOperation
    try:
        amount=Decimal(str(obj.get("value")))*100
        if not amount.is_finite() or amount!=expected_cents:
            raise ProviderReview("CONTRACT_AMOUNT_MISMATCH")
    except (InvalidOperation,ValueError):
        raise ProviderReview("CONTRACT_AMOUNT_MISMATCH") from None
    if obj.get("cycle")!="MONTHLY" or obj.get("billingType")!="CREDIT_CARD":
        raise ProviderReview("CONTRACT_TERMS_MISMATCH")
    deleted=obj.get("deleted") is True
    return {"status":"deleted" if deleted else "active" if obj.get("status")=="ACTIVE" else "review",
            "nextDueDate":obj.get("nextDueDate"),"authorizationVerified":False,
            "retirementVerified":deleted,"pendingChargesVerified":False}
