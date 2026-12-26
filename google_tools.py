"""Google Calendar & Gmail OAuth2 tools for Desktop Robot (Gemini Live + MuseSpark).

One-time setup:
  1. Put your Google Cloud Desktop OAuth JSON in `google_credentials.json`
     (or `credentials.json` / `client_secret_*.json`) inside this folder,
     or set `GOOGLE_CREDENTIALS_FILE` in `.env`.
  2. Run `google_login()` once from `DesktopRobot_Final.ipynb` to authorize
     Calendar + Gmail and save `google_token.json`.
"""

from __future__ import annotations

import base64
import html
import json
import os
import re
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

BASE_DIR = Path(__file__).resolve().parent

GOOGLE_SCOPES = [
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.send",
]

DEFAULT_TIMEZONE = "Africa/Cairo"


# ---------------------------------------------------------------------------
# Paths, Timezone & OAuth2 Helpers
# ---------------------------------------------------------------------------
def get_google_timezone_name() -> str:
    return (os.getenv("GOOGLE_TIMEZONE") or DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE


def get_google_timezone() -> Any:
    tz_name = get_google_timezone_name()
    try:
        return ZoneInfo(tz_name)
    except Exception:
        return datetime.now().astimezone().tzinfo or timezone.utc


def get_local_time_context() -> str:
    tz = get_google_timezone()
    now = datetime.now(tz)
    return (
        f"Current local date & time: {now.strftime('%A, %Y-%m-%d %H:%M:%S %Z (UTC%z)')} "
        f"[timezone={get_google_timezone_name()}]"
    )


def resolve_credentials_file(base_dir: Path | None = None) -> Path | None:
    root = base_dir or BASE_DIR
    env_val = (os.getenv("GOOGLE_CREDENTIALS_FILE") or "").strip()
    if env_val:
        p = Path(env_val)
        if not p.is_absolute():
            p = root / p
        return p if p.exists() else None

    for name in ("google_credentials.json", "credentials.json"):
        candidate = root / name
        if candidate.exists():
            return candidate

    matches = sorted(root.glob("client_secret*.json"))
    if matches:
        return matches[0]
    return None


def resolve_token_file(base_dir: Path | None = None) -> Path:
    root = base_dir or BASE_DIR
    env_val = (os.getenv("GOOGLE_TOKEN_FILE") or "").strip()
    if env_val:
        p = Path(env_val)
        return p if p.is_absolute() else (root / p)
    return root / "google_token.json"


def google_auth_status(base_dir: Path | None = None) -> dict[str, Any]:
    creds_file = resolve_credentials_file(base_dir)
    token_file = resolve_token_file(base_dir)
    has_token_env = bool((os.getenv("GOOGLE_TOKEN_JSON") or "").strip())
    has_token = has_token_env or token_file.exists()

    if has_token:
        status = "OK"
    elif creds_file is not None:
        status = "NEEDS LOGIN (run google_login())"
    else:
        status = "OPTIONAL / ADD google_credentials.json"

    return {
        "status": status,
        "credentials_file": str(creds_file) if creds_file else None,
        "token_file": str(token_file),
        "has_token": has_token,
        "timezone": get_google_timezone_name(),
    }


def _import_google_libs() -> tuple[Any, Any, Any, Any]:
    try:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from googleapiclient.discovery import build
    except ImportError as exc:
        raise RuntimeError(
            "Google libraries are not installed in .venv. Run:\n"
            "  pip install google-api-python-client google-auth-oauthlib google-auth-httplib2"
        ) from exc
    return Request, Credentials, InstalledAppFlow, build


def _load_credentials(base_dir: Path | None = None) -> Any:
    Request, Credentials, _, _ = _import_google_libs()
    token_file = resolve_token_file(base_dir)
    token_env = (os.getenv("GOOGLE_TOKEN_JSON") or "").strip()

    creds = None
    if token_env:
        info = json.loads(token_env)
        creds = Credentials.from_authorized_user_info(info, GOOGLE_SCOPES)
    elif token_file.exists():
        creds = Credentials.from_authorized_user_file(str(token_file), GOOGLE_SCOPES)
    else:
        raise ValueError(
            "You have not signed in to Google Calendar and Gmail yet! "
            "Run google_login() once in the notebook first."
        )

    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        if not token_env:
            token_file.write_text(creds.to_json(), encoding="utf-8")

    if not creds.valid:
        raise ValueError(
            "Google session expired or missing permissions. Run google_login(force_reauth=True) again."
        )
    return creds


def _build_service(api_name: str, api_version: str, base_dir: Path | None = None) -> Any:
    _, _, _, build = _import_google_libs()
    creds = _load_credentials(base_dir=base_dir)
    return build(api_name, api_version, credentials=creds, cache_discovery=False)


def google_login(
    force_reauth: bool = False,
    port: int = 0,
    base_dir: Path | None = None,
) -> dict[str, Any]:
    """Run one-time OAuth2 browser consent for Google Calendar + Gmail and save token."""
    Request, Credentials, InstalledAppFlow, build = _import_google_libs()
    root = base_dir or BASE_DIR
    token_file = resolve_token_file(root)
    creds_file = resolve_credentials_file(root)

    creds = None
    if not force_reauth and token_file.exists():
        try:
            creds = Credentials.from_authorized_user_file(str(token_file), GOOGLE_SCOPES)
            if creds.expired and creds.refresh_token:
                creds.refresh(Request())
                token_file.write_text(creds.to_json(), encoding="utf-8")
        except Exception:
            creds = None

    if not creds or not creds.valid:
        if creds_file is None:
            raise FileNotFoundError(
                f"OAuth credentials file not found in {root}.\n"
                "Quick setup (one time only):\n"
                "1. Open https://console.cloud.google.com/ and create a Project (or select an existing one).\n"
                "2. Under APIs & Services -> Enable APIs, enable 'Google Calendar API' and 'Gmail API'.\n"
                "3. Under OAuth consent screen, choose External and add your email under Test users.\n"
                "4. Under Credentials -> Create Credentials -> OAuth client ID -> Desktop app.\n"
                f"5. Download the JSON file and save it as google_credentials.json inside: {root}\n"
                "6. Re-run google_login()."
            )

        flow = InstalledAppFlow.from_client_secrets_file(str(creds_file), GOOGLE_SCOPES)
        creds = flow.run_local_server(port=port, access_type="offline", prompt="consent")
        token_file.write_text(creds.to_json(), encoding="utf-8")

    gmail = build("gmail", "v1", credentials=creds, cache_discovery=False)
    cal = build("calendar", "v3", credentials=creds, cache_discovery=False)
    profile = gmail.users().getProfile(userId="me").execute()
    cal_meta = cal.calendars().get(calendarId=os.getenv("GOOGLE_CALENDAR_ID", "primary")).execute()

    email_addr = profile.get("emailAddress", "unknown")
    cal_tz = cal_meta.get("timeZone", get_google_timezone_name())
    print(f"Successfully connected Google account: {email_addr}")
    print(f"Calendar Timezone: {cal_tz}")
    print(f"Token saved to: {token_file}")
    return {"email": email_addr, "timezone": cal_tz, "token_file": str(token_file)}


# ---------------------------------------------------------------------------
# Date / Time & Email Parsing Utilities
# ---------------------------------------------------------------------------
def _is_date_only(value: str) -> bool:
    return bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", (value or "").strip()))


def _parse_iso_datetime(value: str, tz: Any, end_of_day: bool = False) -> datetime:
    raw = (value or "").strip()
    if not raw:
        raise ValueError("Empty date/time string.")

    if _is_date_only(raw):
        d = datetime.strptime(raw, "%Y-%m-%d")
        if end_of_day:
            return d.replace(hour=23, minute=59, second=59, tzinfo=tz)
        return d.replace(hour=0, minute=0, second=0, tzinfo=tz)

    normalized = raw.replace(" ", "T")
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"

    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt


def _format_event_time(ev: dict[str, Any]) -> str:
    start = ev.get("start") or {}
    end = ev.get("end") or {}
    s_val = start.get("dateTime") or start.get("date") or "?"
    e_val = end.get("dateTime") or end.get("date") or ""
    if "T" in s_val:
        try:
            s_dt = datetime.fromisoformat(s_val.replace("Z", "+00:00"))
            s_fmt = s_dt.strftime("%a %Y-%m-%d %H:%M")
        except Exception:
            s_fmt = s_val
    else:
        s_fmt = f"{s_val} (all day)"

    if e_val and "T" in e_val:
        try:
            e_dt = datetime.fromisoformat(e_val.replace("Z", "+00:00"))
            e_fmt = e_dt.strftime("%H:%M") if e_val[:10] == s_val[:10] else e_dt.strftime("%Y-%m-%d %H:%M")
        except Exception:
            e_fmt = e_val
        return f"{s_fmt} -> {e_fmt}"
    return s_fmt


def _decode_b64url(data: str) -> str:
    if not data:
        return ""
    padded = data + "=" * ((4 - len(data) % 4) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8", errors="replace")


def _strip_html(raw_html: str) -> str:
    text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", raw_html)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</p\s*>", "\n", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _extract_gmail_body(payload: dict[str, Any]) -> str:
    if not payload:
        return ""

    plain_parts: list[str] = []
    html_parts: list[str] = []

    def _walk(part: dict[str, Any]) -> None:
        mime = (part.get("mimeType") or "").lower()
        body_data = (part.get("body") or {}).get("data")
        if mime == "text/plain" and body_data:
            plain_parts.append(_decode_b64url(body_data))
        elif mime == "text/html" and body_data:
            html_parts.append(_decode_b64url(body_data))
        for child in part.get("parts") or []:
            _walk(child)

    _walk(payload)
    if plain_parts:
        return "\n".join(p.strip() for p in plain_parts if p.strip()).strip()
    if html_parts:
        return _strip_html("\n".join(html_parts))
    top_data = (payload.get("body") or {}).get("data")
    if top_data:
        return _decode_b64url(top_data).strip()
    return ""


def _parse_attendees(attendees: Any) -> list[dict[str, str]]:
    if not attendees:
        return []
    if isinstance(attendees, str):
        raw_items = [x.strip() for x in re.split(r"[,;\s]+", attendees) if x.strip()]
    elif isinstance(attendees, list):
        raw_items = [str(x).strip() for x in attendees if str(x).strip()]
    else:
        return []
    return [{"email": email} for email in raw_items if "@" in email]


def _header_map(headers: list[dict[str, str]]) -> dict[str, str]:
    return {(h.get("name") or "").lower(): (h.get("value") or "") for h in (headers or [])}


# ---------------------------------------------------------------------------
# Google Calendar Tool Implementations
# ---------------------------------------------------------------------------
def list_calendar_events(
    time_min: str = "",
    time_max: str = "",
    query: str = "",
    max_results: int = 10,
    calendar_id: str = "",
    service: Any = None,
) -> str:
    """List upcoming or date-filtered Google Calendar events."""
    try:
        cal = service or _build_service("calendar", "v3")
        cal_id = (calendar_id or os.getenv("GOOGLE_CALENDAR_ID") or "primary").strip()
        tz = get_google_timezone()
        now = datetime.now(tz)
        limit = max(1, min(int(max_results), 25))

        if time_min.strip():
            start_dt = _parse_iso_datetime(time_min, tz, end_of_day=False)
        else:
            start_dt = now

        if time_max.strip():
            end_dt = _parse_iso_datetime(time_max, tz, end_of_day=True)
        elif time_min.strip() and _is_date_only(time_min):
            end_dt = _parse_iso_datetime(time_min, tz, end_of_day=True)
        else:
            end_dt = start_dt + timedelta(days=7)

        params: dict[str, Any] = {
            "calendarId": cal_id,
            "timeMin": start_dt.isoformat(),
            "timeMax": end_dt.isoformat(),
            "maxResults": limit,
            "singleEvents": True,
            "orderBy": "startTime",
        }
        if query.strip():
            params["q"] = query.strip()

        res = cal.events().list(**params).execute()
        items = res.get("items") or []
        if not items:
            return f"No Google Calendar events found from {start_dt.strftime('%Y-%m-%d %H:%M')} to {end_dt.strftime('%Y-%m-%d %H:%M')}."

        lines = []
        for ev in items:
            title = ev.get("summary") or "(No title)"
            when = _format_event_time(ev)
            ev_id = ev.get("id", "")
            loc = (ev.get("location") or "").strip()
            line = f"- {title} | {when}"
            if loc:
                line += f" | Location: {loc}"
            line += f" | id={ev_id}"
            lines.append(line)
        return "Google Calendar events:\n" + "\n".join(lines)
    except Exception as exc:
        return f"Error reading Google Calendar: {exc}"


def create_calendar_event(
    summary: str,
    start_time: str,
    end_time: str = "",
    duration_minutes: int = 60,
    description: str = "",
    location: str = "",
    attendees: list[str] | str = "",
    calendar_id: str = "",
    service: Any = None,
) -> str:
    """Create a new Google Calendar event (timed or all-day)."""
    try:
        clean_summary = (summary or "").strip()
        if not clean_summary:
            return "You must specify an event title (summary)."
        clean_start = (start_time or "").strip()
        if not clean_start:
            return "You must specify an event start time (start_time)."

        cal = service or _build_service("calendar", "v3")
        cal_id = (calendar_id or os.getenv("GOOGLE_CALENDAR_ID") or "primary").strip()
        tz = get_google_timezone()
        tz_name = get_google_timezone_name()

        body: dict[str, Any] = {"summary": clean_summary}
        if _is_date_only(clean_start) and (not end_time.strip() or _is_date_only(end_time)):
            start_date = datetime.strptime(clean_start, "%Y-%m-%d").date()
            if end_time.strip():
                end_date = datetime.strptime(end_time.strip(), "%Y-%m-%d").date()
                if end_date <= start_date:
                    end_date = start_date + timedelta(days=1)
            else:
                end_date = start_date + timedelta(days=1)
            body["start"] = {"date": start_date.isoformat()}
            body["end"] = {"date": end_date.isoformat()}
        else:
            start_dt = _parse_iso_datetime(clean_start, tz)
            if end_time.strip():
                end_dt = _parse_iso_datetime(end_time, tz)
                if end_dt <= start_dt:
                    end_dt = start_dt + timedelta(minutes=max(5, int(duration_minutes or 60)))
            else:
                end_dt = start_dt + timedelta(minutes=max(5, int(duration_minutes or 60)))
            body["start"] = {"dateTime": start_dt.isoformat(), "timeZone": tz_name}
            body["end"] = {"dateTime": end_dt.isoformat(), "timeZone": tz_name}

        if description.strip():
            body["description"] = description.strip()
        if location.strip():
            body["location"] = location.strip()
        att_list = _parse_attendees(attendees)
        if att_list:
            body["attendees"] = att_list

        created = cal.events().insert(calendarId=cal_id, body=body).execute()
        when = _format_event_time(created)
        return (
            f"Successfully created event '{created.get('summary', clean_summary)}' "
            f"({when}) | id={created.get('id', '')}"
        )
    except Exception as exc:
        return f"Error creating Google Calendar event: {exc}"


def update_calendar_event(
    event_id: str,
    summary: str = "",
    start_time: str = "",
    end_time: str = "",
    description: str = "",
    location: str = "",
    calendar_id: str = "",
    service: Any = None,
) -> str:
    """Update/reschedule an existing Google Calendar event by event_id."""
    try:
        clean_id = (event_id or "").strip()
        if not clean_id:
            return "You must specify the event_id to update this event."

        cal = service or _build_service("calendar", "v3")
        cal_id = (calendar_id or os.getenv("GOOGLE_CALENDAR_ID") or "primary").strip()
        tz = get_google_timezone()
        tz_name = get_google_timezone_name()

        patch: dict[str, Any] = {}
        if summary.strip():
            patch["summary"] = summary.strip()
        if description.strip():
            patch["description"] = description.strip()
        if location.strip():
            patch["location"] = location.strip()

        if start_time.strip():
            if _is_date_only(start_time):
                patch["start"] = {"date": start_time.strip()}
            else:
                s_dt = _parse_iso_datetime(start_time, tz)
                patch["start"] = {"dateTime": s_dt.isoformat(), "timeZone": tz_name}
                if not end_time.strip():
                    patch["end"] = {
                        "dateTime": (s_dt + timedelta(hours=1)).isoformat(),
                        "timeZone": tz_name,
                    }
        if end_time.strip():
            if _is_date_only(end_time):
                patch["end"] = {"date": end_time.strip()}
            else:
                e_dt = _parse_iso_datetime(end_time, tz)
                patch["end"] = {"dateTime": e_dt.isoformat(), "timeZone": tz_name}

        if not patch:
            return "No updates were provided for the event."

        updated = cal.events().patch(calendarId=cal_id, eventId=clean_id, body=patch).execute()
        return f"Successfully updated event '{updated.get('summary', '')}' ({_format_event_time(updated)})."
    except Exception as exc:
        return f"Error updating Google Calendar event: {exc}"


def delete_calendar_event(
    event_id: str = "",
    query: str = "",
    calendar_id: str = "",
    service: Any = None,
) -> str:
    """Delete a Google Calendar event by event_id or unique upcoming title query."""
    try:
        cal = service or _build_service("calendar", "v3")
        cal_id = (calendar_id or os.getenv("GOOGLE_CALENDAR_ID") or "primary").strip()
        clean_id = (event_id or "").strip()

        if not clean_id:
            clean_query = (query or "").strip()
            if not clean_query:
                return "You must specify event_id or event title (query) to delete an event."
            tz = get_google_timezone()
            now = datetime.now(tz)
            res = cal.events().list(
                calendarId=cal_id,
                timeMin=now.isoformat(),
                timeMax=(now + timedelta(days=30)).isoformat(),
                q=clean_query,
                maxResults=5,
                singleEvents=True,
                orderBy="startTime",
            ).execute()
            items = res.get("items") or []
            if not items:
                return f"No upcoming event found matching '{clean_query}'."
            if len(items) > 1:
                choices = "\n".join(
                    f"- {ev.get('summary', '(No title)')} | {_format_event_time(ev)} | id={ev.get('id', '')}"
                    for ev in items
                )
                return f"Multiple events match '{clean_query}'. Please specify which one:\n{choices}"
            clean_id = items[0]["id"]
            deleted_title = items[0].get("summary", clean_query)
            cal.events().delete(calendarId=cal_id, eventId=clean_id).execute()
            return f"Successfully deleted event '{deleted_title}'."

        cal.events().delete(calendarId=cal_id, eventId=clean_id).execute()
        return f"Successfully deleted event (id={clean_id})."
    except Exception as exc:
        return f"Error deleting Google Calendar event: {exc}"


# ---------------------------------------------------------------------------
# Gmail Tool Implementations
# ---------------------------------------------------------------------------
def read_gmail_messages(
    query: str = "",
    max_results: int = 5,
    unread_only: bool = False,
    service: Any = None,
) -> str:
    """Search or list recent Gmail messages with sender, subject, date, and snippet."""
    try:
        gmail = service or _build_service("gmail", "v1")
        limit = max(1, min(int(max_results), 15))

        q_parts = []
        if unread_only:
            q_parts.append("is:unread")
        if (query or "").strip():
            q_parts.append(query.strip())
        final_q = " ".join(q_parts).strip()

        list_kwargs: dict[str, Any] = {"userId": "me", "maxResults": limit}
        if final_q:
            list_kwargs["q"] = final_q

        listing = gmail.users().messages().list(**list_kwargs).execute()
        msg_refs = listing.get("messages") or []
        if not msg_refs:
            return "No matching messages found in Gmail."

        lines = []
        for ref in msg_refs:
            msg = gmail.users().messages().get(
                userId="me",
                id=ref["id"],
                format="metadata",
                metadataHeaders=["From", "Subject", "Date"],
            ).execute()
            headers = _header_map((msg.get("payload") or {}).get("headers") or [])
            labels = set(msg.get("labelIds") or [])
            unread_tag = "[UNREAD] " if "UNREAD" in labels else ""
            sender = headers.get("from", "Unknown")
            subject = headers.get("subject", "(No subject)")
            date_str = headers.get("date", "")
            snippet = html.unescape((msg.get("snippet") or "").strip())
            if len(snippet) > 160:
                snippet = snippet[:157] + "..."
            lines.append(
                f"- {unread_tag}From: {sender} | Subject: {subject} | Date: {date_str}\n"
                f"  Snippet: {snippet} | id={msg.get('id', ref['id'])}"
            )
        return "Gmail messages:\n" + "\n".join(lines)
    except Exception as exc:
        return f"Error reading Gmail messages: {exc}"


def get_gmail_message(
    message_id: str,
    max_chars: int = 1800,
    service: Any = None,
) -> str:
    """Read the full text content of a specific Gmail message by message_id."""
    try:
        clean_id = (message_id or "").strip()
        if not clean_id:
            return "You must specify message_id to read the email content."

        gmail = service or _build_service("gmail", "v1")
        msg = gmail.users().messages().get(userId="me", id=clean_id, format="full").execute()
        payload = msg.get("payload") or {}
        headers = _header_map(payload.get("headers") or [])
        body = _extract_gmail_body(payload) or html.unescape((msg.get("snippet") or "").strip())

        limit = max(200, min(int(max_chars), 6000))
        if len(body) > limit:
            body = body[:limit].rstrip() + "\n...[truncated]"

        return (
            f"From: {headers.get('from', 'Unknown')}\n"
            f"To: {headers.get('to', '')}\n"
            f"Subject: {headers.get('subject', '(No subject)')}\n"
            f"Date: {headers.get('date', '')}\n"
            f"Body:\n{body}"
        )
    except Exception as exc:
        return f"Error reading email content: {exc}"


def _build_raw_email(
    to: str,
    subject: str,
    body: str,
    cc: str = "",
    in_reply_to: str = "",
    references: str = "",
) -> str:
    msg = EmailMessage()
    msg["To"] = to.strip()
    if cc.strip():
        msg["Cc"] = cc.strip()
    msg["Subject"] = subject.strip()
    if in_reply_to.strip():
        msg["In-Reply-To"] = in_reply_to.strip()
    if references.strip():
        msg["References"] = references.strip()
    msg.set_content(body)
    return base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")


def send_gmail_message(
    to: str,
    subject: str,
    body: str,
    cc: str = "",
    reply_to_message_id: str = "",
    service: Any = None,
) -> str:
    """Send an email from the user's connected Gmail account."""
    try:
        clean_to = (to or "").strip()
        clean_subject = (subject or "").strip()
        clean_body = (body or "").strip()
        if not clean_to:
            return "You must specify the recipient email address (to)."
        if not clean_body:
            return "You must specify the email body (body)."

        gmail = service or _build_service("gmail", "v1")
        thread_id = ""
        in_reply_to = ""
        references = ""

        if (reply_to_message_id or "").strip():
            orig = gmail.users().messages().get(
                userId="me",
                id=reply_to_message_id.strip(),
                format="metadata",
                metadataHeaders=["Subject", "Message-ID", "References"],
            ).execute()
            thread_id = orig.get("threadId") or ""
            hdrs = _header_map((orig.get("payload") or {}).get("headers") or [])
            orig_msg_id = hdrs.get("message-id", "")
            in_reply_to = orig_msg_id
            prev_refs = hdrs.get("references", "")
            references = f"{prev_refs} {orig_msg_id}".strip()
            if not clean_subject:
                orig_subj = hdrs.get("subject", "")
                clean_subject = orig_subj if orig_subj.lower().startswith("re:") else f"Re: {orig_subj}"

        raw = _build_raw_email(
            to=clean_to,
            subject=clean_subject or "(No Subject)",
            body=clean_body,
            cc=cc,
            in_reply_to=in_reply_to,
            references=references,
        )
        send_body: dict[str, Any] = {"raw": raw}
        if thread_id:
            send_body["threadId"] = thread_id

        sent = gmail.users().messages().send(userId="me", body=send_body).execute()
        return f"Successfully sent email to '{clean_to}' with subject '{clean_subject or '(No Subject)'}' (id={sent.get('id', '')})."
    except Exception as exc:
        return f"Error sending Gmail message: {exc}"


def create_gmail_draft(
    to: str,
    subject: str,
    body: str,
    cc: str = "",
    service: Any = None,
) -> str:
    """Save an email as a Gmail draft without sending it."""
    try:
        clean_to = (to or "").strip()
        clean_subject = (subject or "").strip()
        clean_body = (body or "").strip()
        if not clean_to:
            return "You must specify the recipient email address (to)."
        if not clean_body:
            return "You must specify the draft body (body)."

        gmail = service or _build_service("gmail", "v1")
        raw = _build_raw_email(
            to=clean_to,
            subject=clean_subject or "(No Subject)",
            body=clean_body,
            cc=cc,
        )
        draft = gmail.users().drafts().create(
            userId="me",
            body={"message": {"raw": raw}},
        ).execute()
        return f"Saved email draft to '{clean_to}' with subject '{clean_subject or '(No Subject)'}' in Gmail (draft_id={draft.get('id', '')})."
    except Exception as exc:
        return f"Error creating Gmail draft: {exc}"


# ---------------------------------------------------------------------------
# OpenAI / MuseSpark Function Tool Schemas & Dispatcher
# ---------------------------------------------------------------------------
GOOGLE_CALENDAR_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_calendar_events",
            "description": (
                "List or search events in the user's Google Calendar. "
                "Defaults to the next 7 days if time_min/time_max are omitted."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "time_min": {
                        "type": "string",
                        "description": "Start date/time in ISO format (e.g. '2026-12-17' or '2026-12-17T09:00:00+02:00'). Optional.",
                        "default": "",
                    },
                    "time_max": {
                        "type": "string",
                        "description": "End date/time in ISO format. Optional.",
                        "default": "",
                    },
                    "query": {
                        "type": "string",
                        "description": "Optional text search filter for event title/description.",
                        "default": "",
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Maximum number of events to return (1-25).",
                        "default": 10,
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_calendar_event",
            "description": "Create a new event or reminder on the user's Google Calendar.",
            "parameters": {
                "type": "object",
                "properties": {
                    "summary": {"type": "string", "description": "Event title / summary."},
                    "start_time": {
                        "type": "string",
                        "description": "Start time in ISO format ('YYYY-MM-DDTHH:MM:SS' or 'YYYY-MM-DD' for all-day).",
                    },
                    "end_time": {
                        "type": "string",
                        "description": "End time in ISO format. Optional (uses duration_minutes if omitted).",
                        "default": "",
                    },
                    "duration_minutes": {
                        "type": "integer",
                        "description": "Duration in minutes if end_time is omitted (default 60).",
                        "default": 60,
                    },
                    "description": {"type": "string", "description": "Optional notes or agenda.", "default": ""},
                    "location": {"type": "string", "description": "Optional event location.", "default": ""},
                    "attendees": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional list of attendee email addresses.",
                    },
                },
                "required": ["summary", "start_time"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_calendar_event",
            "description": "Update or reschedule an existing Google Calendar event using its event_id.",
            "parameters": {
                "type": "object",
                "properties": {
                    "event_id": {"type": "string", "description": "Exact Google Calendar event ID."},
                    "summary": {"type": "string", "description": "New title (optional).", "default": ""},
                    "start_time": {"type": "string", "description": "New start ISO date/time (optional).", "default": ""},
                    "end_time": {"type": "string", "description": "New end ISO date/time (optional).", "default": ""},
                    "description": {"type": "string", "description": "New description (optional).", "default": ""},
                    "location": {"type": "string", "description": "New location (optional).", "default": ""},
                },
                "required": ["event_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_calendar_event",
            "description": "Delete a Google Calendar event by event_id or by searching an upcoming title query.",
            "parameters": {
                "type": "object",
                "properties": {
                    "event_id": {"type": "string", "description": "Exact event ID if already known.", "default": ""},
                    "query": {"type": "string", "description": "Event title search query if event_id is unknown.", "default": ""},
                },
            },
        },
    },
]

GMAIL_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "read_gmail_messages",
            "description": "Search or list recent emails from the user's Gmail inbox.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Optional Gmail search query (e.g. 'from:boss@company.com', 'subject:meeting', 'newer_than:2d').",
                        "default": "",
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Number of emails to return (1-15).",
                        "default": 5,
                    },
                    "unread_only": {
                        "type": "boolean",
                        "description": "If true, only return unread emails.",
                        "default": False,
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_gmail_message",
            "description": "Read the full body of a specific Gmail message using its message_id.",
            "parameters": {
                "type": "object",
                "properties": {
                    "message_id": {"type": "string", "description": "Gmail message ID returned by read_gmail_messages."},
                    "max_chars": {"type": "integer", "description": "Maximum characters to return.", "default": 1800},
                },
                "required": ["message_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_gmail_message",
            "description": "Send an email from the user's personal Gmail account. Keep user-specified wording verbatim.",
            "parameters": {
                "type": "object",
                "properties": {
                    "to": {"type": "string", "description": "Recipient email address (or comma-separated emails)."},
                    "subject": {"type": "string", "description": "Email subject line."},
                    "body": {"type": "string", "description": "Exact plain-text email body to send."},
                    "cc": {"type": "string", "description": "Optional CC email address(es).", "default": ""},
                    "reply_to_message_id": {
                        "type": "string",
                        "description": "Optional Gmail message ID to reply to in the same thread.",
                        "default": "",
                    },
                },
                "required": ["to", "subject", "body"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_gmail_draft",
            "description": "Create a Gmail draft instead of sending immediately.",
            "parameters": {
                "type": "object",
                "properties": {
                    "to": {"type": "string", "description": "Recipient email address."},
                    "subject": {"type": "string", "description": "Email subject line."},
                    "body": {"type": "string", "description": "Draft body text."},
                    "cc": {"type": "string", "description": "Optional CC email address(es).", "default": ""},
                },
                "required": ["to", "subject", "body"],
            },
        },
    },
]

GOOGLE_WORKSPACE_TOOLS: list[dict[str, Any]] = GOOGLE_CALENDAR_TOOLS + GMAIL_TOOLS
GOOGLE_TOOL_NAMES: set[str] = {tool["function"]["name"] for tool in GOOGLE_WORKSPACE_TOOLS}


def run_google_tool(name: str, args: dict[str, Any]) -> str:
    """Dispatch a Google Calendar or Gmail tool call from MuseSpark."""
    if name == "list_calendar_events":
        return list_calendar_events(
            time_min=str(args.get("time_min", "")),
            time_max=str(args.get("time_max", "")),
            query=str(args.get("query", "")),
            max_results=int(args.get("max_results", 10)),
        )
    if name == "create_calendar_event":
        return create_calendar_event(
            summary=str(args.get("summary", "")),
            start_time=str(args.get("start_time", "")),
            end_time=str(args.get("end_time", "")),
            duration_minutes=int(args.get("duration_minutes", 60)),
            description=str(args.get("description", "")),
            location=str(args.get("location", "")),
            attendees=args.get("attendees", ""),
        )
    if name == "update_calendar_event":
        return update_calendar_event(
            event_id=str(args.get("event_id", "")),
            summary=str(args.get("summary", "")),
            start_time=str(args.get("start_time", "")),
            end_time=str(args.get("end_time", "")),
            description=str(args.get("description", "")),
            location=str(args.get("location", "")),
        )
    if name == "delete_calendar_event":
        return delete_calendar_event(
            event_id=str(args.get("event_id", "")),
            query=str(args.get("query", "")),
        )
    if name == "read_gmail_messages":
        return read_gmail_messages(
            query=str(args.get("query", "")),
            max_results=int(args.get("max_results", 5)),
            unread_only=bool(args.get("unread_only", False)),
        )
    if name == "get_gmail_message":
        return get_gmail_message(
            message_id=str(args.get("message_id", "")),
            max_chars=int(args.get("max_chars", 1800)),
        )
    if name == "send_gmail_message":
        return send_gmail_message(
            to=str(args.get("to", "")),
            subject=str(args.get("subject", "")),
            body=str(args.get("body", "")),
            cc=str(args.get("cc", "")),
            reply_to_message_id=str(args.get("reply_to_message_id", "")),
        )
    if name == "create_gmail_draft":
        return create_gmail_draft(
            to=str(args.get("to", "")),
            subject=str(args.get("subject", "")),
            body=str(args.get("body", "")),
            cc=str(args.get("cc", "")),
        )
    return f"Unknown Google tool: {name}"
