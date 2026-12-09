-- EventRelay star schema (replaces the empty step-1 tables of 20261204122644_core_schema).
-- Design: docs/plans/2026-12-03-supabase-database-design-plan.md (v5, star schema)
--
-- Shape: DIMENSIONS (who / where / when) surround FACTS (what happened).
--   dim_client, dim_site, dim_location, dim_department, dim_member, dim_date
--   fact_ticket            one row per ticket (accumulating snapshot: it fills in as the ticket moves)
--   fact_crew_offer        one row per role offered to a person (transaction fact)
--   fact_crew_assignment   one row per person who joined a ticket's crew
--   fact_ticket_event      one row per change (append-only audit log)
--   fact_ticket_review     one row per POC rating
-- Every fact carries client_id plus the keys of each dimension it is analysed by,
-- so dashboards join fact -> dimension in one hop.
--
-- Supabase Postgres best practices applied:
--   * bigint identity surrogate keys; human codes (C001, M011, T-1001) are unique columns
--   * text + check constraints instead of varchar/enums; timestamptz everywhere
--   * every foreign key has an index with the FK column(s) leading
--   * partial indexes for the hot "open / pending / on shift" lookups
--   * helper and trigger functions live in schema private (not exposed by the API),
--     with search_path = '' and EXECUTE revoked from API roles
--   * RLS on every table; anon gets no table access, authenticated is read-only
--     (read policies arrive in step 2; until then only the backend can read)
-- Per-row measures (minutes to start, fix hours, ...) are STORED GENERATED columns:
-- Postgres computes them from the timestamps, so they can never go stale.
-- Counts, averages and percentiles stay in views (step 2).

-- ---------------------------------------------------------------------------
-- 0. Remove the step-1 tables (they held no rows) and functions
-- ---------------------------------------------------------------------------
drop table if exists public.conversation_state, public.ticket_reviews, public.report_keys,
    public.ticket_dependencies, public.ticket_events, public.notifications, public.ticket_crew,
    public.ticket_offers, public.tickets, public.founders, public.members, public.department_sla,
    public.departments, public.site_locations, public.sites, public.clients cascade;
drop function if exists public.check_ticket_member(), public.sync_ticket_crew_head(),
    public.guard_ticket_crew_head(), public.check_dependency_client(),
    public.block_event_changes(), public.touch_updated_at();

create schema if not exists private;
revoke all on schema private from public, anon, authenticated;

-- ---------------------------------------------------------------------------
-- 1. Dimensions
-- ---------------------------------------------------------------------------

-- Calendar dimension: one row per day. Facts point here with an int key YYYYMMDD.
create table public.dim_date (
    date_key      integer primary key,              -- 20261204
    full_date     date not null unique,
    year          smallint not null,
    quarter       smallint not null check (quarter between 1 and 4),
    month         smallint not null check (month between 1 and 12),
    month_name    text not null,
    week_of_year  smallint not null,
    day_of_month  smallint not null,
    day_of_week   smallint not null check (day_of_week between 1 and 7),   -- 1 = Monday
    day_name      text not null,
    is_weekend    boolean not null
);

insert into public.dim_date
select to_char(d, 'YYYYMMDD')::integer, d, extract(year from d), extract(quarter from d),
       extract(month from d), trim(to_char(d, 'Month')), extract(week from d),
       extract(day from d), extract(isodow from d), trim(to_char(d, 'Day')),
       extract(isodow from d) in (6, 7)
from generate_series(date '2024-01-01', date '2035-12-31', interval '1 day') as g(d);

create table public.dim_client (
    id            bigint generated always as identity primary key,
    code          text not null unique,               -- C001
    name          text not null,
    sector        text,
    size_band     text,                               -- e.g. 500-1000
    plan          text not null default 'starter' check (plan in ('starter', 'pro', 'enterprise')),
    status        text not null default 'onboarding' check (status in ('onboarding', 'active', 'paused', 'churned')),
    timezone      text not null default 'Asia/Kolkata', -- decides which calendar day a ticket falls on
    onboarded_on  date not null default current_date,
    created_at    timestamptz not null default now()
);

