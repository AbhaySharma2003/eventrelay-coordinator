-- EventRelay core schema (build plan step 1).
-- Design: docs/plans/2026-12-03-supabase-database-design-plan.md (v4)
-- Plan:   docs/plans/2026-12-04-supabase-build-plan.md
--
-- Every fact is stored once. Metrics are derived in views (step 2), never stored.
-- Text primary keys (C001, M011, T-1001, ER-XXXXXXXX) match the current store.
-- Composite foreign keys on (id, client_id) stop rows from one client pointing
-- at another client's sites, departments or members.
-- RLS is enabled on every table; with no policies yet, only the backend's
-- service role can read or write. Step 2 adds read policies and the views.

-- ---------------------------------------------------------------------------
-- Clients, sites, departments, people
-- ---------------------------------------------------------------------------

create table public.clients (
    id            text primary key,
    name          text not null,
    sector        text,
    size_band     text,
    plan          text not null default 'starter' check (plan in ('starter', 'pro', 'enterprise')),
    onboarded_at  date not null default current_date,
    status        text not null default 'onboarding' check (status in ('onboarding', 'active', 'paused', 'churned')),
    created_at    timestamptz not null default now()
);

create table public.sites (
    id           text primary key,
    client_id    text not null references public.clients (id),
    name         text not null,
    site_type    text not null default 'plant' check (site_type in ('plant', 'venue', 'event', 'warehouse', 'office', 'other')),
    -- Operating conditions of the site (decided 2026-12-04).
    environment  text not null default 'standard' check (environment in ('hazardous', 'standard')),
    city         text,
    starts_at    timestamptz,
    ends_at      timestamptz,
    created_at   timestamptz not null default now(),
    unique (id, client_id),
    unique (client_id, name),
    check (ends_at is null or starts_at is null or ends_at >= starts_at)
);

create table public.site_locations (
    site_id   text not null references public.sites (id),
    name      text not null,
    aliases   jsonb not null default '[]'::jsonb check (jsonb_typeof(aliases) = 'array'),
    position  integer not null default 0,
    primary key (site_id, name)
);

create table public.departments (
    id                          text primary key,
    client_id                   text not null references public.clients (id),
    name                        text not null,
    handles                     text not null default '',
    keywords                    jsonb not null default '[]'::jsonb check (jsonb_typeof(keywords) = 'array'),
    -- Fallback SLA when department_sla has no row for the ticket's priority.
    sla_minutes                 integer not null default 240 check (sla_minutes > 0),
    -- Crew members offered per ticket, in addition to the one crew head.
    default_crew_size           integer not null default 3 check (default_crew_size between 0 and 50),
    offer_timeout_seconds       integer not null default 300 check (offer_timeout_seconds > 0),
    resolution_timeout_seconds  integer not null default 3600 check (resolution_timeout_seconds > 0),
    -- Crew-head offers tried before the ticket is escalated to the POC.
    max_head_attempts           integer not null default 3 check (max_head_attempts > 0),
    created_at                  timestamptz not null default now(),
    unique (id, client_id),
    unique (client_id, name)
);

create table public.department_sla (
    department_id   text not null references public.departments (id),
    priority        text not null check (priority in ('low', 'medium', 'high', 'critical')),
    target_minutes  integer not null check (target_minutes > 0),
    primary key (department_id, priority)
);

create table public.members (
    id             text primary key,
    client_id      text not null references public.clients (id),
    -- Home department. Null for client admins, POCs and reporters outside a crew.
    department_id  text,
    auth_user_id   uuid unique references auth.users (id) on delete set null,
    full_name      text not null,
    job_title      text,
    role           text not null check (role in ('client_admin', 'poc', 'worker', 'reporter')),
    -- Eligible to be offered the crew-head role on a ticket.
    can_lead       boolean not null default false,
    skills         jsonb not null default '[]'::jsonb check (jsonb_typeof(skills) = 'array'),
    rank           integer not null default 0,
    availability   text not null default 'off' check (availability in ('on_shift', 'off', 'busy')),
    created_at     timestamptz not null default now(),
    unique (id, client_id),
    foreign key (department_id, client_id) references public.departments (id, client_id),
    check (role = 'worker' or not can_lead),
    check (role <> 'worker' or department_id is not null)
);

-- Founder (EventRelay staff) accounts. They see every client in v_founder_overview.
create table public.founders (
    auth_user_id  uuid primary key references auth.users (id) on delete cascade,
    full_name     text not null,
    added_at      timestamptz not null default now()
);

