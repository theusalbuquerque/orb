create table orb_premium_v2.sandbox_retirement_checkout (
 owner_id uuid not null references auth.users(id),
 slot text not null check(slot in ('old','new')),
 ref uuid not null unique default gen_random_uuid(),
 checkout_id text unique,
 created_at timestamptz not null default now(),
 primary key(owner_id,slot)
);
alter table orb_premium_v2.sandbox_retirement_checkout enable row level security;
revoke all on orb_premium_v2.sandbox_retirement_checkout from public,anon,authenticated,service_role;
grant select,insert,update on orb_premium_v2.sandbox_retirement_checkout to service_role;
create function public.orb_retirement_checkout(p_owner uuid,p_slot text,p_action text,p_ref uuid default null,p_checkout text default null)
returns jsonb language plpgsql security invoker set search_path='' as $$
declare r orb_premium_v2.sandbox_retirement_checkout%rowtype; won boolean:=false;
begin
if p_slot not in ('old','new') then raise exception 'INVALID_SLOT'; end if;
if p_action='reserve' then
 insert into orb_premium_v2.sandbox_retirement_checkout(owner_id,slot) values(p_owner,p_slot) on conflict(owner_id,slot) do nothing returning * into r;
 won:=found;
elsif p_action='bind' then
 if p_checkout is null or length(p_checkout)<1 then raise exception 'INVALID_CHECKOUT'; end if;
 update orb_premium_v2.sandbox_retirement_checkout set checkout_id=p_checkout where owner_id=p_owner and slot=p_slot and ref=p_ref and (checkout_id is null or checkout_id=p_checkout) returning * into r;
 if not found then raise exception 'BIND_CONFLICT'; end if;
elsif p_action is distinct from 'read' then raise exception 'INVALID_ACTION';
end if;
if r.ref is null then select * into r from orb_premium_v2.sandbox_retirement_checkout where owner_id=p_owner and slot=p_slot; end if;
if r.ref is null then return null; end if;
return jsonb_build_object('ref',r.ref,'checkout',r.checkout_id,'reserved',won);
end $$;
revoke all on function public.orb_retirement_checkout(uuid,text,text,uuid,text) from public,anon,authenticated;
grant execute on function public.orb_retirement_checkout(uuid,text,text,uuid,text) to service_role;