create table public.dim_site (
    id           bigint generated always as identity primary key,
    client_id    bigint not null references public.dim_client (id),
    code         text not null,
    name         text not null,
    site_type    text not null default 'plant' check (site_type in ('plant', 'venue', 'event', 'warehouse', 'office', 'other')),
    environment  text not null default 'standard' check (environment in ('hazardous', 'standard')),  -- operating conditions
    city         text,
    starts_at    timestamptz,
    ends_at      timestamptz,
    created_at   timestamptz not null default now(),
    unique (client_id, code),
    unique (client_id, name),
    unique (id, client_id),
    check (ends_at is null or starts_at is null or ends_at >= starts_at)
);

create table public.dim_location (
    id         bigint generated always as identity primary key,
    client_id  bigint not null,
    site_id    bigint not null,
    name       text not null,
    aliases    jsonb not null default '[]'::jsonb check (jsonb_typeof(aliases) = 'array'),
    position   integer not null default 0,
    unique (site_id, name),
    unique (id, site_id),
    foreign key (site_id, client_id) references public.dim_site (id, client_id)
);

create table public.dim_department (
    id                          bigint generated always as identity primary key,
    client_id                   bigint not null references public.dim_client (id),
    code                        text not null,
    name                        text not null,
    handles                     text not null default '',
    keywords                    jsonb not null default '[]'::jsonb check (jsonb_typeof(keywords) = 'array'),
    sla_minutes                 integer not null default 240 check (sla_minutes > 0),   -- fallback SLA
    default_crew_size           integer not null default 3 check (default_crew_size between 0 and 50),
    offer_timeout_seconds       integer not null default 300 check (offer_timeout_seconds > 0),
    resolution_timeout_seconds  integer not null default 3600 check (resolution_timeout_seconds > 0),
    max_head_attempts           integer not null default 3 check (max_head_attempts > 0),
    created_at                  timestamptz not null default now(),
    unique (client_id, code),
    unique (client_id, name),
    unique (id, client_id)
);

-- SLA target per department and priority (an outrigger of dim_department).
create table public.department_sla (
    department_id   bigint not null references public.dim_department (id),
    priority        text not null check (priority in ('low', 'medium', 'high', 'critical')),
    target_minutes  integer not null check (target_minutes > 0),
    primary key (department_id, priority)
);

create table public.dim_member (
    id             bigint generated always as identity primary key,
    client_id      bigint not null references public.dim_client (id),
    department_id  bigint,                            -- home department; null for admins, POCs, reporters
    code           text not null,                     -- M011
    auth_user_id   uuid unique references auth.users (id) on delete set null,
    full_name      text not null,
    job_title      text,
    role           text not null check (role in ('client_admin', 'poc', 'worker', 'reporter')),
    can_lead       boolean not null default false,    -- may be offered the crew-head role
    skills         jsonb not null default '[]'::jsonb check (jsonb_typeof(skills) = 'array'),
    rank           integer not null default 0,        -- lower = offered first
    availability   text not null default 'off' check (availability in ('on_shift', 'off', 'busy')),
    is_active      boolean not null default true,     -- people leave; their history stays
    created_at     timestamptz not null default now(),
    unique (client_id, code),
    unique (id, client_id),
    foreign key (department_id, client_id) references public.dim_department (id, client_id),
    check (role = 'worker' or not can_lead),
    check (role <> 'worker' or department_id is not null)
);

-- EventRelay founders: they see every client.
create table public.founder (
    auth_user_id  uuid primary key references auth.users (id) on delete cascade,
    full_name     text not null,
    added_at      timestamptz not null default now()
);

-- ---------------------------------------------------------------------------
-- 2. Facts
-- ---------------------------------------------------------------------------

