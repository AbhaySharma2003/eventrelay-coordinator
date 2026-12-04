-- Step 2: dashboard views + Row Level Security read policies on the star schema.
-- Design: docs/plans/2026-12-03-supabase-database-design-plan.md (sections "Views" and "Who sees what")
-- Checks: tests/sql/test_rls.sql
--
-- * Every view is created WITH (security_invoker = true): it runs with the rights
--   of whoever reads it, so the RLS policies below decide which rows feed it.
-- * Workbook columns come first, with the workbook's names and in its order
--   (docs/plans/2026-12-03-pov-sample-exports.xlsx). Extra filter columns
--   (client_id, department) are appended at the end.
-- * Labels match the workbook ("High", "Closed", "Awaiting POC check", "Yes").
-- * Policies call helper functions in schema private, wrapped in (select ...)
--   so Postgres evaluates them once per query, not once per row.

-- ---------------------------------------------------------------------------
-- 0. Small schema additions the views need
-- ---------------------------------------------------------------------------
-- Free-text note on an offer ("Offered after Deepak rejected"); the logbook shows it.
alter table public.fact_crew_offer add column note text;
-- One crew seat per accepted offer (the logbook joins seat -> offer one to one).
create unique index fact_crew_assignment_one_seat_per_offer
    on public.fact_crew_assignment (offer_id) where offer_id is not null;

-- ---------------------------------------------------------------------------
-- 1. Helper functions for the policies (security definer: they read the
--    membership tables without triggering RLS again, which avoids recursion)
-- ---------------------------------------------------------------------------
create function private.is_founder() returns boolean
language sql stable security definer set search_path = '' as $$
    select exists (select 1 from public.founder f where f.auth_user_id = (select auth.uid()));
$$;

-- The signed-in person's member row (active members only; people who left see nothing).
create function private.my_member_id() returns bigint
language sql stable security definer set search_path = '' as $$
    select m.id from public.dim_member m where m.auth_user_id = (select auth.uid()) and m.is_active;
$$;

create function private.my_client_id() returns bigint
language sql stable security definer set search_path = '' as $$
    select m.client_id from public.dim_member m where m.auth_user_id = (select auth.uid()) and m.is_active;
$$;

-- The client whose every ticket this person may read (client admins and POCs).
create function private.my_admin_client_id() returns bigint
language sql stable security definer set search_path = '' as $$
    select m.client_id from public.dim_member m
     where m.auth_user_id = (select auth.uid()) and m.is_active and m.role in ('client_admin', 'poc');
$$;

-- Tickets this person is part of: raised, POC of, offered a role on, or crewed.
create function private.my_ticket_ids() returns setof bigint
language sql stable security definer set search_path = '' as $$
    with me as (
        select m.id from public.dim_member m where m.auth_user_id = (select auth.uid()) and m.is_active
    )
    select t.id from public.fact_ticket t, me where t.raised_by_member_id = me.id or t.poc_member_id = me.id
    union
    select o.ticket_id from public.fact_crew_offer o, me where o.member_id = me.id
    union
    select a.ticket_id from public.fact_crew_assignment a, me where a.member_id = me.id;
$$;

revoke execute on function private.is_founder(), private.my_member_id(), private.my_client_id(),
    private.my_admin_client_id(), private.my_ticket_ids() from public, anon;
-- The API does not expose schema private, so these cannot be called over HTTP;
-- signed-in users only need them so their policies can run.
grant usage on schema private to authenticated, service_role;
grant execute on function private.is_founder(), private.my_member_id(), private.my_client_id(),
    private.my_admin_client_id(), private.my_ticket_ids() to authenticated, service_role;

-- ---------------------------------------------------------------------------
-- 2. Read policies (signed-in users). Nobody but the backend writes.
--    Founder: everything. Client admin / POC: all of their client.
--    Worker: tickets they were offered, crewed or raised, their own offers, and
--    the crew of those tickets. Reporter: tickets they raised and their crew.
--    Every member sees their own client's sites, departments and staff list.
-- ---------------------------------------------------------------------------
create policy dim_date_read on public.dim_date for select to authenticated using (true);

