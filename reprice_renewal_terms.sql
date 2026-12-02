create table orb_premium_v2.reprice_terms (
 id uuid primary key default gen_random_uuid(),
 quote_id uuid not null unique,
 subscription_id uuid not null references orb_premium_v2.subscriptions(id) on delete cascade,
 owner_user_id uuid not null references auth.users(id) on delete cascade,
 provider_subscription_id text not null,
 from_plan text not null references orb_premium_v2.plans(id),
 to_plan text not null references orb_premium_v2.plans(id),
 effective_at timestamptz not null,
 previous_cents integer not null check(previous_cents>0),
 renewal_cents integer not null check(renewal_cents>0),
 retained_members uuid[] not null,
 state text not null default 'prepared' check(state in ('prepared','requested','verified','review','abandoned')),
 created_at timestamptz not null default now(),
 check(from_plan<>to_plan),
 unique(provider_subscription_id,effective_at)
);
alter table orb_premium_v2.reprice_terms enable row level security;
revoke all on orb_premium_v2.reprice_terms from public,anon,authenticated,service_role;
grant select on orb_premium_v2.reprice_terms to service_role;
create function public.orb_reprice_renewal_terms(p_contract text,p_period_start timestamptz)
returns jsonb language plpgsql stable security invoker set search_path='' as $$
declare t orb_premium_v2.reprice_terms%rowtype; c orb_premium_v2.checkout_intents%rowtype;
begin
 select * into c from orb_premium_v2.checkout_intents where environment='production' and provider_subscription_id=p_contract and state='paid';
 if not found then return null; end if;
 select * into t from orb_premium_v2.reprice_terms where provider_subscription_id=p_contract and effective_at<=p_period_start and state<>'abandoned' order by effective_at desc limit 1;
 if not found then return jsonb_build_object('source','original','planId',c.plan_id,'amountCents',c.amount_cents,'executionEnabled',false); end if;
 if t.state<>'verified' or t.owner_user_id<>c.owner_user_id or not exists(select 1 from orb_premium_v2.subscriptions s join orb_premium_v2.members m on m.subscription_id=s.id and m.slot=1 where s.id=t.subscription_id and s.provider='asaas' and s.provider_subscription_id=p_contract and m.user_id=t.owner_user_id) then
 return jsonb_build_object('source','review','executionEnabled',false); end if;
 if not exists(select 1 from orb_premium_v2.plans p where p.id=t.to_plan and p.price_cents=t.renewal_cents) then return jsonb_build_object('source','review','executionEnabled',false); end if;
 return jsonb_build_object('source','verified_change','termsId',t.id,'planId',t.to_plan,'amountCents',t.renewal_cents,'effectiveAt',t.effective_at,'executionEnabled',false);
end $$;
revoke all on function public.orb_reprice_renewal_terms(text,timestamptz) from public,anon,authenticated;
grant execute on function public.orb_reprice_renewal_terms(text,timestamptz) to service_role;