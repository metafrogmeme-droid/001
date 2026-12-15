"""`scripts/verify_deploy.sh` asks for the pattern feed the way the website does.

WHAT HAPPENED

The Patterns tab showed BadBridgeResponse. The bridge served
`/chartpatterns/feed` fine on `:8000`, but the Cloudflare tunnel's bridge rule
matched `^/(insight|patterns|lab|health)`: the request reached the tunnel's
catch-all, `http_status:404`, an empty body. Every check this script ran
passed, because the only bridge probe was `$BRIDGE_URL/health` on the box's
loopback, which never crosses the tunnel, and `/health` is in the regex.

So the script now also asks `${BOT_API_URL}/chartpatterns/feed`: the website's
own bridge address, the public tunnel origin. It passes only on a 200 with a
JSON content type.

THREE OUTCOMES, AS THE SCRIPT'S HEADER STATES

    0  verified                 1  a verdict: it failed
    3  could not be checked — NOT a verdict

An unset BOT_API_URL is 3, never a silent pass: the probe that would have caught
the outage did not run, and a clean exit would say it had. A slow answer is 3
for the same reason a slow gateway is. A refusal, a 404, an error status or a
200 that is not JSON is 1.

These drive the real script against a real socket.
"""
from __future__ import annotations

import http.server
import json
import os
import socket
import subprocess
import threading
from pathlib import Path

import pytest

from tests.test_the_ingress_list_routes_the_pattern_feed_to_the_bridge import DOC, bridge_regex

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "verify_deploy.sh"
JSON_TYPE = "application/json; charset=utf-8"


def _head7() -> str:
    return subprocess.run(["git", "-C", str(REPO), "rev-parse", "--short=7", "HEAD"],
                          capture_output=True, text=True, check=True).stdout.strip()


def _box(feed):
    """A bot box on this checkout (403 on /gateway/health, as the real one
    answers; /health with the build and a mounted gateway) whose
    /chartpatterns/feed answers ``feed``: (status, content type, body)."""
    health = json.dumps({"status": "ok", "build": f"{_head7()} (git)",
                         "gateway": "mounted", "timestamp": "t"}).encode()

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):                                # noqa: N802
            if self.path.startswith("/gateway/health"):
                status, ctype, body = 403, "application/json", b'{"error":"forbidden"}'
            elif self.path == "/chartpatterns/feed":
                status, ctype, body = feed
            else:
                status, ctype, body = 200, "application/json", health
            self.send_response(status)
            if ctype:
                self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            return

    httpd = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


def _run(box_url: str, bot_api_url, timeout: str = "20"):
    env = {k: v for k, v in os.environ.items() if k != "BOT_API_URL"}
    env.update(GATEWAY_URL=box_url, BRIDGE_URL=box_url, PROBE_TIMEOUT=timeout)
    if bot_api_url is not None:
        env["BOT_API_URL"] = bot_api_url
    return subprocess.run([str(SCRIPT), "--box-only"], capture_output=True, text=True,
                          timeout=120, env=env)


def _line(out: str, start: str) -> str:
    """The one output line about the pattern feed, by its leading word."""
    hits = [ln for ln in out.splitlines() if ln.startswith(start) and "/chartpatterns/feed" in ln]
    assert len(hits) == 1, out
    return hits[0]


@pytest.fixture
def box():
    started = []

    def make(feed):
        httpd, url = _box(feed)
        started.append(httpd)
        return url

    yield make
    for httpd in started:
        httpd.shutdown()


def test_a_json_200_through_bot_api_url_verifies_and_the_whole_box_is_clean(box):
    """Both arms: the probe can pass, and passing leaves a clean box clean."""
    url = box((200, JSON_TYPE, b'{"state":"absent","cards":[]}'))
    r = _run(url, url + "/")
    assert "OK" in _line(r.stdout, "OK"), r.stdout
    assert r.returncode == 0, r.stdout


@pytest.mark.parametrize("ctype,body", [("", b""), ("text/plain; charset=utf-8", b"404 page not found")])
def test_the_tunnels_404_is_a_failure_while_health_passes(box, ctype, body):
    """The outage itself: /health answers, and the feed gets the tunnel
    catch-all's empty 404 (or any other 404). The note quotes the rule's
    regex as the deploy doc gives it."""
    url = box((404, ctype, body))
    r = _run(url, url)
    assert "bridge answering at" in r.stdout, "the /health probe alone passes here"
    line = _line(r.stdout, "FAIL")
    assert "HTTP 404" in line, line
    regex = bridge_regex(DOC.read_text(encoding="utf-8"))
    assert regex in r.stdout, f"the note must quote the doc's rule {regex}:\n{r.stdout}"
    assert r.returncode == 1, r.stdout


@pytest.mark.parametrize("ctype", ["text/html", "text/plain", "", "application/jsonp"])
def test_a_200_that_is_not_json_is_a_failure(box, ctype):
    url = box((200, ctype, b"<html>a page, not the feed</html>"))
    r = _run(url, url)
    line = _line(r.stdout, "FAIL")
    assert "not JSON" in line, line
    assert r.returncode == 1, r.stdout


@pytest.mark.parametrize("status", [500, 502, 503, 401])
def test_an_error_status_is_a_failure_even_with_a_json_body(box, status):
    url = box((status, "application/json", b'{"state":"unavailable","error":"OSError"}'))
    r = _run(url, url)
    line = _line(r.stdout, "FAIL")
    assert f"HTTP {status}" in line, line
    assert r.returncode == 1, r.stdout


def test_an_unset_bot_api_url_is_could_not_check_never_a_pass(box):
    url = box((200, JSON_TYPE, b'{"state":"absent","cards":[]}'))
    for value in (None, ""):
        r = _run(url, value)
        line = _line(r.stdout, "UNKNOWN")
        assert "BOT_API_URL" in line, line
        assert not [ln for ln in r.stdout.splitlines()
                    if ln.startswith("OK") and "/chartpatterns/feed" in ln], r.stdout
        assert r.returncode == 3, r.stdout


def test_nothing_listening_at_bot_api_url_is_a_failure(box):
    url = box((200, JSON_TYPE, b"{}"))
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    free = s.getsockname()[1]
    s.close()
    r = _run(url, f"http://127.0.0.1:{free}")
    line = _line(r.stdout, "FAIL")
    assert "unreachable" in line, line
    assert r.returncode == 1, r.stdout


def test_a_slow_answer_is_could_not_check_not_a_failure(box):
    """Same rule as the gateway's probe: slow is not absent."""
    url = box((200, JSON_TYPE, b"{}"))
    lis = socket.socket()
    lis.bind(("127.0.0.1", 0))
    lis.listen(8)
    held = []
    stop = threading.Event()

    def stall():
        lis.settimeout(0.3)
        while not stop.is_set():
            try:
                held.append(lis.accept()[0])
            except OSError:
                pass

    t = threading.Thread(target=stall, daemon=True)
    t.start()
    try:
        r = _run(url, f"http://127.0.0.1:{lis.getsockname()[1]}", timeout="2")
        line = _line(r.stdout, "UNKNOWN")
        assert "did not answer within 2s" in line, line
        assert r.returncode == 3, r.stdout
    finally:
        stop.set()
        t.join(timeout=3)
        for c in held:
            c.close()
        lis.close()
