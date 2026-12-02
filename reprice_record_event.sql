create function public.orb_reprice_record_event(
 p_event_id text,p_intent uuid,p_checkout_id text,p_subscription_id text,p_payment_id text,
 p_amount_cents integer,p_paid_at timestamptz,p_period_start timestamptz,p_period_end timestamptz,p_terms_id uuid
) returns jsonb language plpgsql security invoker set search_path='' as $$
declare e orb_premium_v2.asaas_event_inbox%rowtype; c orb_premium_v2.checkout_intents%rowtype; old orb_premium_v2.payment_receipts%rowtype; terms jsonb;
begin
 if p_event_id is null or p_intent is null or p_subscription_id is null or p_payment_id is null or p_terms_id is null
 or p_amount_cents is null or p_amount_cents<=0 or p_paid_at is null or p_period_start is null or p_period_end is null
 or p_period_end-p_period_start not between interval '27 days' and interval '32 days'
 or p_paid_at>now()+interval '10 minutes' then raise exception 'INVALID_RECEIPT' using errcode='22023'; end if;
 select * into e from orb_premium_v2.asaas_event_inbox where event_id=p_event_id for update;
 if not found or e.event_type not in ('PAYMENT_CONFIRMED','PAYMENT_RECEIVED') or e.provider_payment_id is distinct from p_payment_id
 or (e.provider_subscription_id is not null and e.provider_subscription_id<>p_subscription_id) then raise exception 'EVENT_MISMATCH' using errcode='22023'; end if;
 select * into c from orb_premium_v2.checkout_intents where id=p_intent and environment='production' for update;
 if not found or c.state<>'paid' or c.provider_subscription_id is distinct from p_subscription_id or c.provider_checkout_id is null
 or (p_checkout_id is not null and p_checkout_id<>c.provider_checkout_id)
 or (e.provider_checkout_id is not null and e.provider_checkout_id<>c.provider_checkout_id)
 then raise exception 'RECEIPT_LINK_MISMATCH' using errcode='22023'; end if;
 terms:=public.orb_reprice_renewal_terms(p_subscription_id,p_period_start);
 if terms is null or terms->>'source' is distinct from 'verified_change'
 or terms->>'termsId' is distinct from p_terms_id::text
 or (terms->>'amountCents')::integer is distinct from p_amount_cents
 then raise exception 'REPRICE_TERMS_NOT_VERIFIED' using errcode='22023'; end if;
 select * into old from orb_premium_v2.payment_receipts where environment='production' and provider_payment_id=p_payment_id;
 if found then
   if old.checkout_id<>c.id or old.provider_subscription_id<>p_subscription_id or old.amount_cents<>p_amount_cents
   or old.period_start<>p_period_start or old.period_end<>p_period_end then raise exception 'RECEIPT_CONFLICT' using errcode='22023'; end if;
   update orb_premium_v2.asaas_event_inbox set processed_at=coalesce(processed_at,now()) where event_id=p_event_id;
   return jsonb_build_object('recorded',false,'duplicate',true,'entitlementGranted',false);
 end if;
 if exists(select 1 from orb_premium_v2.payment_receipts x where x.environment='production' and x.checkout_id=c.id
 and tstzrange(x.period_start,x.period_end,'[)') && tstzrange(p_period_start,p_period_end,'[)'))
 then raise exception 'OVERLAPPING_PAID_PERIOD' using errcode='22023'; end if;
 insert into orb_premium_v2.payment_receipts(environment,provider_payment_id,checkout_id,provider_subscription_id,amount_cents,paid_at,period_start,period_end)
 values('production',p_payment_id,c.id,p_subscription_id,p_amount_cents,p_paid_at,p_period_start,p_period_end);
 update orb_premium_v2.asaas_event_inbox set processed_at=coalesce(processed_at,now()) where event_id=p_event_id;
 return jsonb_build_object('recorded',true,'duplicate',false,'entitlementGranted',false);
end $$;
revoke all on function public.orb_reprice_record_event(text,uuid,text,text,text,integer,timestamptz,timestamptz,timestamptz,uuid) from public,anon,authenticated;
grant execute on function public.orb_reprice_record_event(text,uuid,text,text,text,integer,timestamptz,timestamptz,timestamptz,uuid) to service_role;