create table orb_premium_v2.sandbox_retirement (
 id uuid primary key default gen_random_uuid(),
 owner_id uuid not null references auth.users(id),
 old_contract text not null unique check(old_contract ~ '^sub_[A-Za-z0-9]+$'),
 new_contract text not null check(new_contract ~ '^sub_[A-Za-z0-9]+$' and new_contract<>old_contract),
 state text not null default 'prepared' check(state in ('prepared','retirement_requested','retirement_verified')),
 revision bigint not null default 0,
 updated_at timestamptz not null default now()
);
alter table orb_premium_v2.sandbox_retirement enable row level security;
revoke all on orb_premium_v2.sandbox_retirement from public,anon,authenticated,service_role;
grant select,insert,update on orb_premium_v2.sandbox_retirement to service_role;
create function public.orb_sandbox_retirement(p_owner uuid,p_id uuid,p_action text,p_revision bigint default null,p_contract text default null)
returns jsonb language plpgsql security invoker set search_path='' as $$
declare r orb_premium_v2.sandbox_retirement%rowtype;
begin
select * into r from orb_premium_v2.sandbox_retirement where id=p_id and owner_id=p_owner for update;
if not found then raise exception 'NOT_FOUND'; end if;
if p_action='claim' then
 if r.state<>'prepared' or r.revision is distinct from p_revision or r.old_contract is distinct from p_contract then return null; end if;
 update orb_premium_v2.sandbox_retirement set state='retirement_requested',revision=revision+1,updated_at=now() where id=r.id returning * into r;
elsif p_action='confirm' then
 if r.state<>'retirement_requested' or r.old_contract is distinct from p_contract then return null; end if;
 update orb_premium_v2.sandbox_retirement set state='retirement_verified',revision=revision+1,updated_at=now() where id=r.id returning * into r;
elsif p_action is distinct from 'read' then raise exception 'INVALID_ACTION';
end if;
return jsonb_build_object('id',r.id,'owner',r.owner_id,'contract',r.old_contract,'state',r.state,'revision',r.revision);
end $$;
revoke all on function public.orb_sandbox_retirement(uuid,uuid,text,bigint,text) from public,anon,authenticated;
grant execute on function public.orb_sandbox_retirement(uuid,uuid,text,bigint,text) to service_role;