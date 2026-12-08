"""Complete Strong's emailed MFA challenge without a human.

When /auth/login answers MFA_REQUIRED, Strong emails a 6-digit code. This
module reads that code from a mailbox over IMAP and submits it to the same web
form the app opens, so the next login with this deviceId succeeds.

Configured entirely by environment variables (GitHub Actions secrets in CI):

    MFA_IMAP_USER       mailbox login (e.g. a Gmail address)
    MFA_IMAP_PASSWORD   an app password for that mailbox, NOT the account password
    MFA_IMAP_HOST       optional, default imap.gmail.com
    MFA_IMAP_FOLDER     optional, default INBOX
"""
from __future__ import annotations

import email
import imaplib
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from email.message import Message
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlparse

import requests

log = logging.getLogger(__name__)

SENDER = "noreply@strongapp.io"
SUBJECT = "Strong Verification Code"
CODE_RE = re.compile(r"verification code is:\s*(\d{6})", re.IGNORECASE)

AUTH_BASE = "https://auth.strongapp.com"
APP_REDIRECT = "strongapp://auth-challenge-callback"

# Emails dated slightly before the login attempt are still accepted, to allow
# for clock skew between GitHub's runner and the mail server.
CLOCK_SKEW = timedelta(seconds=60)


class MFAError(RuntimeError):
    pass


def configured() -> bool:
    return bool(os.environ.get("MFA_IMAP_USER") and os.environ.get("MFA_IMAP_PASSWORD"))


# --------------------------------------------------------------- read the code

def wait_for_code(since: datetime, timeout: int = 180, interval: int = 10) -> str:
    """Poll the mailbox until a Strong code sent after ``since`` arrives."""
    user = os.environ["MFA_IMAP_USER"]
    password = os.environ["MFA_IMAP_PASSWORD"]
    # `or`, not a .get() default: an unset Actions variable arrives as "".
    host = os.environ.get("MFA_IMAP_HOST") or "imap.gmail.com"
    folder = os.environ.get("MFA_IMAP_FOLDER") or "INBOX"

    deadline = time.monotonic() + timeout
    while True:
        code = _check_mailbox(host, user, password, folder, since)
        if code:
            _mask(code)
            log.info("Found the verification code email.")
            return code
        if time.monotonic() >= deadline:
            raise MFAError(
                f"No '{SUBJECT}' email from {SENDER} arrived within {timeout}s. "
                f"Check MFA_IMAP_FOLDER ({folder}) and any filters that move it."
            )
        log.info("No code email yet; checking again in %ds.", interval)
        time.sleep(interval)


def _check_mailbox(host, user, password, folder, since: datetime) -> str | None:
    with imaplib.IMAP4_SSL(host) as imap:
        imap.login(user, password)
        status, _ = imap.select(f'"{folder}"', readonly=True)  # never marks or deletes mail
        if status != "OK":
            raise MFAError(f"Could not open mailbox folder {folder!r}.")
        day = (since - CLOCK_SKEW).strftime("%d-%b-%Y")
        status, data = imap.search(None, "FROM", f'"{SENDER}"', "SUBJECT", f'"{SUBJECT}"', "SINCE", day)
        if status != "OK" or not data or not data[0]:
            return None
        for num in reversed(data[0].split()):  # newest first
            status, parts = imap.fetch(num, "(RFC822)")
            if status != "OK" or not parts or not isinstance(parts[0], tuple):
                continue
            code = code_from_message(email.message_from_bytes(parts[0][1]), since)
            if code:
                return code
    return None


def code_from_message(msg: Message, since: datetime) -> str | None:
    """Return the code if this email is a Strong code sent after ``since``.

    Strong reuses one challenge id for days, so an older email can hold a code
    that no longer works. Only mail dated after this login attempt counts.
    """
    try:
        sent = parsedate_to_datetime(msg["Date"])
    except (TypeError, ValueError):
        return None
    if sent.tzinfo is None:
        sent = sent.replace(tzinfo=timezone.utc)
    if sent < since - CLOCK_SKEW:
        return None
    match = CODE_RE.search(_text_of(msg))
    return match.group(1) if match else None


def _text_of(msg: Message) -> str:
    chunks = []
    for part in msg.walk() if msg.is_multipart() else [msg]:
        if part.get_content_type() not in ("text/plain", "text/html"):
            continue
        payload = part.get_payload(decode=True) or b""
        text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        if part.get_content_type() == "text/html":
            text = re.sub(r"<[^>]+>", " ", text)
        chunks.append(text)
    return "\n".join(chunks)


def _mask(value: str) -> None:
    # Hide the code in public Actions logs before anything can print it.
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::add-mask::{value}", flush=True)


# ------------------------------------------------------------- submit the code

class _HiddenInputs(HTMLParser):
    def __init__(self):
        super().__init__()
        self.fields: dict[str, str] = {}

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "input" and (a.get("type") or "").lower() == "hidden" and a.get("name"):
            self.fields[a["name"]] = a.get("value") or ""


def submit_code(challenge_id: str, code: str, timeout: int = 30) -> None:
    """Post the code to Strong's verify form, the way the app's web view does.

    The form is ASP.NET MVC: GET it first for the anti-forgery token (a hidden
    field plus a cookie), then POST Code, ChallengeId, RedirectUrl and the token
    as application/x-www-form-urlencoded.
    """
    url = f"{AUTH_BASE}/auth/mfa/{challenge_id}"
    params = {"redirectUrl": APP_REDIRECT}
    web = requests.Session()
    web.headers["Accept"] = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"

    page = web.get(url, params=params, timeout=timeout)
    if page.status_code >= 400:
        raise MFAError(f"Verify page returned {page.status_code}.")
    parser = _HiddenInputs()
    parser.feed(page.text)
    token = parser.fields.get("__RequestVerificationToken")
    if not token:
        raise MFAError(
            "Verify page had no __RequestVerificationToken; the challenge may have "
            "expired or the page changed."
        )

    form = {
        **parser.fields,
        "Code": code,
        "ChallengeId": challenge_id,
        "RedirectUrl": APP_REDIRECT,
        "__RequestVerificationToken": token,
    }
    resp = web.post(url, params=params, data=form, allow_redirects=False, timeout=timeout)
    if resp.status_code >= 400:
        raise MFAError(f"Verify POST returned {resp.status_code}.")

    # The app learns the outcome from a strongapp:// callback, either in a
    # Location header or in the returned page. Log only its parameter NAMES:
    # the values may be credentials, and these logs are public.
    body = resp.text or ""
    callback = resp.headers.get("Location", "")
    if not callback.startswith("strongapp:"):
        if 'id="verifyForm"' in body:
            # The code form came back (it carries strongapp:// in a hidden
            # RedirectUrl field, so check this first): the code was not accepted.
            raise MFAError("Strong showed the code form again; the code was rejected or expired.")
        found = re.search(r"strongapp://[^\"'<>\s]+", body)
        callback = found.group(0) if found else ""
    if callback:
        keys = sorted(parse_qs(urlparse(callback).query))
        log.info("Verify accepted (HTTP %d); callback params: %s", resp.status_code, keys or "none")
    else:
        log.info("Verify POST returned HTTP %d with no app callback.", resp.status_code)


def complete_challenge(challenge_id: str, since: datetime) -> None:
    code = wait_for_code(since)
    submit_code(challenge_id, code)


def now() -> datetime:
    return datetime.now(timezone.utc)
