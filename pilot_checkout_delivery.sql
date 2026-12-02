create or replace function public.orb_premium_v2_pilot_checkout_delivery(p_actor uuid,p_intent uuid,p_checkout_id text)
returns boolean language sql stable security invoker set search_path='' as $$
 select exists (
   select 1 from orb_premium_v2.checkout_intents c
   join orb_premium_v2.asaas_event_inbox e on e.provider_checkout_id=c.provider_checkout_id
   where c.id=p_intent and c.owner_user_id=p_actor
     and c.environment='production' and c.plan_id='individual' and c.amount_cents=697
     and c.state='created' and c.provider_checkout_id=p_checkout_id
     and c.created_at<=now() and c.created_at>now()-interval '55 minutes'
     and e.event_type='CHECKOUT_CREATED' and e.received_at>=c.created_at
     and (e.checkout_ref is null or e.checkout_ref=c.id::text)
     and e.provider_payment_id is null and e.provider_subscription_id is null
 );
$$;
revoke all on function public.orb_premium_v2_pilot_checkout_delivery(uuid,uuid,text) from public,anon,authenticated;
grant execute on function public.orb_premium_v2_pilot_checkout_delivery(uuid,uuid,text) to service_role;