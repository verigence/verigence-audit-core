"""Probe: is the public VAHAN dashboard reachable from a runner, and what does its form look like?"""
import re
import sys

import requests

URL = "https://vahan.parivahan.gov.in/vahan4dashboard/vahan/view/reportview.xhtml"
s = requests.Session()
s.headers.update({"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
                  "Accept-Language": "en-IN,en;q=0.9"})
try:
    r = s.get(URL, timeout=60)
except Exception as exc:  # noqa: BLE001
    print("PROBE_FAILED", type(exc).__name__, str(exc)[:300])
    sys.exit(0)
html = r.text
print("STATUS", r.status_code, "LEN", len(html), "COOKIES", list(s.cookies.keys()))
print("VIEWSTATE", bool(re.search(r'name="javax.faces.ViewState"', html)))
for m in re.finditer(r'<select[^>]*id="([^"]+)"[^>]*>(.*?)</select>', html, re.S):
    opts = re.findall(r'<option value="([^"]*)"[^>]*>([^<]*)</option>', m.group(2))
    print("SELECT", m.group(1), len(opts), opts[:6], "...", [o for o in opts if "disha" in o[1] or "Maker" in o[1] or "Month" in o[1] or "2026" in o[1]][:6])
for m in re.finditer(r'<button[^>]*id="([^"]+)"[^>]*>', html):
    print("BUTTON", m.group(0)[:260])
for m in re.finditer(r'<form[^>]*>', html):
    print("FORM", m.group(0)[:200])
print("TITLE", re.findall(r"<title>(.*?)</title>", html, re.S)[:1])