-- Grain: one row per ticket. Milestone timestamps fill in as the ticket moves.
create table public.fact_ticket (
    id                     bigint generated always as identity primary key,
    ref                    text not null unique,      -- T-1001 or ER-XXXXXXXX
    client_id              bigint not null references public.dim_client (id),
    site_id                bigint not null,
    location_id            bigint not null,
    department_id          bigint not null,
    raised_by_member_id    bigint not null,
    poc_member_id          bigint,
    crew_head_member_id    bigint,                    -- kept in sync from fact_crew_assignment by a trigger
    created_date_key       integer not null references public.dim_date (date_key),
    closed_date_key        integer references public.dim_date (date_key),
    -- descriptive (degenerate) attributes
    title                  text not null,
    category               text,
    root_cause             text,
    completion_note        text,
    escalation_reason      text,
    priority               text not null default 'medium' check (priority in ('low', 'medium', 'high', 'critical')),
    status                 text not null default 'forming_crew'
                           check (status in ('forming_crew', 'in_progress', 'awaiting_poc', 'closed', 'blocked')),
    version                integer not null default 1 check (version > 0),   -- optimistic locking
    crew_size_target       integer not null default 3 check (crew_size_target between 0 and 50),
    reopen_count           integer not null default 0 check (reopen_count >= 0),
    -- milestones
    created_at             timestamptz not null default now(),
    updated_at             timestamptz not null default now(),
    started_at             timestamptz,               -- crew head accepted; work begins
    crew_formed_at         timestamptz,               -- metric only: target crew size reached
    crew_resolved_at       timestamptz,               -- crew head marked it resolved
    closed_at              timestamptz,               -- POC verified and closed it
    sla_due_at             timestamptz,
    escalated_at           timestamptz,
    -- measures, computed by Postgres from the milestones
    minutes_to_start       numeric generated always as (round(extract(epoch from started_at - created_at) / 60, 2)) stored,
    minutes_to_full_crew   numeric generated always as (round(extract(epoch from crew_formed_at - created_at) / 60, 2)) stored,
    fix_hours              numeric generated always as (round(extract(epoch from crew_resolved_at - started_at) / 3600, 2)) stored,
    poc_verify_minutes     numeric generated always as (round(extract(epoch from closed_at - crew_resolved_at) / 60, 2)) stored,
    resolve_hours          numeric generated always as (round(extract(epoch from closed_at - created_at) / 3600, 2)) stored,
    sla_met                boolean generated always as (case when closed_at is null then null else closed_at <= sla_due_at end) stored,
    unique (id, client_id),
    unique (id, client_id, department_id),
    foreign key (site_id, client_id)             references public.dim_site (id, client_id),
    foreign key (location_id, site_id)           references public.dim_location (id, site_id),
    foreign key (department_id, client_id)       references public.dim_department (id, client_id),
    foreign key (raised_by_member_id, client_id) references public.dim_member (id, client_id),
    foreign key (poc_member_id, client_id)       references public.dim_member (id, client_id),
    foreign key (crew_head_member_id, client_id) references public.dim_member (id, client_id),
    check ((status = 'closed') = (closed_at is not null)),
    check (status <> 'awaiting_poc' or crew_resolved_at is not null),
    check (status <> 'in_progress' or started_at is not null),
    check (escalation_reason is null or escalated_at is not null)
);

-- Grain: one row per role offered to one person on one ticket.
create table public.fact_crew_offer (
    id                bigint generated always as identity primary key,
    ticket_id         bigint not null,
    client_id         bigint not null,
    department_id     bigint not null,
    member_id         bigint not null,
    offered_date_key  integer not null references public.dim_date (date_key),
    offered_role      text not null check (offered_role in ('crew_head', 'crew_member')),
    status            text not null default 'offered' check (status in ('offered', 'accepted', 'rejected', 'expired', 'withdrawn')),
    reject_reason     text,
    offered_at        timestamptz not null default now(),
    expires_at        timestamptz,
    responded_at      timestamptz,
    response_minutes  numeric generated always as (round(extract(epoch from responded_at - offered_at) / 60, 2)) stored,
    unique (id, ticket_id),
    foreign key (ticket_id, client_id, department_id)
        references public.fact_ticket (id, client_id, department_id),
    foreign key (member_id, client_id) references public.dim_member (id, client_id),
    check ((status in ('accepted', 'rejected')) = (responded_at is not null)),   -- only real answers have a response time
    check (reject_reason is null or status = 'rejected'),
    check (expires_at is null or expires_at > offered_at)
);