-- ---------------------------------------------------------------------------
-- Tickets and crew formation
-- ---------------------------------------------------------------------------

create table public.tickets (
    id                 text primary key,
    client_id          text not null references public.clients (id),
    site_id            text not null,
    department_id      text not null,
    raised_by          text not null,
    poc_id             text,
    -- Maintained by a trigger from ticket_crew; the app never writes it directly.
    crew_head_id       text,
    -- Crew members wanted on this ticket, in addition to the head.
    crew_size_target   integer not null default 3 check (crew_size_target between 0 and 50),
    title              text not null,
    category           text,
    location           text not null,
    priority           text not null default 'medium' check (priority in ('low', 'medium', 'high', 'critical')),
    status             text not null default 'forming_crew'
                       check (status in ('forming_crew', 'in_progress', 'awaiting_poc', 'closed', 'blocked')),
    version            integer not null default 1 check (version > 0),
    created_at         timestamptz not null default now(),
    updated_at         timestamptz not null default now(),
    started_at         timestamptz,   -- crew head accepted; work begins
    crew_formed_at     timestamptz,   -- metric only: target crew size reached
    crew_resolved_at   timestamptz,   -- crew head marked it resolved
    closed_at          timestamptz,   -- POC verified and closed it
    sla_due_at         timestamptz,
    escalated_at       timestamptz,
    escalation_reason  text,
    completion_note    text,
    reopen_count       integer not null default 0 check (reopen_count >= 0),
    root_cause         text,
    foreign key (site_id, client_id)       references public.sites (id, client_id),
    foreign key (site_id, location)        references public.site_locations (site_id, name),
    foreign key (department_id, client_id) references public.departments (id, client_id),
    foreign key (raised_by, client_id)     references public.members (id, client_id),
    foreign key (poc_id, client_id)        references public.members (id, client_id),
    foreign key (crew_head_id, client_id)  references public.members (id, client_id),
    check ((status = 'closed') = (closed_at is not null)),
    check (status <> 'awaiting_poc' or crew_resolved_at is not null),
    check (status <> 'in_progress' or started_at is not null),
    check (escalation_reason is null or escalated_at is not null)
);

create table public.ticket_offers (
    id             bigint generated always as identity primary key,
    ticket_id      text not null references public.tickets (id),
    member_id      text not null references public.members (id),
    offered_role   text not null check (offered_role in ('crew_head', 'crew_member')),
    status         text not null default 'offered'
                   check (status in ('offered', 'accepted', 'rejected', 'expired', 'withdrawn')),
    offered_at     timestamptz not null default now(),
    expires_at     timestamptz,
    responded_at   timestamptz,
    reject_reason  text,
    -- Only a real answer (accepted / rejected) has a response time.
    check ((status in ('accepted', 'rejected')) = (responded_at is not null)),
    check (reject_reason is null or status = 'rejected'),
    check (expires_at is null or expires_at > offered_at)
);

-- The crew of one ticket: one crew head plus crew members.
create table public.ticket_crew (
    id           bigint generated always as identity primary key,
    ticket_id    text not null references public.tickets (id),
    member_id    text not null references public.members (id),
    role         text not null check (role in ('crew_head', 'crew_member')),
    offer_id     bigint references public.ticket_offers (id),
    joined_at    timestamptz not null default now(),
    released_at  timestamptz,
    check (released_at is null or released_at >= joined_at)
);

create table public.notifications (
    id         bigint generated always as identity primary key,
    member_id  text not null references public.members (id),
    ticket_id  text references public.tickets (id),
    type       text not null check (type in ('crew_offer', 'role_confirmed', 'reminder', 'escalation', 'ticket_update')),
    message    text not null,
    sent_at    timestamptz not null default now(),
    read_at    timestamptz,
    check (read_at is null or read_at >= sent_at)
);

-- Append-only audit log; doubles as the crew logbook.
create table public.ticket_events (
    id           bigint generated always as identity primary key,
    ticket_id    text not null references public.tickets (id),
    actor_id     text not null,   -- a member id, 'system', or a founder label
    event_type   text not null,
    from_status  text,
    to_status    text,
    version      integer,
    details      jsonb not null default '{}'::jsonb,
    created_at   timestamptz not null default now()
);

-- A two-department problem = a parent ticket plus one child ticket per department.
create table public.ticket_dependencies (
    parent_id   text not null references public.tickets (id),
    child_id    text not null references public.tickets (id),
    created_at  timestamptz not null default now(),
    primary key (parent_id, child_id),
    check (parent_id <> child_id)
);

