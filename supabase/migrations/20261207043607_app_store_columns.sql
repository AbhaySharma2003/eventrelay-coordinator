-- Build step 4b: the columns the Python store (eventrelay/store.py) needs that
-- the v5 star schema did not have yet. Nothing is renamed or dropped.
--
-- An app "event" is one dim_client with one dim_site. The site carries the
-- event's objective and who closes tickets (POC) or runs the event (organizer).

alter table public.dim_site
    add column objective            text not null default '',
    add column is_synthetic         boolean not null default false,
    add column organizer_member_id  bigint,
    add column poc_member_id        bigint,
    add constraint dim_site_organizer_fk foreign key (organizer_member_id, client_id)
        references public.dim_member (id, client_id),
    add constraint dim_site_poc_fk foreign key (poc_member_id, client_id)
        references public.dim_member (id, client_id);

create index dim_site_organizer_idx on public.dim_site (organizer_member_id, client_id);
create index dim_site_poc_idx       on public.dim_site (poc_member_id, client_id);

-- A problem for several departments is a parent ticket (no crew of its own)
-- that closes when all of its child tickets close. A ticket blocked by a
-- prerequisite remembers which status to go back to. The follow-up deadline
-- starts when the crew head accepts; it is not an arrival promise.
alter table public.fact_ticket
    add column is_parent         boolean not null default false,
    add column resume_status     text check (resume_status in ('forming_crew', 'in_progress')),
    add column follow_up_due_at  timestamptz,
    add constraint fact_ticket_parent_has_no_crew check (not is_parent or crew_size_target = 0),
    add constraint fact_ticket_resume_only_when_blocked check (resume_status is null or status = 'blocked');

-- Each person is offered at most one role per ticket (the app relies on it).
create unique index fact_crew_offer_once_per_member on public.fact_crew_offer (ticket_id, member_id);