-- Grain: one row per person who joined a ticket's crew (one crew head + members).
create table public.fact_crew_assignment (
    id               bigint generated always as identity primary key,
    ticket_id        bigint not null,
    client_id        bigint not null,
    department_id    bigint not null,
    member_id        bigint not null,
    offer_id         bigint,
    joined_date_key  integer not null references public.dim_date (date_key),
    role             text not null check (role in ('crew_head', 'crew_member')),
    joined_at        timestamptz not null default now(),
    released_at      timestamptz,
    hours_on_crew    numeric generated always as (round(extract(epoch from released_at - joined_at) / 3600, 2)) stored,
    foreign key (ticket_id, client_id, department_id)
        references public.fact_ticket (id, client_id, department_id),
    foreign key (member_id, client_id) references public.dim_member (id, client_id),
    foreign key (offer_id, ticket_id) references public.fact_crew_offer (id, ticket_id),
    check (released_at is null or released_at >= joined_at)
);

-- Grain: one row per change to a ticket. Append-only; doubles as the crew logbook.
create table public.fact_ticket_event (
    id               bigint generated always as identity primary key,
    ticket_id        bigint not null,
    client_id        bigint not null,
    actor_member_id  bigint,                          -- null when the system acted
    actor_label      text not null default 'system',
    date_key         integer not null references public.dim_date (date_key),
    event_type       text not null,
    from_status      text,
    to_status        text,
    version          integer,
    details          jsonb not null default '{}'::jsonb,
    created_at       timestamptz not null default now(),
    foreign key (ticket_id, client_id) references public.fact_ticket (id, client_id),
    foreign key (actor_member_id, client_id) references public.dim_member (id, client_id)
);

-- Grain: one rating per reviewer per ticket.
create table public.fact_ticket_review (
    ticket_id           bigint not null,
    client_id           bigint not null,
    reviewer_member_id  bigint not null,
    date_key            integer not null references public.dim_date (date_key),
    rating              smallint not null check (rating between 1 and 5),
    comment             text,
    created_at          timestamptz not null default now(),
    primary key (ticket_id, reviewer_member_id),
    foreign key (ticket_id, client_id) references public.fact_ticket (id, client_id),
    foreign key (reviewer_member_id, client_id) references public.dim_member (id, client_id)
);

-- ---------------------------------------------------------------------------
-- 3. Supporting (operational) tables
-- ---------------------------------------------------------------------------

-- Two-department problem = parent ticket + one child ticket per department.
create table public.ticket_dependency (
    parent_ticket_id  bigint not null,
    child_ticket_id   bigint not null,
    client_id         bigint not null,
    created_at        timestamptz not null default now(),
    primary key (parent_ticket_id, child_ticket_id),
    foreign key (parent_ticket_id, client_id) references public.fact_ticket (id, client_id),
    foreign key (child_ticket_id, client_id)  references public.fact_ticket (id, client_id),
    check (parent_ticket_id <> child_ticket_id)
);

-- Duplicate-safe reporting: the same request from the same reporter maps to one ticket.
create table public.report_key (
    client_id     bigint not null references public.dim_client (id),
    reporter_key  text not null,
    key_hash      text not null,
    request_hash  text not null,
    ticket_id     bigint not null,
    created_at    timestamptz not null default now(),
    primary key (client_id, reporter_key, key_hash),
    foreign key (ticket_id, client_id) references public.fact_ticket (id, client_id)
);

create table public.notification (
    id         bigint generated always as identity primary key,
    client_id  bigint not null,
    member_id  bigint not null,
    ticket_id  bigint,
    type       text not null check (type in ('crew_offer', 'role_confirmed', 'reminder', 'escalation', 'ticket_update')),
    message    text not null,
    sent_at    timestamptz not null default now(),
    read_at    timestamptz,
    foreign key (member_id, client_id) references public.dim_member (id, client_id),
    foreign key (ticket_id, client_id) references public.fact_ticket (id, client_id),
    check (read_at is null or read_at >= sent_at)
);

