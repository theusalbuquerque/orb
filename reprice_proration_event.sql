create function public.orb_reprice_proration_context(p_checkout text)
returns jsonb language plpgsql stable security invoker set search_path='' as $$
declare t orb_premium_v2.reprice_terms%rowtype;
begin
 select * into t from orb_premium_v2.reprice_terms where proration_checkout_id=p_checkout and accepted_at is not null and proration_state in ('bound','verified');
 if not found then return null; end if;
 return jsonb_build_object('id',t.id,'owner',t.owner_user_id,'customer',t.proration_customer,'amountCents',t.charge_cents,'checkoutId',t.proration_checkout_id);
end $$;
revoke all on function public.orb_reprice_proration_context(text) from public,anon,authenticated;
grant execute on function public.orb_reprice_proration_context(text) to service_role;
create function public.orb_reprice_record_proration_event(p_event_id text,p_id uuid,p_checkout text,p_payment text,p_customer text,p_amount integer)
returns jsonb language plpgsql security invoker set search_path='' as $$
declare e orb_premium_v2.asaas_event_inbox%rowtype; t orb_premium_v2.reprice_terms%rowtype; result jsonb;
begin
 select * into e from orb_premium_v2.asaas_event_inbox where event_id=p_event_id for update;
 if not found or e.event_type not in ('PAYMENT_CONFIRMED','PAYMENT_RECEIVED') or e.provider_payment_id is distinct from p_payment or e.provider_subscription_id is not null or (e.provider_checkout_id is not null and e.provider_checkout_id is distinct from p_checkout) then raise exception 'PRORATION_EVENT_MISMATCH' using errcode='22023'; end if;
 select * into t from orb_premium_v2.reprice_terms where id=p_id and proration_checkout_id=p_checkout;
 if not found or t.proration_customer is distinct from p_customer or t.charge_cents is distinct from p_amount or t.accepted_at is null then raise exception 'PRORATION_TERMS_MISMATCH' using errcode='22023'; end if;
 if t.proration_state='verified' and t.proration_payment_id=p_payment then
   update orb_premium_v2.asaas_event_inbox set processed_at=coalesce(processed_at,now()) where event_id=p_event_id;
   return jsonb_build_object('recorded',false,'duplicate',true,'entitlementGranted',false);
 end if;
 result:=public.orb_reprice_proration(t.owner_user_id,t.id,'verify',p_checkout,p_payment,p_customer,p_amount);
 if result->>'state' is distinct from 'verified' then raise exception 'PRORATION_NOT_VERIFIED' using errcode='22023'; end if;
 update orb_premium_v2.asaas_event_inbox set processed_at=coalesce(processed_at,now()) where event_id=p_event_id;
 return jsonb_build_object('recorded',true,'duplicate',false,'entitlementGranted',false);
end $$;
revoke all on function public.orb_reprice_record_proration_event(text,uuid,text,text,text,integer) from public,anon,authenticated;
grant execute on function public.orb_reprice_record_proration_event(text,uuid,text,text,text,integer) to service_role;