create policy founder_read on public.founder for select to authenticated
    using (auth_user_id = (select auth.uid()) or (select private.is_founder()));

create policy dim_client_read on public.dim_client for select to authenticated
    using ((select private.is_founder()) or id = (select private.my_client_id()));

create policy dim_site_read on public.dim_site for select to authenticated
    using ((select private.is_founder()) or client_id = (select private.my_client_id()));

create policy dim_location_read on public.dim_location for select to authenticated
    using ((select private.is_founder()) or client_id = (select private.my_client_id()));

create policy dim_department_read on public.dim_department for select to authenticated
    using ((select private.is_founder()) or client_id = (select private.my_client_id()));

create policy department_sla_read on public.department_sla for select to authenticated
    using ((select private.is_founder()) or department_id in (
        select d.id from public.dim_department d where d.client_id = (select private.my_client_id())));

create policy dim_member_read on public.dim_member for select to authenticated
    using ((select private.is_founder()) or client_id = (select private.my_client_id()));

create policy fact_ticket_read on public.fact_ticket for select to authenticated
    using ((select private.is_founder())
        or client_id = (select private.my_admin_client_id())
        or id in (select private.my_ticket_ids()));

-- Offers carry reject reasons, so a worker sees only their own.
create policy fact_crew_offer_read on public.fact_crew_offer for select to authenticated
    using ((select private.is_founder())
        or client_id = (select private.my_admin_client_id())
        or member_id = (select private.my_member_id()));

create policy fact_crew_assignment_read on public.fact_crew_assignment for select to authenticated
    using ((select private.is_founder())
        or client_id = (select private.my_admin_client_id())
        or ticket_id in (select private.my_ticket_ids()));

create policy fact_ticket_event_read on public.fact_ticket_event for select to authenticated
    using ((select private.is_founder())
        or client_id = (select private.my_admin_client_id())
        or ticket_id in (select private.my_ticket_ids()));

create policy fact_ticket_review_read on public.fact_ticket_review for select to authenticated
    using ((select private.is_founder())
        or client_id = (select private.my_admin_client_id())
        or ticket_id in (select private.my_ticket_ids()));

create policy ticket_dependency_read on public.ticket_dependency for select to authenticated
    using ((select private.is_founder())
        or client_id = (select private.my_admin_client_id())
        or parent_ticket_id in (select private.my_ticket_ids())
        or child_ticket_id in (select private.my_ticket_ids()));

create policy notification_read on public.notification for select to authenticated
    using ((select private.is_founder()) or member_id = (select private.my_member_id()));

-- report_key and conversation_state are backend-only: no policy, no grant.
revoke select on public.report_key, public.conversation_state from authenticated;

-- ---------------------------------------------------------------------------
-- 3. Views
-- ---------------------------------------------------------------------------

-- Founder POV: one row per client. Only founders (and the backend) get rows.
create view public.v_founder_overview with (security_invoker = true) as
select
    c.code                                        as client_id,
    c.name                                        as client_name,
    c.sector,
    c.size_band                                   as company_size,
    initcap(c.plan)                               as plan,
    c.onboarded_on,
    initcap(c.status)                             as status,
    st.sites,
    dp.departments,
    wf.workers,
    wf.crew_head_eligible,
    wf.available_now,
    tk.tickets_raised,
    tk.tickets_resolved,
    tk.tickets_raised - tk.tickets_resolved       as open_tickets,
    round(tk.tickets_resolved::numeric / nullif(tk.tickets_raised, 0), 4) as resolution_rate,
    tk.avg_crew_form_min,
    tk.avg_resolve_hrs,
    tk.p90_resolve_hrs,
    ofr.offer_accept_rate,
    tk.sla_breach_rate,
    tk.reopen_rate,
    tk.escalation_rate,
    rv.avg_rating,
    tk.top_issue_category,
    tk.top_root_cause,
    bd.busiest_department