-- Chat state per actor (replaces data/conversations.db).
create table public.conversation_state (
    client_id   bigint not null references public.dim_client (id),
    actor       text not null,
    state       jsonb not null default '{}'::jsonb,
    updated_at  timestamptz not null default now(),
    primary key (client_id, actor)
);

-- ---------------------------------------------------------------------------
-- 4. Rules the database enforces
-- ---------------------------------------------------------------------------

-- At most ONE active crew head per ticket; a person holds one active seat per ticket.
create unique index fact_crew_assignment_one_active_head
    on public.fact_crew_assignment (ticket_id) where role = 'crew_head' and released_at is null;
create unique index fact_crew_assignment_one_active_seat
    on public.fact_crew_assignment (ticket_id, member_id) where released_at is null;
-- At most one open crew-head offer per ticket, and one open offer per person per ticket.
create unique index fact_crew_offer_one_open_head
    on public.fact_crew_offer (ticket_id) where offered_role = 'crew_head' and status = 'offered';
create unique index fact_crew_offer_one_open_per_member
    on public.fact_crew_offer (ticket_id, member_id) where status = 'offered';

-- Fills the *_date_key columns of every fact from its timestamps, using the
-- calendar day in the client's own time zone (YYYYMMDD).
create function private.fill_date_keys() returns trigger
language plpgsql set search_path = '' as $$
declare
    tz text := (select c.timezone from public.dim_client c where c.id = new.client_id);
begin
    if tg_table_name = 'fact_ticket' then
        new.created_date_key := to_char(new.created_at at time zone tz, 'YYYYMMDD')::integer;
        new.closed_date_key := to_char(new.closed_at at time zone tz, 'YYYYMMDD')::integer;  -- null while open
    elsif tg_table_name = 'fact_crew_offer' then
        new.offered_date_key := to_char(new.offered_at at time zone tz, 'YYYYMMDD')::integer;
    elsif tg_table_name = 'fact_crew_assignment' then
        new.joined_date_key := to_char(new.joined_at at time zone tz, 'YYYYMMDD')::integer;
    else  -- fact_ticket_event, fact_ticket_review
        new.date_key := to_char(new.created_at at time zone tz, 'YYYYMMDD')::integer;
    end if;
    return new;
end $$;

create trigger fact_ticket_date_keys before insert or update of created_at, closed_at, client_id
    on public.fact_ticket for each row execute function private.fill_date_keys();
create trigger fact_crew_offer_date_keys before insert or update of offered_at, client_id
    on public.fact_crew_offer for each row execute function private.fill_date_keys();
create trigger fact_crew_assignment_date_keys before insert or update of joined_at, client_id
    on public.fact_crew_assignment for each row execute function private.fill_date_keys();
create trigger fact_ticket_event_date_keys before insert
    on public.fact_ticket_event for each row execute function private.fill_date_keys();
create trigger fact_ticket_review_date_keys before insert or update of created_at, client_id
    on public.fact_ticket_review for each row execute function private.fill_date_keys();

-- Offers and crew seats go to active workers of the ticket's department;
-- the crew-head role needs can_lead.
create function private.check_crew_member() returns trigger
language plpgsql set search_path = '' as $$
declare
    m record;
    wanted_role text := coalesce(to_jsonb(new) ->> 'offered_role', to_jsonb(new) ->> 'role');
begin
    select department_id, role, can_lead, is_active into m from public.dim_member where id = new.member_id;
    if m.department_id is distinct from new.department_id then
        raise exception 'member % is not in the department of ticket %', new.member_id, new.ticket_id using errcode = '23514';
    end if;
    if m.role <> 'worker' or not m.is_active then
        raise exception 'member % is not an active worker', new.member_id using errcode = '23514';
    end if;
    if wanted_role = 'crew_head' and not m.can_lead then
        raise exception 'member % cannot lead a crew (can_lead is false)', new.member_id using errcode = '23514';
    end if;
    return new;
end $$;

create trigger fact_crew_offer_check_member before insert or update of ticket_id, member_id, department_id, offered_role
    on public.fact_crew_offer for each row execute function private.check_crew_member();
