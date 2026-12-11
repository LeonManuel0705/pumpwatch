select cron.unschedule(jobname) from cron.job
where jobname in ('pumpwatch-caps-fetch', 'pumpwatch-caps-ingest');

-- pg_cron runs in UTC: 15:31 UTC is after the 16:00 publication deadline in both CET and CEST
select cron.schedule('pumpwatch-caps-fetch',  '31 8,15,20 * * *', $$select public.fetch_cap_sources()$$);
select cron.schedule('pumpwatch-caps-ingest', '34 8,15,20 * * *', $$select public.ingest_cap_snapshots()$$);