-- Duplicate-safe reporting: the same request from the same reporter maps to one ticket.
create table public.report_keys (
    client_id     text not null references public.clients (id),
    reporter_id   text not null,
    key_hash      text not null,
    request_hash  text not null,
    ticket_id     text not null references public.tickets (id),
    created_at    timestamptz not null default now(),
    primary key (client_id, reporter_id, key_hash)
);

create table public.ticket_reviews (
    ticket_id    text not null references public.tickets (id),
    reviewer_id  text not null references public.members (id),
    rating       smallint not null check (rating between 1 and 5),
    comment      text,
    created_at   timestamptz not null default now(),
    primary key (ticket_id, reviewer_id)
);

-- Chat state per actor (replaces data/conversations.db).
create table public.conversation_state (
    client_id   text not null references public.clients (id),
    actor       text not null,
    state       jsonb not null default '{}'::jsonb,
    updated_at  timestamptz not null default now(),
    primary key (client_id, actor)
);

-- ---------------------------------------------------------------------------
-- Rules the database enforces
-- ---------------------------------------------------------------------------

-- At most ONE active crew head per ticket.
create unique index ticket_crew_one_active_head
    on public.ticket_crew (ticket_id) where role = 'crew_head' and released_at is null;
-- A person is on a ticket's active crew at most once.
create unique index ticket_crew_one_active_seat
    on public.ticket_crew (ticket_id, member_id) where released_at is null;
-- At most one open crew-head offer per ticket.
create unique index ticket_offers_one_open_head_offer
    on public.ticket_offers (ticket_id) where offered_role = 'crew_head' and status = 'offered';
-- At most one open offer per person per ticket.
create unique index ticket_offers_one_open_offer_per_member
    on public.ticket_offers (ticket_id, member_id) where status = 'offered';

-- Offers and crew seats: the person must be a worker in the ticket's client and
-- department, and the crew-head role needs can_lead.
create function public.check_ticket_member() returns trigger
language plpgsql set search_path = '' as $$
declare
    t record;
    m record;
    wanted_role text;
begin
    select client_id, department_id into t from public.tickets where id = new.ticket_id;
    select client_id, department_id, role, can_lead into m from public.members where id = new.member_id;
    if t.client_id is distinct from m.client_id or t.department_id is distinct from m.department_id then
        raise exception 'member % is not in the department of ticket %', new.member_id, new.ticket_id
            using errcode = '23514';
    end if;
    if m.role <> 'worker' then
        raise exception 'member % is a %, not a worker', new.member_id, m.role using errcode = '23514';
    end if;
    -- ticket_offers has offered_role, ticket_crew has role.
    wanted_role := coalesce(to_jsonb(new) ->> 'offered_role', to_jsonb(new) ->> 'role');
    if wanted_role = 'crew_head' and not m.can_lead then
        raise exception 'member % cannot lead a crew (can_lead is false)', new.member_id using errcode = '23514';
    end if;
    return new;
end $$;

create trigger ticket_offers_check_member before insert or update of ticket_id, member_id, offered_role
    on public.ticket_offers for each row execute function public.check_ticket_member();
create trigger ticket_crew_check_member before insert or update of ticket_id, member_id, role
    on public.ticket_crew for each row execute function public.check_ticket_member();

-- tickets.crew_head_id mirrors the active crew head in ticket_crew.
create function public.sync_ticket_crew_head() returns trigger
language plpgsql set search_path = '' as $$
declare
    affected text;
begin
    -- NEW is null on DELETE and OLD is null on INSERT.
    foreach affected in array array[old.ticket_id, new.ticket_id] loop
        continue when affected is null;
        if (old.role = 'crew_head' and old.ticket_id = affected)
           or (new.role = 'crew_head' and new.ticket_id = affected) then
            update public.tickets t
               set crew_head_id = (select c.member_id from public.ticket_crew c
                                    where c.ticket_id = affected and c.role = 'crew_head' and c.released_at is null)
             where t.id = affected
               and t.crew_head_id is distinct from (select c.member_id from public.ticket_crew c
                                    where c.ticket_id = affected and c.role = 'crew_head' and c.released_at is null);
        end if;
    end loop;
    return null;
end $$;

create trigger ticket_crew_sync_head after insert or update or delete
    on public.ticket_crew for each row execute function public.sync_ticket_crew_head();

create function public.guard_ticket_crew_head() returns trigger
language plpgsql set search_path = '' as $$
begin
    if new.crew_head_id is distinct from (
        select c.member_id from public.ticket_crew c
         where c.ticket_id = new.id and c.role = 'crew_head' and c.released_at is null) then
        raise exception 'tickets.crew_head_id must match the active crew head in ticket_crew (ticket %)', new.id
            using errcode = '23514';
    end if;
    return new;
