-- AI News Agent — Supabase schema (Phase 1: history + duplicate detection)
-- Run this once in the Supabase SQL editor for your project.
-- The bot connects with the service-role key from GitHub Actions secrets,
-- so no public/anon access is granted here.

create extension if not exists pgcrypto;

create table if not exists public.news_items (
    id              uuid primary key default gen_random_uuid(),
    fingerprint     text not null unique,
    source          text not null,
    title           text not null,
    link            text not null default '',
    summary         text not null default '',
    burmese_title   text not null default '',
    market_relevant boolean not null default false,
    category        text not null default 'other',
    sentiment       text not null default 'unclear',
    importance      integer not null default 1 check (importance between 1 and 3),
    impact          text not null default '',
    telegram_sent   boolean not null default false,
    published_at_text text not null default '',
    created_at      timestamptz not null default now(),
    updated_at      timestamptz not null default now()
);

create index if not exists news_items_created_at_idx
    on public.news_items (created_at desc);

create index if not exists news_items_source_created_idx
    on public.news_items (source, created_at desc);

create index if not exists news_items_link_idx
    on public.news_items (link);

-- Keep updated_at current on upsert.
create or replace function public.touch_news_items_updated_at()
returns trigger
language plpgsql
as $$
begin
    new.updated_at = now();
    return new;
end;
$$;

drop trigger if exists news_items_touch_updated_at on public.news_items;
create trigger news_items_touch_updated_at
    before update on public.news_items
    for each row execute function public.touch_news_items_updated_at();

-- Row Level Security on, with no anon/authenticated policies:
-- only the service-role key (used by the bot) can read/write.
alter table public.news_items enable row level security;