create trigger fact_crew_assignment_check_member before insert or update of ticket_id, member_id, department_id, role
    on public.fact_crew_assignment for each row execute function private.check_crew_member();

-- fact_ticket.crew_head_member_id mirrors the active crew head.
create function private.sync_crew_head() returns trigger
language plpgsql set search_path = '' as $$
declare
    affected bigint;
    head bigint;
begin
    -- NEW is null on DELETE and OLD is null on INSERT.
    foreach affected in array array[old.ticket_id, new.ticket_id] loop
        continue when affected is null;
        if (old.role = 'crew_head' and old.ticket_id = affected) or (new.role = 'crew_head' and new.ticket_id = affected) then
            head := (select a.member_id from public.fact_crew_assignment a
                      where a.ticket_id = affected and a.role = 'crew_head' and a.released_at is null);
            update public.fact_ticket t set crew_head_member_id = head
             where t.id = affected and t.crew_head_member_id is distinct from head;
        end if;
    end loop;
    return null;
end $$;

create trigger fact_crew_assignment_sync_head after insert or update or delete
    on public.fact_crew_assignment for each row execute function private.sync_crew_head();

create function private.guard_crew_head() returns trigger
language plpgsql set search_path = '' as $$
begin
    if new.crew_head_member_id is distinct from (
        select a.member_id from public.fact_crew_assignment a
         where a.ticket_id = new.id and a.role = 'crew_head' and a.released_at is null) then
        raise exception 'crew_head_member_id must match the active crew head (ticket %)', new.ref using errcode = '23514';
    end if;
    return new;
end $$;

create trigger fact_ticket_guard_crew_head before insert or update of crew_head_member_id
    on public.fact_ticket for each row execute function private.guard_crew_head();

create function private.block_changes() returns trigger
language plpgsql set search_path = '' as $$
begin
    raise exception '% is append-only', tg_table_name using errcode = '42501';
end $$;

create trigger fact_ticket_event_append_only before update or delete
    on public.fact_ticket_event for each row execute function private.block_changes();
create trigger fact_ticket_event_no_truncate before truncate
    on public.fact_ticket_event for each statement execute function private.block_changes();

create function private.touch_updated_at() returns trigger
language plpgsql set search_path = '' as $$
begin
    new.updated_at := now();
    return new;
end $$;

create trigger fact_ticket_touch_updated_at before update
    on public.fact_ticket for each row execute function private.touch_updated_at();

revoke execute on all functions in schema private from public, anon, authenticated;

-- ---------------------------------------------------------------------------
-- 5. Indexes: every foreign key has one with its columns leading,
--    plus partial indexes for the hot "open / pending / on shift" lookups.
-- ---------------------------------------------------------------------------
create index dim_site_client_idx                on public.dim_site (client_id);
create index dim_location_site_client_idx       on public.dim_location (site_id, client_id);
create index dim_department_client_idx          on public.dim_department (client_id);
create index dim_member_client_idx              on public.dim_member (client_id);
create index dim_member_department_client_idx   on public.dim_member (department_id, client_id);
create index dim_member_on_shift_idx            on public.dim_member (department_id, rank)
    where availability = 'on_shift' and is_active and role = 'worker';

create index fact_ticket_client_status_created_idx on public.fact_ticket (client_id, status, created_at);
create index fact_ticket_client_created_date_idx   on public.fact_ticket (client_id, created_date_key);
create index fact_ticket_open_idx                  on public.fact_ticket (client_id, department_id) where status <> 'closed';
create index fact_ticket_site_client_idx           on public.fact_ticket (site_id, client_id);
create index fact_ticket_location_site_idx         on public.fact_ticket (location_id, site_id);
create index fact_ticket_department_client_idx     on public.fact_ticket (department_id, client_id);
create index fact_ticket_raised_by_idx             on public.fact_ticket (raised_by_member_id, client_id);
create index fact_ticket_poc_idx                   on public.fact_ticket (poc_member_id, client_id);
create index fact_ticket_crew_head_idx             on public.fact_ticket (crew_head_member_id, client_id);
create index fact_ticket_created_date_idx          on public.fact_ticket (created_date_key);
create index fact_ticket_closed_date_idx           on public.fact_ticket (closed_date_key) where closed_date_key is not null;

