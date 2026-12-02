create table orb_premium_v2.sandbox_reprice_operation (
 id uuid primary key default gen_random_uuid(),
 owner_id uuid not null references auth.users(id) on delete cascade,
 checkout_id text not null unique,
 contract text not null unique check(contract ~ '^sub_[A-Za-z0-9]+$'),
 customer text not null check(customer ~ '^cus_[A-Za-z0-9]+$'),
 state text not null default 'prepared' check(state in ('prepared','requested','verified')),
 revision bigint not null default 0 check(revision>=0),
 snapshot jsonb,
 updated_at timestamptz not null default now(),
 check((state='prepared' and snapshot is null) or (state<>'prepared' and snapshot is not null))
);
alter table orb_premium_v2.sandbox_reprice_operation enable row level security;
revoke all on orb_premium_v2.sandbox_reprice_operation from public,anon,authenticated,service_role;
grant select,insert,update on orb_premium_v2.sandbox_reprice_operation to service_role;
create function public.orb_sandbox_reprice(p_owner uuid,p_checkout text,p_contract text,p_customer text,p_action text,p_revision bigint default null,p_snapshot jsonb default null)
returns jsonb language plpgsql security invoker set search_path='' as $$
declare r orb_premium_v2.sandbox_reprice_operation%rowtype;
begin
 if not exists(select 1 from orb_premium_v2.sandbox_retirement_checkout where owner_id=p_owner and slot='old' and checkout_id=p_checkout) then raise exception 'FIXTURE_NOT_OWNED' using errcode='22023'; end if;
 if p_action='reserve' then
 insert into orb_premium_v2.sandbox_reprice_operation(owner_id,checkout_id,contract,customer) values(p_owner,p_checkout,p_contract,p_customer) on conflict(checkout_id) do nothing;
 end if;
 select * into r from orb_premium_v2.sandbox_reprice_operation where owner_id=p_owner and checkout_id=p_checkout for update;
 if not found or r.contract is distinct from p_contract or r.customer is distinct from p_customer then raise exception 'FIXTURE_MISMATCH' using errcode='22023'; end if;
 if p_action='claim' then
  if r.state<>'prepared' or r.revision is distinct from p_revision then return jsonb_build_object('won',false); end if;
  if p_snapshot is null or jsonb_typeof(p_snapshot)<>'object' or p_snapshot->>'contract' is distinct from r.contract or p_snapshot->>'customer' is distinct from r.customer or p_snapshot->>'target_cents' is distinct from '1197' or octet_length(p_snapshot::text)>16000 then raise exception 'INVALID_SNAPSHOT' using errcode='22023'; end if;
  update orb_premium_v2.sandbox_reprice_operation set state='requested',revision=revision+1,snapshot=p_snapshot,updated_at=now() where id=r.id returning * into r;
 elsif p_action='confirm' then
  if r.state<>'requested' or r.revision is distinct from p_revision or r.snapshot is distinct from p_snapshot then return jsonb_build_object('won',false); end if;
  update orb_premium_v2.sandbox_reprice_operation set state='verified',revision=revision+1,updated_at=now() where id=r.id returning * into r;
 elsif p_action not in ('read','reserve') then raise exception 'INVALID_ACTION' using errcode='22023';
 end if;
 return jsonb_build_object('operation',r.id,'owner',r.owner_id,'contract',r.contract,'state',r.state,'revision',r.revision,'snapshot',r.snapshot,'won',true);
end $$;
revoke all on function public.orb_sandbox_reprice(uuid,text,text,text,text,bigint,jsonb) from public,anon,authenticated;
grant execute on function public.orb_sandbox_reprice(uuid,text,text,text,text,bigint,jsonb) to service_role;