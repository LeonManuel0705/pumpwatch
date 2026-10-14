import json
import os
import re
import shlex
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
STALE_AFTER_MINUTES = 30
FETCH_ATTEMPTS = 4
RETRY_DELAY_SECONDS = 30
ALERT_TITLE = "pumpwatch sammelt nicht"
TEST_ALERT = "Testalarm. So sieht es aus, wenn die Sammlung stockt."


def load_env() -> dict[str, str]:
    values = dict(os.environ)
    env_file = PROJECT_ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.partition("=")
            if sep and re.fullmatch(r"[A-Z_][A-Z0-9_]*", key.strip()):
                values.setdefault(key.strip(), value.strip().strip('"').strip("'"))
    return values


def parse_timestamp(raw: str) -> datetime:
    """PostgREST emits a variable number of fractional digits, which older fromisoformat rejects."""
    return datetime.fromisoformat(re.sub(r"\.\d+", "", raw))


def fetch_health(url: str, key: str) -> dict:
    headers = {"apikey": key, "Accept": "application/json"}
    if not key.startswith("sb_"):
        headers["Authorization"] = f"Bearer {key}"
    request = urllib.request.Request(f"{url.rstrip('/')}/rest/v1/collector_health?select=*", headers=headers)
    with urllib.request.urlopen(request, timeout=30) as response:
        rows = json.loads(response.read().decode("utf-8"))
    if not rows:
        raise RuntimeError("collector_health returned no row")
    return rows[0]


def fetch_with_retry(url: str, key: str) -> dict:
    """Right after wake or login the network is often not up yet, so connection errors get retries."""
    for attempt in range(FETCH_ATTEMPTS):
        try:
            return fetch_health(url, key)
        except urllib.error.HTTPError:
            raise
        except OSError:
            if attempt == FETCH_ATTEMPTS - 1:
                raise
            time.sleep(RETRY_DELAY_SECONDS)
    raise AssertionError("unreachable")


def internet_reachable() -> bool:
    try:
        socket.create_connection(("supabase.com", 443), timeout=10).close()
        return True
    except OSError:
        return False


def log(message: str) -> None:
    print(f"{datetime.now():%Y-%m-%d %H:%M} {message}")


def check(env: dict[str, str]) -> str | None:
    url, key = env.get("SUPABASE_URL"), env.get("SUPABASE_ANON_KEY")
    if not url or not key:
        return "SUPABASE_URL oder SUPABASE_ANON_KEY fehlt in .env"
    try:
        health = fetch_with_retry(url, key)
    except urllib.error.HTTPError as exc:
        log(f"HTTP {exc.code} from Supabase")
        return f"Supabase antwortet mit Fehler {exc.code}. Ist das Projekt pausiert? Im Dashboard nachsehen."
    except OSError as exc:
        if not internet_reachable():
            log(f"offline, check skipped ({exc})")
            return None
        log(f"Supabase unreachable while online ({exc})")
        return "Supabase ist nicht erreichbar, obwohl das Internet geht. Im Dashboard nachsehen."
    except (RuntimeError, json.JSONDecodeError) as exc:
        log(f"unexpected answer ({exc})")
        return "Supabase liefert eine unerwartete Antwort. Im Dashboard nachsehen."

    last_success = health.get("last_success")
    if not last_success:
        return f"Seit 24 Stunden kein erfolgreicher Abruf. Letzter Fehler: {health.get('last_error') or 'keiner'}"
    minutes = (datetime.now(timezone.utc) - parse_timestamp(last_success)).total_seconds() / 60
    if minutes > STALE_AFTER_MINUTES:
        return f"Letzter erfolgreicher Abruf vor {minutes:.0f} Minuten. Letzter Fehler: {health.get('last_error') or 'keiner'}"

    log(
        f"ok, last success {minutes:.0f} min ago, "
        f"{health.get('polls_last_hour')} polls in the last hour, {health.get('changes_24h')} changes in 24 h, "
        f"{health.get('failures_24h')} failures in 24 h, price table {health.get('price_table_size')}"
    )
    return None


def notify(message: str) -> None:
    subprocess.run(
        ["osascript", "-e", "on run argv", "-e",
         "display notification (item 2 of argv) with title (item 1 of argv)", "-e", "end run", ALERT_TITLE, message],
        check=False,
    )


def alert_elsewhere(command: str, message: str) -> None:
    """A Mac banner is muted by Focus and a locked screen, so alerts can also go to a phone."""
    try:
        result = subprocess.run([*shlex.split(command), ALERT_TITLE, message],
                                capture_output=True, text=True, timeout=60)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        log(f"alert command failed ({exc})")
        return
    if result.returncode != 0:
        log(f"alert command exited with {result.returncode}: {(result.stderr or result.stdout).strip()[:200]}")
    else:
        log(f"alert forwarded: {result.stdout.strip()[:200]}")


def main(argv: list[str]) -> int:
    env = load_env()
    problem = TEST_ALERT if "--test-alert" in argv else check(env)
    if problem is None:
        return 0
    log(f"PROBLEM {problem}")
    if sys.platform == "darwin":
        notify(problem)
    if env.get("PUMPWATCH_ALERT_COMMAND"):
        alert_elsewhere(env["PUMPWATCH_ALERT_COMMAND"], problem)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
