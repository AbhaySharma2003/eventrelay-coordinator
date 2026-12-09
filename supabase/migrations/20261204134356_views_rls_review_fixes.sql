-- Fixes from the step-2 code review.
-- * The client dashboard and the department summary are management views. Under
--   security_invoker a worker or reporter only sees their own slice of the counts
--   (for example 0 rejected offers where the admin sees 1), so they now return rows
--   only to founders and to the client's admins and POCs. Workers keep v_crew_logbook
--   and v_crew_worker_summary.
-- * Functions created later in the private schema are no longer executable by
--   PUBLIC by default, so a new helper is closed until someone grants it on purpose.

alter default privileges for role postgres in schema private revoke execute on functions from public;

create or replace view public.v_client_dashboard with (security_invoker = true) as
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
    private.ticket_status_label(t.status)         as status,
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
    select round(avg(v.rating), 1) as rating from public.fact_ticket_review v where v.ticket_id = t.id) rv
where current_user <> 'authenticated'
   or (select private.is_founder())
   or (select private.my_admin_client_id()) is not null;

create or replace view public.v_client_department_summary with (security_invoker = true) as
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
     where m.department_id = d.id and m.role = 'worker' and m.is_active) wf
where current_user <> 'authenticated'
   or (select private.is_founder())
   or (select private.my_admin_client_id()) is not null;
