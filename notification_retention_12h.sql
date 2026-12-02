-- Persisted copy of migration orb_notification_twelve_hour_retention.
do $migration$
declare d text; n text;
begin
 d:=pg_get_functiondef('orb_premium_v2.invite_member(uuid,uuid,uuid)'::regprocedure);
 n:=replace(d, 'interval ''7 days''', 'interval ''12 hours''');
 if n=d then raise exception 'Invite deadline anchor missing'; end if;
 execute n;
 d:=pg_get_functiondef('public.orb_premium_v2_notifications(uuid,integer)'::regprocedure);
 n:=replace(d,'where recipient_id=p_actor order by created_at','where recipient_id=p_actor and created_at>now()-interval ''12 hours'' order by created_at');
 n:=replace(n,'where recipient_id=p_actor and read_at is null','where recipient_id=p_actor and created_at>now()-interval ''12 hours'' and read_at is null');
 if n=d or position('created_at>now()-interval ''12 hours'' order by' in n)=0 or position('created_at>now()-interval ''12 hours'' and read_at' in n)=0 then raise exception 'Inbox retention anchor missing'; end if;
 execute n;
end $migration$;
update orb_premium_v2.invites set expires_at=least(expires_at,created_at+interval '12 hours')
where status='pending' and expires_at>created_at+interval '12 hours';