create index fact_crew_offer_ticket_idx         on public.fact_crew_offer (ticket_id, client_id, department_id);
create index fact_crew_offer_member_idx         on public.fact_crew_offer (member_id, client_id);
create index fact_crew_offer_member_time_idx    on public.fact_crew_offer (member_id, offered_at);
create index fact_crew_offer_pending_idx        on public.fact_crew_offer (member_id) where status = 'offered';
create index fact_crew_offer_client_date_idx    on public.fact_crew_offer (client_id, offered_date_key);
create index fact_crew_offer_date_idx           on public.fact_crew_offer (offered_date_key);

create index fact_crew_assignment_ticket_idx    on public.fact_crew_assignment (ticket_id, client_id, department_id);
create index fact_crew_assignment_member_idx    on public.fact_crew_assignment (member_id, client_id);
create index fact_crew_assignment_offer_idx     on public.fact_crew_assignment (offer_id, ticket_id);
create index fact_crew_assignment_client_date_idx on public.fact_crew_assignment (client_id, joined_date_key);
create index fact_crew_assignment_date_idx      on public.fact_crew_assignment (joined_date_key);

create index fact_ticket_event_ticket_idx       on public.fact_ticket_event (ticket_id, client_id, created_at);
create index fact_ticket_event_actor_idx        on public.fact_ticket_event (actor_member_id, client_id);
create index fact_ticket_event_client_date_idx  on public.fact_ticket_event (client_id, date_key);
create index fact_ticket_event_date_idx         on public.fact_ticket_event (date_key);

create index fact_ticket_review_ticket_idx      on public.fact_ticket_review (ticket_id, client_id);
create index fact_ticket_review_reviewer_idx    on public.fact_ticket_review (reviewer_member_id, client_id);
create index fact_ticket_review_client_date_idx on public.fact_ticket_review (client_id, date_key);
create index fact_ticket_review_date_idx        on public.fact_ticket_review (date_key);

create index ticket_dependency_parent_idx       on public.ticket_dependency (parent_ticket_id, client_id);
create index ticket_dependency_child_idx        on public.ticket_dependency (child_ticket_id, client_id);
create index report_key_ticket_idx              on public.report_key (ticket_id, client_id);
create index notification_member_idx            on public.notification (member_id, client_id);
create index notification_unread_idx            on public.notification (member_id, sent_at) where read_at is null;
create index notification_ticket_idx            on public.notification (ticket_id, client_id);

-- ---------------------------------------------------------------------------
-- 6. Security: RLS everywhere; least privilege for the API roles.
-- ---------------------------------------------------------------------------
alter table public.dim_date             enable row level security;
alter table public.dim_client           enable row level security;
alter table public.dim_site             enable row level security;
alter table public.dim_location         enable row level security;
alter table public.dim_department       enable row level security;
alter table public.department_sla       enable row level security;
alter table public.dim_member           enable row level security;
alter table public.founder              enable row level security;
alter table public.fact_ticket          enable row level security;
alter table public.fact_crew_offer      enable row level security;
alter table public.fact_crew_assignment enable row level security;
alter table public.fact_ticket_event    enable row level security;
alter table public.fact_ticket_review   enable row level security;
alter table public.ticket_dependency    enable row level security;
alter table public.report_key           enable row level security;
alter table public.notification         enable row level security;
alter table public.conversation_state   enable row level security;

-- Signed-out visitors get nothing. Signed-in users may only read (rows filtered
-- by the step-2 policies); every write goes through the backend's service role.
revoke all on all tables in schema public from anon;
revoke insert, update, delete, truncate, references, trigger on all tables in schema public from authenticated;
revoke all on all sequences in schema public from anon, authenticated;
alter default privileges for role postgres in schema public revoke all on tables from anon;
alter default privileges for role postgres in schema public revoke all on sequences from anon;
