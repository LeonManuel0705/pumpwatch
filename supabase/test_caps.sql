\set ON_ERROR_STOP on
\pset pager off

truncate cap_sources, cap_pending;
truncate cap_snapshots restart identity;
truncate net._http_response;
truncate net.sent_requests restart identity;

select assert_eq(fetch_cap_sources(), 0, 'without a source nothing is fetched');
select assert_eq((select count(*)::integer from net.sent_requests), 0, 'and no request goes out');
select assert_eq((select active_sources from cap_health), 0::bigint, 'the health view shows no source');

insert into cap_sources (url) values ('https://example.org/caps');
insert into cap_sources (url, active) values ('https://example.org/old', false);

select assert_eq(fetch_cap_sources(), 1, 'only the active source is fetched');
select assert_eq((select url from net.sent_requests where id = 1), 'https://example.org/caps', 'the request goes to the source');
select assert_eq((select headers ->> 'User-Agent' from net.sent_requests where id = 1),
    'pumpwatch/1.0 (research project; non-commercial)', 'the request identifies itself');
select assert_eq((select request_id from cap_pending), 1::bigint, 'the request is remembered');

select assert_eq(fetch_cap_sources(), 0, 'a source still in flight is not fetched twice');
select assert_eq((select count(*)::integer from cap_snapshots), 0, 'a response still in flight is not written off');

insert into net._http_response (id, status_code, content) values (1, 200, '<p>E10 1,899</p>');
select assert_eq(ingest_cap_snapshots(), 1, 'the response is ingested');
select assert_eq((select content from cap_snapshots where id = 1), '<p>E10 1,899</p>', 'the first body is stored');
select assert_eq((select error from cap_snapshots where id = 1), null::text, 'a good response has no error');
select assert_eq((select count(*)::integer from cap_pending), 0, 'the pending request is cleared');
select assert_eq((select count(*)::integer from net._http_response), 0, 'the pg_net row is cleared');

select fetch_cap_sources();
insert into net._http_response (id, status_code, content) values (2, 200, '<p>E10 1,899</p>');
select ingest_cap_snapshots();
select assert_eq((select content from cap_snapshots where id = 2), null::text, 'an unchanged body is not stored again');
select assert_eq((select content_hash from cap_snapshots where id = 2),
    (select content_hash from cap_snapshots where id = 1), 'but its hash is');

select fetch_cap_sources();
insert into net._http_response (id, status_code, content) values (3, 200, '<p>E10 1,919</p>');
select ingest_cap_snapshots();
select assert_eq((select content from cap_snapshots where id = 3), '<p>E10 1,919</p>', 'a changed body is stored');

select fetch_cap_sources();
insert into net._http_response (id, status_code, content) values (4, 404, 'not found');
select ingest_cap_snapshots();
select assert_eq((select error from cap_snapshots where id = 4), 'HTTP 404', 'an HTTP error is recorded');
select assert_eq((select content from cap_snapshots where id = 4), null::text, 'an error page is not stored');

select fetch_cap_sources();
insert into net._http_response (id, timed_out) values (5, true);
select ingest_cap_snapshots();
select assert_eq((select error from cap_snapshots where id = 5), 'request timed out', 'a timeout is recorded');

select fetch_cap_sources();
update cap_pending set sent_at = now() - interval '20 minutes';
select ingest_cap_snapshots();
select assert_eq((select error from cap_snapshots where id = 6), 'no response arrived', 'a lost response is written off');

select assert_eq((select active_sources from cap_health), 1::bigint, 'the health view counts active sources');
select assert_eq((select last_error from cap_health), 'no response arrived', 'the health view shows the latest error');
select assert_eq((select versions from cap_health), 2::bigint, 'the health view counts distinct page versions');
select assert_eq((select last_success from cap_health),
    (select requested_at from cap_snapshots where id = 3), 'the health view shows the last good fetch');

select assert_eq(has_function_privilege('anon', 'public.fetch_cap_sources()', 'execute'),
    false, 'anon cannot fire requests');
select assert_eq(has_function_privilege('anon', 'public.ingest_cap_snapshots(interval)', 'execute'),
    false, 'anon cannot ingest');
select assert_eq(has_table_privilege('anon', 'public.cap_sources', 'select,insert,update,delete'),
    false, 'anon cannot see or change the sources');
select assert_eq(has_table_privilege('anon', 'public.cap_snapshots', 'select,insert,update,delete'),
    false, 'anon cannot see or change the snapshots');
select assert_eq(has_table_privilege('anon', 'public.cap_pending', 'select'), false, 'anon cannot see pending requests');
select assert_eq(has_table_privilege('anon', 'public.cap_health', 'select'), true, 'anon can read the cap health view');

select 'all cap checks passed' as result;