end $$;

create trigger tickets_guard_crew_head before insert or update of crew_head_id
    on public.tickets for each row execute function public.guard_ticket_crew_head();

-- Parent and child tickets belong to the same client.
create function public.check_dependency_client() returns trigger
language plpgsql set search_path = '' as $$
begin
    if (select client_id from public.tickets where id = new.parent_id)
       is distinct from (select client_id from public.tickets where id = new.child_id) then
        raise exception 'linked tickets must belong to the same client' using errcode = '23514';
    end if;
    return new;
end $$;

create trigger ticket_dependencies_same_client before insert or update
    on public.ticket_dependencies for each row execute function public.check_dependency_client();

-- ticket_events is append-only.
create function public.block_event_changes() returns trigger
language plpgsql set search_path = '' as $$
begin
    raise exception 'ticket_events is append-only' using errcode = '42501';
end $$;

create trigger ticket_events_append_only before update or delete
    on public.ticket_events for each row execute function public.block_event_changes();
create trigger ticket_events_no_truncate before truncate
    on public.ticket_events for each statement execute function public.block_event_changes();

create function public.touch_updated_at() returns trigger
language plpgsql set search_path = '' as $$
begin
    new.updated_at := now();
    return new;
end $$;

create trigger tickets_touch_updated_at before update
    on public.tickets for each row execute function public.touch_updated_at();

-- ---------------------------------------------------------------------------
-- Indexes (dashboards filter by client, status and time; every FK is indexed)
-- ---------------------------------------------------------------------------

create index sites_client_idx                on public.sites (client_id);
create index departments_client_idx          on public.departments (client_id);
create index members_client_idx              on public.members (client_id);
create index members_department_avail_idx    on public.members (department_id, availability);
create index members_department_client_idx   on public.members (department_id, client_id);
create index tickets_client_status_created   on public.tickets (client_id, status, created_at);
create index tickets_department_status_idx  on public.tickets (department_id, status);
create index tickets_site_location_idx       on public.tickets (site_id, location);
create index tickets_site_client_idx         on public.tickets (site_id, client_id);
create index tickets_department_client_idx   on public.tickets (department_id, client_id);
create index tickets_raised_by_idx           on public.tickets (raised_by, client_id);
create index tickets_poc_idx                 on public.tickets (poc_id, client_id);
create index tickets_crew_head_idx           on public.tickets (crew_head_id, client_id);
create index ticket_offers_ticket_status_idx on public.ticket_offers (ticket_id, status);
create index ticket_offers_member_time_idx   on public.ticket_offers (member_id, offered_at);
create index ticket_crew_ticket_idx          on public.ticket_crew (ticket_id);
create index ticket_crew_member_idx          on public.ticket_crew (member_id);
create index ticket_crew_offer_idx           on public.ticket_crew (offer_id);
create index notifications_member_idx        on public.notifications (member_id, read_at);
create index notifications_ticket_idx        on public.notifications (ticket_id);
create index ticket_events_ticket_time_idx   on public.ticket_events (ticket_id, created_at);
create index ticket_dependencies_child_idx   on public.ticket_dependencies (child_id);
create index report_keys_ticket_idx          on public.report_keys (ticket_id);
create index ticket_reviews_reviewer_idx     on public.ticket_reviews (reviewer_id);

-- ---------------------------------------------------------------------------
-- Row Level Security: on for every table. No policies yet = service role only.
-- ---------------------------------------------------------------------------

alter table public.clients             enable row level security;
alter table public.sites               enable row level security;
alter table public.site_locations      enable row level security;
alter table public.departments         enable row level security;
alter table public.department_sla      enable row level security;
alter table public.members             enable row level security;
alter table public.founders            enable row level security;
alter table public.tickets             enable row level security;
alter table public.ticket_offers       enable row level security;
alter table public.ticket_crew         enable row level security;
alter table public.notifications       enable row level security;
alter table public.ticket_events       enable row level security;
alter table public.ticket_dependencies enable row level security;
alter table public.report_keys         enable row level security;
alter table public.ticket_reviews      enable row level security;
alter table public.conversation_state  enable row level security;

-- Trigger functions are not callable API endpoints.
revoke execute on function public.check_ticket_member(), public.sync_ticket_crew_head(),
    public.guard_ticket_crew_head(), public.check_dependency_client(),
    public.block_event_changes(), public.touch_updated_at() from public, anon, authenticated;