from public.dim_client c
cross join lateral (select count(*) as sites from public.dim_site s where s.client_id = c.id) st
cross join lateral (select count(*) as departments from public.dim_department d where d.client_id = c.id) dp
cross join lateral (
    select count(*)                                             as workers,
           count(*) filter (where m.can_lead)                   as crew_head_eligible,
           count(*) filter (where m.availability = 'on_shift')  as available_now
      from public.dim_member m
     where m.client_id = c.id and m.role = 'worker' and m.is_active) wf
cross join lateral (
    select count(*)                                             as tickets_raised,
           count(*) filter (where t.status = 'closed')          as tickets_resolved,
           round(avg(t.minutes_to_full_crew), 2)                as avg_crew_form_min,
           round(avg(t.resolve_hours), 2)                       as avg_resolve_hrs,
           round((percentile_cont(0.9) within group (order by t.resolve_hours))::numeric, 2) as p90_resolve_hrs,
           round(avg(case when t.sla_met then 0.0 when not t.sla_met then 1.0 end), 4) as sla_breach_rate,
           round(avg(case when t.reopen_count > 0 then 1.0 else 0.0 end), 4)          as reopen_rate,
           round(avg(case when t.escalated_at is not null then 1.0 else 0.0 end), 4)  as escalation_rate,
           mode() within group (order by t.category)            as top_issue_category,
           mode() within group (order by t.root_cause)          as top_root_cause
      from public.fact_ticket t
     where t.client_id = c.id) tk
cross join lateral (
    select round(count(*) filter (where o.status = 'accepted')::numeric
                 / nullif(count(*) filter (where o.status in ('accepted', 'rejected', 'expired')), 0), 4) as offer_accept_rate
      from public.fact_crew_offer o
     where o.client_id = c.id) ofr
cross join lateral (
    select round(avg(r.rating), 2) as avg_rating from public.fact_ticket_review r where r.client_id = c.id) rv
left join lateral (
    select d.name as busiest_department
      from public.fact_ticket t
      join public.dim_department d on d.id = t.department_id
     where t.client_id = c.id
     group by d.id, d.name
     order by count(*) desc, d.name
     limit 1) bd on true
-- RLS would show a client admin their own row; the founder view is founders only.
where current_user <> 'authenticated' or (select private.is_founder());

-- Client POV: one row per ticket.
create view public.v_client_dashboard with (security_invoker = true) as
select
    t.ref                                         as ticket_id,
    c.code                                        as client_id,
    c.name                                        as client_name,
    s.name                                        as site,
    l.name                                        as location,
    d.name                                        as department,
    t.category,
    initcap(t.priority)                           as priority,
    t.title                                       as issue,
    r.full_name || coalesce(' (' || r.job_title || ')', '') as raised_by,
    t.created_at                                  as raised_at,
    t.crew_formed_at,
    t.crew_resolved_at,
    t.closed_at                                   as poc_closed_at,
    case t.status
        when 'forming_crew' then 'Forming crew'
        when 'in_progress'  then 'In progress'
        when 'awaiting_poc' then 'Awaiting POC check'
        when 'closed'       then 'Closed'
        when 'blocked'      then 'Blocked'
    end                                           as status,
    round(extract(epoch from t.sla_due_at - t.created_at) / 3600, 2) as sla_target_hrs,
    t.sla_due_at,
    case when t.sla_met then 'Yes'
         when not t.sla_met then 'No'
         when t.sla_due_at < now() then 'No (overdue)'
         else 'Pending'
    end                                           as sla_met,
    t.minutes_to_full_crew                        as crew_form_min,
    t.resolve_hours                               as resolve_hrs,
    t.poc_verify_minutes                          as poc_verify_lag_min,
    h.code                                        as crew_head_id,
    h.full_name                                   as crew_head_name,
    t.crew_size_target,
    crew.members_accepted,
    offers.offers_rejected_or_expired,
    p.full_name                                   as poc_name,
    t.reopen_count,
    t.root_cause,
    rv.rating
