create table orb_premium_v2.switch_journal (
 id uuid primary key default gen_random_uuid(),
 quote_id uuid not null unique references orb_premium_v2.plan_change_quotes(id),
 subscription_id uuid not null references orb_premium_v2.subscriptions(id),
 state text not null default 'prepared' check(state in ('prepared','authorization_review','manual_review','abandoned')),
 revision bigint not null default 0,
 created_at timestamptz not null default now(),
 updated_at timestamptz not null default now()
);
create unique index switch_journal_one_open on orb_premium_v2.switch_journal(subscription_id) where state <> 'abandoned';
alter table orb_premium_v2.switch_journal enable row level security;
revoke all on orb_premium_v2.switch_journal from public,anon,authenticated,service_role;
grant select,insert,update on orb_premium_v2.switch_journal to service_role;
create function public.orb_switch_journal_draft(p_actor uuid,p_quote uuid,p_action text,p_revision bigint default null)
returns jsonb language plpgsql security invoker set search_path='' as $$
declare q orb_premium_v2.plan_change_quotes%rowtype; j orb_premium_v2.switch_journal%rowtype; target text;
begin
 select * into q from orb_premium_v2.plan_change_quotes where id=p_quote and owner_user_id=p_actor;
 if not found then raise exception 'QUOTE_NOT_FOUND'; end if;
 perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(q.subscription_id::text,0));
 select * into j from orb_premium_v2.switch_journal where quote_id=p_quote for update;
 if p_action='prepare' then
   if j.id is null then
     if q.expires_at<=now() then raise exception 'QUOTE_EXPIRED'; end if;
     insert into orb_premium_v2.switch_journal(quote_id,subscription_id) values(q.id,q.subscription_id) returning * into j;
   end if;
 elsif p_action='read' then
   if j.id is null then return null; end if;
 else
   if j.id is null then raise exception 'JOURNAL_NOT_FOUND'; end if;
   target=case p_action when 'review_authorization' then 'authorization_review' when 'review' then 'manual_review' when 'abandon' then 'abandoned' else null end;
   if target is null then raise exception 'EXECUTION_DISABLED'; end if;
   if j.state<>target then
     if p_revision is distinct from j.revision then raise exception 'STALE_REVISION'; end if;
     if j.state='abandoned' or (target='authorization_review' and j.state<>'prepared') then raise exception 'INVALID_TRANSITION'; end if;
     update orb_premium_v2.switch_journal set state=target,revision=revision+1,updated_at=now() where id=j.id returning * into j;
   end if;
 end if;
 return jsonb_build_object('id',j.id,'state',j.state,'revision',j.revision,'executionEnabled',false);
end $$;
revoke all on function public.orb_switch_journal_draft(uuid,uuid,text,bigint) from public,anon,authenticated;
grant execute on function public.orb_switch_journal_draft(uuid,uuid,text,bigint) to service_role;