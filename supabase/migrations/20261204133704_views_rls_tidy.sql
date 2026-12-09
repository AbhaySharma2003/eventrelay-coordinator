-- Tidy-up after review of 20261204132932_views_rls.sql (no change to any view output).
-- * ticket_dependency gets a client_id index so its RLS policy (client_id = my admin client)
--   can use an index like every other fact table.
-- * The ticket status labels live in one function, used by both views that show them,
--   so a new status cannot be labelled in one view and forgotten in the other.

create index ticket_dependency_client_idx on public.ticket_dependency (client_id);

create function private.ticket_status_label(status text) returns text
language sql immutable set search_path = '' as $$
    select case status
        when 'forming_crew' then 'Forming crew'
        when 'in_progress'  then 'In progress'
        when 'awaiting_poc' then 'Awaiting POC check'
        when 'closed'       then 'Closed'
        when 'blocked'      then 'Blocked'
    end;
$$;
revoke execute on function private.ticket_status_label(text) from public, anon;
grant execute on function private.ticket_status_label(text) to authenticated, service_role;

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
    select round(avg(v.rating), 1) as rating from public.fact_ticket_review v where v.ticket_id = t.id) rv;

create or replace view public.v_crew_logbook with (security_invoker = true) as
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
    private.ticket_status_label(t.status)         as ticket_status,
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