from public.fact_ticket t
left join public.dim_client c     on c.id = t.client_id
left join public.dim_site s       on s.id = t.site_id
left join public.dim_location l   on l.id = t.location_id
left join public.dim_department d on d.id = t.department_id
left join public.dim_member r     on r.id = t.raised_by_member_id
left join public.dim_member p     on p.id = t.poc_member_id
-- Closing a ticket releases its crew, so take the active head, else the last one.
left join lateral (
    select a.member_id from public.fact_crew_assignment a
     where a.ticket_id = t.id and a.role = 'crew_head'
     order by a.released_at is null desc, a.joined_at desc
     limit 1) head on true
left join public.dim_member h     on h.id = head.member_id
cross join lateral (
    select count(distinct a.member_id) as members_accepted
      from public.fact_crew_assignment a where a.ticket_id = t.id and a.role = 'crew_member') crew
cross join lateral (
    select count(*) as offers_rejected_or_expired
      from public.fact_crew_offer o where o.ticket_id = t.id and o.status in ('rejected', 'expired')) offers
cross join lateral (
    select round(avg(v.rating), 1) as rating from public.fact_ticket_review v where v.ticket_id = t.id) rv;

-- Client POV, department summary: one row per department.
create view public.v_client_department_summary with (security_invoker = true) as
select
    d.name                                        as department,
    tk.tickets,
    tk.closed,
    tk.open,
    tk.avg_crew_form_min,
    tk.avg_resolve_hrs,
    tk.sla_met_rate,
    wf.workers,
    wf.crew_head_eligible,
    wf.available_now,
    c.code                                        as client_id
from public.dim_department d
left join public.dim_client c on c.id = d.client_id
cross join lateral (
    select count(*)                                    as tickets,
           count(*) filter (where t.status = 'closed')  as closed,
           count(*) filter (where t.status <> 'closed') as open,
           round(avg(t.minutes_to_full_crew), 2)        as avg_crew_form_min,
           round(avg(t.resolve_hours), 2)               as avg_resolve_hrs,
           round(avg(case when t.sla_met then 1.0 when not t.sla_met then 0.0 end), 4) as sla_met_rate
      from public.fact_ticket t where t.department_id = d.id) tk
cross join lateral (
    select count(*)                                            as workers,
           count(*) filter (where m.can_lead)                  as crew_head_eligible,
           count(*) filter (where m.availability = 'on_shift') as available_now
      from public.dim_member m
     where m.department_id = d.id and m.role = 'worker' and m.is_active) wf;

-- Crew POV: one row per crew offer (the crew logbook).
create view public.v_crew_logbook with (security_invoker = true) as
select
    o.id                                          as log_id,
    t.ref                                         as ticket_id,
    t.title                                       as issue,
    s.name                                        as site,
    l.name                                        as location,
    initcap(t.priority)                           as priority,
    h.full_name                                   as ticket_crew_head,
    m.code                                        as member_id,
    m.full_name                                   as member_name,
    case when m.can_lead then 'Yes' else 'No' end as can_lead,
    case o.offered_role when 'crew_head' then 'Crew head' else 'Crew member' end as offered_role,
    case o.status
        when 'offered'   then 'Pending'
        when 'accepted'  then 'Accepted'
        when 'rejected'  then 'Rejected'
        when 'expired'   then 'Expired'
        when 'withdrawn' then 'Withdrawn'
    end                                           as offer_response,
    o.offered_at,
    o.responded_at,
    case a.role when 'crew_head' then 'Crew head' when 'crew_member' then 'Crew member' end as final_role,
    t.crew_formed_at,
    t.crew_resolved_at,
    t.closed_at                                   as poc_closed_at,
    o.response_minutes                            as response_min,
    -- This person's hours on the job: from joining until the crew resolved it
    -- (or until they were released, if earlier). Null while work is ongoing.
    round(extract(epoch from least(t.crew_resolved_at, a.released_at) - a.joined_at) / 3600, 2) as work_hrs,
    crew.crew_size                                as crew_size_on_ticket,
    case t.status
        when 'forming_crew' then 'Forming crew'
        when 'in_progress'  then 'In progress'
        when 'awaiting_poc' then 'Awaiting POC check'
        when 'closed'       then 'Closed'
        when 'blocked'      then 'Blocked'
    end                                           as ticket_status,
    case when a.id is not null then rv.rating end as rating,
    coalesce(o.note, o.reject_reason)             as note,
    c.code                                        as client_id,
    d.name                                        as department
