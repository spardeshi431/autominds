"""Black-box tests. Requires `requests` and pytest; BASE_URL points at the running service."""
import os

import requests

BASE = os.environ["BASE_URL"].rstrip("/")


def shorten(url):
    return requests.post(f"{BASE}/shorten", json={"url": url}, timeout=10)


def test_shorten_returns_code():
    r = shorten("https://example.com/a")
    assert r.status_code in (200, 201)
    assert r.json()["code"]


def test_redirect_302_with_location():
    code = shorten("https://example.com/redir").json()["code"]
    r = requests.get(f"{BASE}/{code}", allow_redirects=False, timeout=10)
    assert r.status_code == 302
    assert r.headers["Location"] == "https://example.com/redir"


def test_unknown_code_404():
    assert requests.get(f"{BASE}/zzzz-nope", allow_redirects=False, timeout=10).status_code == 404
    assert requests.get(f"{BASE}/stats/zzzz-nope", timeout=10).status_code == 404


def test_stats_count_hits():
    code = shorten("https://example.com/stats").json()["code"]
    assert requests.get(f"{BASE}/stats/{code}", timeout=10).json() == {"hits": 0}
    for _ in range(3):
        requests.get(f"{BASE}/{code}", allow_redirects=False, timeout=10)
    assert requests.get(f"{BASE}/stats/{code}", timeout=10).json() == {"hits": 3}


def test_different_urls_get_different_codes():
    a = shorten("https://example.com/one").json()["code"]
    b = shorten("https://example.com/two").json()["code"]
    assert a != b


def test_missing_url_is_400():
    r = requests.post(f"{BASE}/shorten", json={}, timeout=10)
    assert r.status_code == 400


def test_cr_rejects_non_http_schemes():
    for bad in ["ftp://example.com/x", "javascript:alert(1)", "not a url", "file:///etc/passwd"]:
        assert shorten(bad).status_code == 400, bad


def test_cr_accepts_http_and_https():
    assert shorten("http://example.com/plain").status_code in (200, 201)
    assert shorten("https://example.com/secure").status_code in (200, 201)
