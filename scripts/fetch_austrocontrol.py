#!/usr/bin/env python3
"""Holt die Austrocontrol-Flugwetter-Prognose und schreibt forecast.json."""

from __future__ import annotations

import datetime as dt
import html
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from http.cookiejar import CookieJar
from pathlib import Path

TARGET_URL = "https://www.austrocontrol.at/flugwetter/index.php?id=550&lang=de"
OUT_PATH = Path("forecast.json")
USER_AGENT = "Mozilla/5.0 (compatible; SeefeldWindDashboard/1.0)"


def build_opener(user: str | None = None, password: str | None = None) -> urllib.request.OpenerDirector:
    cj = CookieJar()
    handlers: list[urllib.request.BaseHandler] = [urllib.request.HTTPCookieProcessor(cj)]
    if user and password:
        mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        mgr.add_password(None, TARGET_URL, user, password)
        mgr.add_password(None, "https://www.austrocontrol.at/", user, password)
        handlers.append(urllib.request.HTTPBasicAuthHandler(mgr))
    return urllib.request.build_opener(*handlers)


def fetch_html(opener: urllib.request.OpenerDirector, url: str, data: dict[str, str] | None = None) -> str:
    encoded = urllib.parse.urlencode(data).encode("utf-8") if data else None
    req = urllib.request.Request(
        url,
        data=encoded,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
    )
    with opener.open(req, timeout=25) as resp:
        raw = resp.read()
        charset = resp.headers.get_content_charset() or "utf-8"
        return raw.decode(charset, errors="replace")


def extract_login_form(page_html: str, base_url: str) -> tuple[str, dict[str, str]] | None:
    form_match = re.search(r"<form\b[^>]*>(.*?)</form>", page_html, flags=re.S | re.I)
    if not form_match:
        return None
    form_tag = re.search(r"<form\b([^>]*)>", page_html, flags=re.I)
    action_match = re.search(r'action=["\']([^"\']*)["\']', form_tag.group(1) if form_tag else "", flags=re.I)
    action_url = (
        urllib.parse.urljoin(base_url, html.unescape(action_match.group(1)))
        if action_match and action_match.group(1)
        else base_url
    )

    fields: dict[str, str] = {}
    for inp in re.finditer(r"<input\b([^>]*)>", form_match.group(1), flags=re.I):
        attrs = inp.group(1)
        name_m = re.search(r'name=["\']([^"\']+)["\']', attrs, flags=re.I)
        if not name_m:
            continue
        name = name_m.group(1)
        val_m = re.search(r'value=["\']([^"\']*)["\']', attrs, flags=re.I)
        fields[name] = html.unescape(val_m.group(1)) if val_m else ""
    return action_url, fields


def strip_tags_to_text(fragment: str) -> str:
    fragment = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", " ", fragment, flags=re.S | re.I)
    fragment = re.sub(r"<br\s*/?>", "\n", fragment, flags=re.I)
    fragment = re.sub(r"</(p|div|li|tr|h[1-6]|pre)>", "\n", fragment, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", fragment)
    text = html.unescape(text)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    cleaned = "\n".join(line for line in lines if line)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def extract_forecast_text(page_html: str) -> str:
    for pattern in (
        r"<main\b[^>]*>(.*?)</main>",
        r'<div[^>]+id=["\']content["\'][^>]*>(.*?)</div>',
        r"<article\b[^>]*>(.*?)</article>",
    ):
        m = re.search(pattern, page_html, flags=re.S | re.I)
        if m:
            txt = strip_tags_to_text(m.group(1))
            if len(txt) > 120:
                return txt[:6000]
    return strip_tags_to_text(page_html)[:6000]


def load_existing_text() -> str:
    if not OUT_PATH.exists():
        return ""
    try:
        existing = json.loads(OUT_PATH.read_text(encoding="utf-8"))
        return str(existing.get("text") or "")
    except Exception:
        return ""


def write_forecast(text: str, status: str, error: str | None = None) -> None:
    payload: dict[str, object] = {
        "source": "Austrocontrol Flugwetter (id=550)",
        "url": TARGET_URL,
        "updated": dt.datetime.now(dt.timezone.utc).isoformat(),
        "status": status,
        "text": text,
    }
    if error:
        payload["error"] = error
    OUT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    user = os.environ.get("AC_USER", "").strip()
    password = os.environ.get("AC_PASS", "").strip()
    previous_text = load_existing_text()

    if not user or not password:
        msg = "Secrets AUSTROCONTROL_USER / AUSTROCONTROL_PASS fehlen."
        print(msg, file=sys.stderr)
        write_forecast(previous_text, "missing_credentials", msg)
        return 0

    opener = build_opener(user, password)
    try:
        page = fetch_html(opener, TARGET_URL)
        form = extract_login_form(page, TARGET_URL)
        if form:
            action_url, fields = form
            user_key = next((k for k in fields if re.search(r"user|login|mail|name", k, re.I)), "user")
            pass_key = next((k for k in fields if re.search(r"pass|pwd|pw", k, re.I)), "pass")
            fields[user_key] = user
            fields[pass_key] = password
            page = fetch_html(opener, action_url, data=fields)

        forecast_text = extract_forecast_text(page)
        if not forecast_text:
            raise RuntimeError("Leerer Prognosetext nach Abruf.")

        write_forecast(forecast_text, "ok")
        print(f"forecast.json aktualisiert ({len(forecast_text)} Zeichen).")
        return 0
    except (urllib.error.URLError, TimeoutError, RuntimeError, Exception) as exc:
        err = f"{type(exc).__name__}: {exc}"
        print(f"Austrocontrol-Abruf fehlgeschlagen: {err}", file=sys.stderr)
        write_forecast(previous_text, "error", err)
        # Workflow nicht hart abbrechen, damit winddata.json weiter aktualisiert wird
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
