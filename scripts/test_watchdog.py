import json
import shlex
import socket
import sys
import tempfile
import threading
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.error import URLError

sys.path.insert(0, str(Path(__file__).resolve().parent))

import watchdog

watchdog.RETRY_DELAY_SECONDS = 0
BEFORE_CAP = date(2026, 12, 1)
DURING_CAP = date(2027, 2, 1)
watchdog.today = lambda: BEFORE_CAP

HEALTHY = {"polls_last_hour": 12, "changes_24h": 340, "failures_24h": 0,
           "price_table_size": "96 kB", "last_error": None}
CAPS_SAVED = {"active_sources": 1, "last_error": None, "versions": 3}


def minutes_ago(minutes):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


class FakeSupabase:
    def __init__(self, status=200, row=None, cap_row=None):
        self.status, self.row, self.cap_row, self.headers, self.paths = status, row, cap_row, None, []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                outer.headers = dict(self.headers)
                outer.paths.append(self.path)
                row = outer.cap_row if "/cap_health" in self.path else outer.row
                rows = [row] if row is not None else []
                body = json.dumps(rows if outer.status == 200 else {"message": "paused"}).encode()
                self.send_response(outer.status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.env = {"SUPABASE_URL": f"http://127.0.0.1:{self.server.server_port}", "SUPABASE_ANON_KEY": "sb_publishable_x"}

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def closed_port_url():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return f"http://127.0.0.1:{port}"


def test_recent_success_is_quiet():
    fake = FakeSupabase(row=dict(HEALTHY, last_success=minutes_ago(7)))
    try:
        assert watchdog.check(fake.env) is None
        assert "Authorization" not in fake.headers, "publishable keys go in the apikey header only"
    finally:
        fake.close()


def test_stale_collection_alerts():
    fake = FakeSupabase(row=dict(HEALTHY, last_success=minutes_ago(95), last_error="HTTP 503"))
    try:
        problem = watchdog.check(fake.env)
        assert problem and "vor 95 Minuten" in problem and "HTTP 503" in problem
    finally:
        fake.close()


def test_no_success_in_a_day_alerts():
    fake = FakeSupabase(row=dict(HEALTHY, last_success=None, last_error="API: apikey nicht gefunden"))
    try:
        problem = watchdog.check(fake.env)
        assert problem and "24 Stunden" in problem and "apikey" in problem
    finally:
        fake.close()


def test_supabase_error_alerts():
    fake = FakeSupabase(status=503)
    try:
        problem = watchdog.check(fake.env)
        assert problem and "Fehler 503" in problem
    finally:
        fake.close()


def test_legacy_key_also_sends_bearer():
    fake = FakeSupabase(row=dict(HEALTHY, last_success=minutes_ago(3)))
    try:
        assert watchdog.check(dict(fake.env, SUPABASE_ANON_KEY="eyJlegacy")) is None
        assert fake.headers.get("Authorization") == "Bearer eyJlegacy"
    finally:
        fake.close()


def test_offline_mac_stays_quiet():
    original = watchdog.internet_reachable
    watchdog.internet_reachable = lambda: False
    try:
        env = {"SUPABASE_URL": closed_port_url(), "SUPABASE_ANON_KEY": "sb_x"}
        assert watchdog.check(env) is None, "no network right after wake must not raise an alarm"
    finally:
        watchdog.internet_reachable = original


def test_unreachable_supabase_while_online_alerts():
    original = watchdog.internet_reachable
    watchdog.internet_reachable = lambda: True
    try:
        env = {"SUPABASE_URL": closed_port_url(), "SUPABASE_ANON_KEY": "sb_x"}
        problem = watchdog.check(env)
        assert problem and "obwohl das Internet geht" in problem
    finally:
        watchdog.internet_reachable = original


def test_network_coming_up_late_is_retried():
    original = watchdog.fetch_health
    calls = []

    def flaky(url, key):
        calls.append(1)
        if len(calls) < 3:
            raise URLError("network is unreachable")
        return dict(HEALTHY, last_success=minutes_ago(4))

    watchdog.fetch_health = flaky
    try:
        assert watchdog.check({"SUPABASE_URL": "http://x", "SUPABASE_ANON_KEY": "sb_x"}) is None
        assert len(calls) == 3
    finally:
        watchdog.fetch_health = original


def hours_ago(hours):
    return minutes_ago(hours * 60)


def check_during_cap(fake):
    watchdog.today = lambda: DURING_CAP
    try:
        return watchdog.check(fake.env)
    finally:
        watchdog.today = lambda: BEFORE_CAP


def test_cap_page_is_not_watched_before_the_cap():
    fake = FakeSupabase(row=dict(HEALTHY, last_success=minutes_ago(5)))
    try:
        assert watchdog.check(fake.env) is None
        assert not any("cap_health" in path for path in fake.paths)
    finally:
        fake.close()


def test_saved_cap_page_is_quiet():
    fake = FakeSupabase(row=dict(HEALTHY, last_success=minutes_ago(5)),
                        cap_row=dict(CAPS_SAVED, last_success=hours_ago(5)))
    try:
        assert check_during_cap(fake) is None
        assert any("cap_health" in path for path in fake.paths)
    finally:
        fake.close()


def test_missing_cap_source_alerts():
    fake = FakeSupabase(row=dict(HEALTHY, last_success=minutes_ago(5)),
                        cap_row=dict(CAPS_SAVED, active_sources=0, last_success=None))
    try:
        problem = check_during_cap(fake)
        assert problem and "keine Quelle" in problem
    finally:
        fake.close()


def test_cap_page_never_saved_alerts():
    fake = FakeSupabase(row=dict(HEALTHY, last_success=minutes_ago(5)),
                        cap_row=dict(CAPS_SAVED, last_success=None, last_error="HTTP 403"))
    try:
        problem = check_during_cap(fake)
        assert problem and "noch nie" in problem and "HTTP 403" in problem
    finally:
        fake.close()


def test_stale_cap_page_alerts():
    fake = FakeSupabase(row=dict(HEALTHY, last_success=minutes_ago(5)),
                        cap_row=dict(CAPS_SAVED, last_success=hours_ago(40), last_error="request timed out"))
    try:
        problem = check_during_cap(fake)
        assert problem and "seit 40 Stunden" in problem and "timed out" in problem
    finally:
        fake.close()


def test_missing_cap_view_alerts():
    fake = FakeSupabase(row=dict(HEALTHY, last_success=minutes_ago(5)))
    try:
        problem = check_during_cap(fake)
        assert problem and "Deckel-Sicherung" in problem
    finally:
        fake.close()


def test_missing_configuration_alerts():
    assert "fehlt" in watchdog.check({})


def recording_command(target):
    script = "import sys, pathlib; pathlib.Path(sys.argv[1]).write_text(chr(10).join(sys.argv[2:]))"
    return f"{shlex.quote(sys.executable)} -c {shlex.quote(script)} {shlex.quote(str(target))}"


def test_alert_command_gets_title_and_message():
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "alert.txt"
        watchdog.alert_elsewhere(recording_command(target), "Letzter erfolgreicher Abruf vor 95 Minuten.")
        assert target.read_text().splitlines() == ["pumpwatch sammelt nicht", "Letzter erfolgreicher Abruf vor 95 Minuten."]


def test_broken_alert_command_does_not_raise():
    watchdog.alert_elsewhere(f"{shlex.quote(sys.executable)} -c 'import sys; sys.exit(3)'", "x")
    watchdog.alert_elsewhere("/nonexistent/alert-tool", "x")
    watchdog.alert_elsewhere("unbalanced 'quote", "x")


def test_problem_and_test_alert_reach_the_alert_command():
    originals = watchdog.load_env, watchdog.notify
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "alert.txt"
        watchdog.load_env = lambda: {"PUMPWATCH_ALERT_COMMAND": recording_command(target)}
        watchdog.notify = lambda message: None
        try:
            assert watchdog.main([]) == 1
            assert "fehlt" in target.read_text()
            assert watchdog.main(["--test-alert"]) == 1
            assert target.read_text().splitlines()[1] == watchdog.TEST_ALERT
        finally:
            watchdog.load_env, watchdog.notify = originals


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for test in tests:
        test()
        print(f"  ok  {test.__name__}")
    print(f"\n{len(tests)} tests passed")
