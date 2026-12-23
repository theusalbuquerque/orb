"""Transient card processing. No card, token or upstream error is persisted."""
from datetime import datetime, timedelta, timezone
from ipaddress import ip_address
import re
import httpx

class PaymentError(Exception):
    pass

def check(ok, reason="INVALID_CARD_DATA"):
    if not ok:
        raise PaymentError(reason)

def client_ip(request):
    # Render terminates HTTPS at its edge. Reject incomplete or ambiguous metadata.
    values=request.headers.getlist("cf-connecting-ip")
    check(len(values)==1, "CLIENT_IP_UNAVAILABLE")
    try:
        ip=ip_address(values[0])
    except ValueError:
        raise PaymentError("CLIENT_IP_UNAVAILABLE") from None
    check(ip.is_global and not ip.is_multicast,"CLIENT_IP_UNAVAILABLE")
    return str(ip)

def fields(data):
    check(isinstance(data,dict))
    def read(name,pattern):
        raw=data.get(name)
        check(isinstance(raw,str) and re.fullmatch(pattern,raw.strip()))
        return raw.strip()
    card=dict(holderName=read("holderName",r"[^<>\r\n]{3,80}"),number=read("number","[0-9]{13,19}"),
        expiryMonth=read("expiryMonth","0[1-9]|1[0-2]"),expiryYear=read("expiryYear","20[0-9]{2}"),
        ccv=read("ccv","[0-9]{3,4}"))
    today=datetime.now(timezone(timedelta(hours=-3)))
    check((int(card["expiryYear"]),int(card["expiryMonth"])) >= (today.year,today.month))
    owner=dict(name=card["holderName"],email=read("email",r"[^@\s]{1,64}@[^@\s]{1,180}"),
        cpfCnpj=read("cpfCnpj","[0-9]{11}|[0-9]{14}"),postalCode=read("postalCode","[0-9]{8}"),
        addressNumber=read("addressNumber",r"[A-Za-z0-9 /-]{1,12}"),phone=read("phone","[0-9]{10,11}"))
    return card,owner

async def subscribe(*,sandbox,key,details,ip,cents,tier,reference,reserve,transport=None):
    check(tier in ("individual","duo","family") and type(cents) is int and cents>0)
    check(bool(key),"PROVIDER_DISABLED")
    card,owner=fields(details)
    root="https://api-sandbox.asaas.com/v3/" if sandbox else "https://api.asaas.com/v3/"
    async with httpx.AsyncClient(base_url=root,headers={"access_token":key,"User-Agent":"OrbMusic/2.0"},
            timeout=httpx.Timeout(70,connect=8),follow_redirects=False,transport=transport) as client:
        async def post(path,payload,reason):
            try:
                response=await client.post(path,json=payload)
                if sandbox and response.status_code not in (200,201):
                    import logging
                    try:
                        code=response.json()["errors"][0]["code"]
                        if not re.fullmatch("[a-zA-Z_]{1,60}",code): code="other"
                    except Exception:
                        code="unknown"
                    logging.warning("OrbTokenSandbox upstream=%s code=%s",response.status_code,code)
                check(response.status_code in (200,201),reason)
                result=response.json()
                check(isinstance(result,dict),reason)
                return result
            except (httpx.HTTPError,ValueError):
                raise PaymentError(reason) from None
        customer=(await post("customers",{"name":owner["name"],"cpfCnpj":owner["cpfCnpj"],"externalReference":reference,
            "notificationDisabled":True},"CUSTOMER_REJECTED")).get("id")
        check(isinstance(customer,str) and re.fullmatch("cus_[A-Za-z0-9_-]{1,100}",customer),"CUSTOMER_REJECTED")
        result=await post("creditCard/tokenizeCreditCard",dict(customer=customer,creditCard=card,
            creditCardHolderInfo=owner,remoteIp=ip),"TOKENIZATION_FAILED")
        token=result.get("creditCardToken")
        check(isinstance(token,str) and 8<=len(token)<=512,"TOKENIZATION_FAILED")
        del result,card,owner,details
        # Commit a single reservation before the first potentially billable request.
        intent=await reserve()
        due=datetime.now(timezone(timedelta(hours=-3))).date().isoformat()
        error="SUBSCRIPTION_REVIEW_REQUIRED"
        sub=await post("subscriptions",dict(customer=customer,creditCardToken=token,
            remoteIp=ip,billingType="CREDIT_CARD",cycle="MONTHLY",value=cents/100,
            nextDueDate=due,description="Orb Premium "+tier,externalReference=intent),error)
        sid=sub.get("id")
        check(isinstance(sid,str) and re.fullmatch("sub_[a-zA-Z0-9_-]{1,100}",sid)
            and sub.get("customer")==customer and sub.get("externalReference")==intent
            and sub.get("cycle")=="MONTHLY" and sub.get("billingType")=="CREDIT_CARD"
            and sub.get("value")==cents/100 and sub.get("status")=="ACTIVE",error)
        return sid