from public.fact_crew_offer o
join public.fact_ticket t                   on t.id = o.ticket_id
left join public.dim_client c               on c.id = o.client_id
left join public.dim_site s                 on s.id = t.site_id
left join public.dim_location l             on l.id = t.location_id
left join public.dim_department d           on d.id = o.department_id
left join public.dim_member m               on m.id = o.member_id
left join public.fact_crew_assignment a     on a.offer_id = o.id
left join lateral (
    select x.member_id from public.fact_crew_assignment x
     where x.ticket_id = t.id and x.role = 'crew_head'
     order by x.released_at is null desc, x.joined_at desc
     limit 1) head on true
left join public.dim_member h               on h.id = head.member_id
cross join lateral (
    select count(distinct x.member_id) as crew_size
      from public.fact_crew_assignment x where x.ticket_id = t.id) crew
cross join lateral (
    select round(avg(v.rating), 1) as rating from public.fact_ticket_review v where v.ticket_id = t.id) rv;

-- Crew POV, worker summary: one row per worker who has received an offer.
create view public.v_crew_worker_summary with (security_invoker = true) as
select
    m.code                                        as member_id,
    m.full_name                                   as member_name,
    case when m.can_lead then 'Yes' else 'No' end as can_lead,
    o.offers_received,
    o.accepted,
    o.rejected_or_expired,
    round(o.accepted::numeric / nullif(o.accepted + o.rejected_or_expired, 0), 4) as acceptance_rate,
    a.times_crew_head,
    a.times_crew_member,
    o.avg_response_min,
    a.total_work_hrs,
    a.avg_rating,
    c.code                                        as client_id,
    d.name                                        as department
from public.dim_member m
left join public.dim_client c     on c.id = m.client_id
left join public.dim_department d on d.id = m.department_id
cross join lateral (
    select count(*) filter (where x.status <> 'withdrawn')                  as offers_received,
           count(*) filter (where x.status = 'accepted')                    as accepted,
           count(*) filter (where x.status in ('rejected', 'expired'))      as rejected_or_expired,
           round(avg(x.response_minutes), 2)                                as avg_response_min
      from public.fact_crew_offer x where x.member_id = m.id) o
cross join lateral (
    select count(*) filter (where x.role = 'crew_head')                     as times_crew_head,
           count(*) filter (where x.role = 'crew_member')                   as times_crew_member,
           coalesce(round(sum(extract(epoch from least(t.crew_resolved_at, x.released_at) - x.joined_at) / 3600), 2), 0) as total_work_hrs,
           round(avg(rv.rating), 2)                                         as avg_rating
      from public.fact_crew_assignment x
      join public.fact_ticket t on t.id = x.ticket_id
      left join lateral (
          select avg(v.rating) as rating from public.fact_ticket_review v where v.ticket_id = t.id) rv on true
     where x.member_id = m.id) a
where m.role = 'worker' and o.offers_received > 0;

-- ---------------------------------------------------------------------------
-- 4. Privileges on the views: read-only for signed-in users, nothing for anon
-- ---------------------------------------------------------------------------
revoke all on public.v_founder_overview, public.v_client_dashboard, public.v_client_department_summary,
    public.v_crew_logbook, public.v_crew_worker_summary from anon, authenticated;
grant select on public.v_founder_overview, public.v_client_dashboard, public.v_client_department_summary,
    public.v_crew_logbook, public.v_crew_worker_summary to authenticated;

-- New tables and views stay read-only for signed-in users by default.
alter default privileges for role postgres in schema public
    revoke insert, update, delete, truncate, references, trigger on tables from authenticated;
