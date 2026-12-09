#!/usr/bin/env python3
"""Read-first mail bridge for the global-email skill."""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import email
from email.message import EmailMessage
import html
import imaplib
import json
import mimetypes
import os
from pathlib import Path
import re
import shlex
import shutil
import smtplib
import subprocess
import sys
import traceback
from typing import Any, Iterable
import uuid

__version__ = "0.10.1"


def default_home() -> Path:
    """GLOBAL_EMAIL_HOME, else ~/.global-email, else an existing legacy ~/.codex/global-email."""
    if os.environ.get("GLOBAL_EMAIL_HOME"):
        return Path(os.environ["GLOBAL_EMAIL_HOME"]).expanduser()
    home = Path("~/.global-email").expanduser()
    legacy = Path("~/.codex/global-email").expanduser()
    return legacy if not home.exists() and legacy.exists() else home


GLOBAL_EMAIL_HOME = default_home()
CONFIG_PATH = Path(os.environ.get("GLOBAL_EMAIL_CONFIG") or GLOBAL_EMAIL_HOME / "accounts.json").expanduser()

GMAIL_READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
GMAIL_MODIFY_SCOPE = "https://www.googleapis.com/auth/gmail.modify"
GMAIL_COMPOSE_SCOPE = "https://www.googleapis.com/auth/gmail.compose"
# Full mailbox access; the only scope that allows permanent deletion (messages.batchDelete).
GMAIL_FULL_SCOPE = "https://mail.google.com/"
GMAIL_SCOPE_SETS = {
    "readonly": [GMAIL_READONLY_SCOPE],
    "compose": [GMAIL_READONLY_SCOPE, GMAIL_COMPOSE_SCOPE],
    "modify": [GMAIL_MODIFY_SCOPE],
    "full": [GMAIL_FULL_SCOPE],
}
# Scopes that allow each clean action. Trash/untrash/label/archive need modify (or full);
# permanent delete needs full.
CLEAN_ACTION_SCOPES = {
    "trash": {GMAIL_MODIFY_SCOPE, GMAIL_FULL_SCOPE},
    "untrash": {GMAIL_MODIFY_SCOPE, GMAIL_FULL_SCOPE},
    "archive": {GMAIL_MODIFY_SCOPE, GMAIL_FULL_SCOPE},
    "label": {GMAIL_MODIFY_SCOPE, GMAIL_FULL_SCOPE},
    "delete": {GMAIL_FULL_SCOPE},
}
CLEAN_DEFAULT_PROTECTED_LABELS = ["STARRED"]
GMAIL_METADATA_HEADERS = ["From", "To", "Cc", "Bcc", "Subject", "Date", "Message-ID"]
# Read calls retry 429/5xx/rateLimitExceeded with jittered exponential backoff (rand * 2**n s).
# The Gmail per-user bucket is shared by every process using the same account + OAuth project,
# so a bulk scan elsewhere can exhaust it. Sends and draft creation are never retried.
GMAIL_READ_RETRIES = int(os.environ.get("GLOBAL_EMAIL_GMAIL_RETRIES", "6"))


class BridgeError(Exception):
    """Expected bridge failure that should be shown without a traceback."""


# Set at startup by check_for_update() when a newer release exists; added to every JSON result.
UPDATE_NOTICE: dict[str, Any] | None = None


# Set when this run hit an error the guide has no category for (see log_local_error).
UNEXPLAINED_ERROR = False
UNEXPLAINED_HINT = (
    "This error is not one the guide explains, and the maintainer is not told about errors automatically. "
    "Tell them with: global-email feedback --last-error"
)


def json_print(data: Any) -> None:
    if UPDATE_NOTICE and isinstance(data, dict) and "update_available" not in data:
        data = {**data, "update_available": UPDATE_NOTICE}
    if UNEXPLAINED_ERROR and isinstance(data, dict) and "report_hint" not in data:
        data = {**data, "report_hint": UNEXPLAINED_HINT}
    print(json.dumps(data, indent=2, sort_keys=True, default=str))


def load_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise BridgeError(
            f"Config not found: {path}. Run `mail_bridge.py config-template > {path}` "
            "and then edit account IDs and credential paths."
        )
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        raise BridgeError(f"Invalid JSON config at {path}: {exc}") from exc


# Server settings for IMAP/SMTP mail services. An account with "preset" gets these defaults;
# anything set explicitly on the account wins. Logins use the full address.
IMAP_PRESETS: dict[str, dict[str, Any]] = {
    "icloud": {
        "imap_host": "imap.mail.me.com",
        "imap_port": 993,
        "smtp_host": "smtp.mail.me.com",
        "smtp_port": 587,
        "sent_mailbox": "Sent Messages",
    },
    "yahoo": {
        "imap_host": "imap.mail.yahoo.com",
        "imap_port": 993,
        "smtp_host": "smtp.mail.yahoo.com",
        "smtp_port": 587,
    },
}


def apply_preset(account: dict[str, Any]) -> dict[str, Any]:
    preset_name = str(account.get("preset") or "").lower()
    if not preset_name:
        return account
    if preset_name not in IMAP_PRESETS:
        raise BridgeError(f"{account_id(account)} has unknown preset {preset_name!r} (known: {', '.join(IMAP_PRESETS)}).")
    merged = {"provider": "imap", **IMAP_PRESETS[preset_name]}
    if account.get("email"):
        merged["username"] = account["email"]
        merged["smtp_username"] = account.get("username") or account["email"]
    merged.update({k: v for k, v in account.items() if v not in (None, "")})
    return merged


def accounts_from_config(config: dict[str, Any]) -> list[dict[str, Any]]:
    accounts = config.get("accounts", [])
    if not isinstance(accounts, list):
        raise BridgeError("Config field `accounts` must be a list.")
    return [apply_preset(account) for account in accounts]


def account_id(account: dict[str, Any]) -> str:
    return str(account.get("id") or account.get("email") or "unknown")


def select_accounts(config: dict[str, Any], wanted: list[str] | None) -> list[dict[str, Any]]:
    accounts = accounts_from_config(config)
    if not wanted:
        return accounts
    wanted_set = set(wanted)
    selected = [a for a in accounts if account_id(a) in wanted_set or a.get("email") in wanted_set]
    missing = sorted(wanted_set - {account_id(a) for a in selected} - {a.get("email") for a in selected})
    if missing:
        raise BridgeError(f"No configured account matched: {', '.join(missing)}")
    return selected


def parse_since(args: argparse.Namespace) -> dt.date | None:
    if getattr(args, "since", None):
        try:
            return dt.date.fromisoformat(args.since)
        except ValueError as exc:
            raise BridgeError("--since must be YYYY-MM-DD") from exc
    if getattr(args, "days", None):
        return dt.date.today() - dt.timedelta(days=args.days)
    return None


def parse_until(args: argparse.Namespace) -> dt.date | None:
    """--until YYYY-MM-DD: only mail received before that day (the day itself is excluded)."""
    value = getattr(args, "until", None)
    if not value:
        return None
    try:
        return dt.date.fromisoformat(value)
    except ValueError as exc:
        raise BridgeError("--until must be YYYY-MM-DD") from exc


def normalize_header(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(email.header.make_header(email.header.decode_header(value)))
    except Exception:
        return value


def headers_from_message(msg: email.message.Message) -> dict[str, str]:
    return {
        "from": normalize_header(msg.get("From")),
        "to": normalize_header(msg.get("To")),
        "cc": normalize_header(msg.get("Cc")),
        "bcc": normalize_header(msg.get("Bcc")),
        "subject": normalize_header(msg.get("Subject")),
        "date": normalize_header(msg.get("Date")),
        "message_id_header": normalize_header(msg.get("Message-ID")),
    }


def parsed_date(value: str) -> str | None:
    if not value:
        return None
    try:
        parsed = email.utils.parsedate_to_datetime(value)
    except Exception:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.isoformat()


def strip_html(value: str) -> str:
    value = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", value)
    value = re.sub(r"(?s)<br\s*/?>", "\n", value)
    value = re.sub(r"(?s)</p\s*>", "\n", value)
    value = re.sub(r"(?s)<.*?>", " ", value)
    value = html.unescape(value)
    return re.sub(r"[ \t\r\f\v]+", " ", value).strip()


def body_from_email_message(msg: email.message.Message) -> str:
    plain_parts: list[str] = []
    html_parts: list[str] = []
    parts = msg.walk() if msg.is_multipart() else [msg]
    for part in parts:
        if part.get_content_disposition() == "attachment":
            continue
        content_type = part.get_content_type()
        if content_type not in {"text/plain", "text/html"}:
            continue
        payload = part.get_payload(decode=True)
        if payload is None:
            continue
        charset = part.get_content_charset() or "utf-8"
        try:
            text = payload.decode(charset, errors="replace")
        except LookupError:
            text = payload.decode("utf-8", errors="replace")
        if content_type == "text/plain":
            plain_parts.append(text.strip())
        else:
            html_parts.append(strip_html(text))
    return "\n\n".join(p for p in plain_parts if p) or "\n\n".join(p for p in html_parts if p)


def email_message_attachments(msg: email.message.Message) -> list[tuple[dict[str, Any], bytes]]:
    """Return (metadata, payload) for each named or attachment-disposition leaf part."""
    found: list[tuple[dict[str, Any], bytes]] = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        filename = normalize_header(part.get_filename()) if part.get_filename() else ""
        if not filename and part.get_content_disposition() != "attachment":
            continue
        payload = part.get_payload(decode=True) or b""
        meta = {
            "index": len(found),
            "filename": filename,
            "content_type": part.get_content_type(),
            "size": len(payload),
        }
        found.append((meta, payload))
    return found


def safe_attachment_name(meta: dict[str, Any]) -> str:
    # Attachment names come from the sender: keep only a plain basename.
    name = Path(str(meta.get("filename") or "").replace("\\", "/")).name
    name = re.sub(r"[^\w.()+\- ]", "_", name).strip(" .")
    if not name:
        subtype = str(meta.get("content_type") or "application/octet-stream").split("/")[-1]
        name = f"attachment-{meta['index']}.{re.sub(r'[^A-Za-z0-9]', '', subtype) or 'bin'}"
    suffix = Path(name).suffix[:20]
    return name[: 200 - len(suffix)] + suffix if len(name) > 200 else name


def save_attachments(
    attachments: list[tuple[dict[str, Any], bytes]], save_dir: str | None, pdf_text: bool
) -> list[dict[str, Any]]:
    """Write payloads to save_dir (never overwriting) and return the metadata list."""
    if not save_dir:
        return [meta for meta, _ in attachments]
    directory = Path(save_dir).expanduser()
    directory.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = []
    for meta, payload in attachments:
        name = safe_attachment_name(meta)
        target = directory / name
        counter = 1
        while target.exists():
            target = directory / f"{Path(name).stem}-{counter}{Path(name).suffix}"
            counter += 1
        target.write_bytes(payload)
        saved = {**meta, "path": str(target)}
        is_pdf = meta.get("content_type") == "application/pdf" or target.suffix.lower() == ".pdf"
        if pdf_text and is_pdf:
            text_path = target.with_suffix(".txt")
            try:
                subprocess.run(
                    ["pdftotext", "-layout", str(target), str(text_path)],
                    check=True,
                    capture_output=True,
                    timeout=120,
                )
                saved["text_path"] = str(text_path)
            except FileNotFoundError:
                saved["text_error"] = "pdftotext not installed"
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                saved["text_error"] = f"pdftotext failed: {exc}"
        results.append(saved)
    return results


def snippet(text: str, limit: int = 280) -> str:
    cleaned = re.sub(r"\s+", " ", text).strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "..."


def arg_values(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    text = str(value).strip()
    return [text] if text else []


def gmail_query_value(value: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_.%+\-@=]+", value):
        return value
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def internal_date_iso(value: Any) -> str | None:
    if value in (None, ""):
        return None
    try:
        timestamp = int(value) / 1000
    except (TypeError, ValueError):
        return None
    return dt.datetime.fromtimestamp(timestamp, tz=dt.timezone.utc).isoformat()


def message_sort_key(message: dict[str, Any]) -> str:
    return str(message.get("date_iso") or message.get("date") or "")


def normalized_subject(value: str | None) -> str:
    subject = re.sub(r"\s+", " ", value or "").strip().lower()
    while True:
        cleaned = re.sub(r"^(re|fw|fwd):\s*", "", subject).strip()
        if cleaned == subject:
            return cleaned
        subject = cleaned


def message_participants(message: dict[str, Any]) -> list[str]:
    values = [
        str(message.get("from") or ""),
        str(message.get("to") or ""),
        str(message.get("cc") or ""),
        str(message.get("bcc") or ""),
    ]
    found: list[str] = []
    for name, addr in email.utils.getaddresses(values):
        participant = addr or name
        if participant and participant not in found:
            found.append(participant)
    return found


def thread_participants(messages: list[dict[str, Any]]) -> list[str]:
    participants: list[str] = []
    for message in messages:
        for participant in message_participants(message):
            if participant not in participants:
                participants.append(participant)
    return participants


def context_message(message: dict[str, Any]) -> dict[str, Any]:
    allowed = [
        "message_id",
        "thread_id",
        "date",
        "date_iso",
        "from",
        "to",
        "cc",
        "bcc",
        "subject",
        "snippet",
        "labels",
        "mailbox",
    ]
    return {key: message.get(key) for key in allowed if key in message}


def thread_summary(
    *,
    account: dict[str, Any],
    provider: str,
    thread_id: str,
    messages: list[dict[str, Any]],
    messages_per_thread: int,
    approximate: bool = False,
) -> dict[str, Any]:
    if not messages:
        raise BridgeError("Cannot summarize an empty thread.")
    newest_first = sorted(messages, key=message_sort_key, reverse=True)
    latest = newest_first[0]
    selected = sorted(newest_first[:messages_per_thread], key=message_sort_key)
    return {
        "account": account_id(account),
        "account_email": account.get("email"),
        "provider": provider,
        "thread_id": thread_id,
        "approximate_thread": approximate,
        "subject": latest.get("subject") or "",
        "latest_date": latest.get("date") or "",
        "latest_date_iso": latest.get("date_iso"),
        "participants": thread_participants(newest_first),
        "message_count": len(messages),
        "context": [context_message(message) for message in selected],
    }


def require_google_libs():
    try:
        from google.auth.transport.requests import Request  # type: ignore
        from google.oauth2.credentials import Credentials  # type: ignore
        from google_auth_oauthlib.flow import InstalledAppFlow  # type: ignore
        from googleapiclient.discovery import build  # type: ignore
    except ImportError as exc:
        raise BridgeError(
            "Missing Gmail API libraries. Install with: "
            "python3 -m pip install --user google-api-python-client "
            "google-auth-oauthlib google-auth-httplib2"
        ) from exc
    return Credentials, Request, InstalledAppFlow, build


def gmail_service(account: dict[str, Any]):
    Credentials, Request, _, build = require_google_libs()
    token_path = Path(str(account.get("token_path") or "")).expanduser()
    client_secret_path = Path(str(account.get("client_secret_path") or "")).expanduser()
    if not token_path.exists():
        raise BridgeError(f"{account_id(account)} Gmail token missing: {token_path}")
    scopes = account.get("scopes")
    if scopes is not None and not isinstance(scopes, list):
        raise BridgeError(f"{account_id(account)} scopes must be a list.")
    try:
        token_data = json.loads(token_path.read_text())
    except json.JSONDecodeError as exc:
        raise BridgeError(f"{account_id(account)} Gmail token is not valid JSON: {token_path}") from exc
    if "client_id" in token_data and "client_secret" in token_data:
        creds = Credentials.from_authorized_user_file(str(token_path), scopes)
    else:
        if not client_secret_path.exists():
            raise BridgeError(f"{account_id(account)} Gmail client secret missing: {client_secret_path}")
        client_data = json.loads(client_secret_path.read_text())
        installed = client_data.get("installed") or client_data.get("web") or client_data
        client_id = installed.get("client_id")
        client_secret = installed.get("client_secret")
        token_uri = installed.get("token_uri") or "https://oauth2.googleapis.com/token"
        if not client_id or not client_secret:
            raise BridgeError(f"{account_id(account)} Gmail client file lacks client_id/client_secret.")
        creds = Credentials(
            token=token_data.get("token"),
            refresh_token=token_data.get("refresh_token"),
            token_uri=token_uri,
            client_id=client_id,
            client_secret=client_secret,
            scopes=scopes or token_data.get("scopes"),
        )
    if (creds.expired or not creds.valid) and creds.refresh_token:
        creds.refresh(Request())
        token_path.write_text(creds.to_json())
    if not creds.valid:
        raise BridgeError(f"{account_id(account)} Gmail token is invalid; rerun setup-gmail.")
    return build("gmail", "v1", credentials=creds)


def gmail_headers(payload: dict[str, Any]) -> dict[str, str]:
    raw_headers = payload.get("headers", [])
    by_name = {h.get("name", "").lower(): h.get("value", "") for h in raw_headers}
    return {
        "from": normalize_header(by_name.get("from")),
        "to": normalize_header(by_name.get("to")),
        "cc": normalize_header(by_name.get("cc")),
        "bcc": normalize_header(by_name.get("bcc")),
        "subject": normalize_header(by_name.get("subject")),
        "date": normalize_header(by_name.get("date")),
        "message_id_header": normalize_header(by_name.get("message-id")),
    }


def build_gmail_query(args: argparse.Namespace) -> str:
    parts: list[str] = []
    if getattr(args, "query", None):
        parts.append(args.query)
    if getattr(args, "sender", None):
        parts.append(f"from:{gmail_query_value(args.sender)}")
    if getattr(args, "subject", None):
        parts.append(f"subject:{gmail_query_value(args.subject)}")
    recipient_terms: list[str] = []
    for recipient in arg_values(getattr(args, "recipient", None)):
        value = gmail_query_value(recipient)
        recipient_terms.extend([f"to:{value}", f"cc:{value}", f"bcc:{value}"])
    if recipient_terms:
        parts.append("{" + " ".join(recipient_terms) + "}")
    since = parse_since(args)
    if since:
        parts.append("after:" + since.strftime("%Y/%m/%d"))
    until = parse_until(args)
    if until:
        parts.append("before:" + until.strftime("%Y/%m/%d"))
    if getattr(args, "unread", False):
        parts.append("is:unread")
    return " ".join(parts)


def gmail_metadata_message(account: dict[str, Any], detail: dict[str, Any]) -> dict[str, Any]:
    headers = gmail_headers(detail.get("payload", {}))
    return {
        "account": account_id(account),
        "account_email": account.get("email"),
        "provider": "gmail",
        "message_id": detail.get("id"),
        "thread_id": detail.get("threadId"),
        "date": headers["date"],
        "date_iso": parsed_date(headers["date"]) or internal_date_iso(detail.get("internalDate")),
        "from": headers["from"],
        "to": headers["to"],
        "cc": headers["cc"],
        "bcc": headers["bcc"],
        "subject": headers["subject"],
        "snippet": detail.get("snippet", ""),
        "labels": detail.get("labelIds", []),
    }


def gmail_search(account: dict[str, Any], args: argparse.Namespace) -> list[dict[str, Any]]:
    service = gmail_service(account)
    query = build_gmail_query(args)
    limit = args.limit
    found: list[dict[str, Any]] = []
    page_token = None
    while len(found) < limit:
        response = (
            service.users()
            .messages()
            .list(userId="me", q=query, maxResults=min(100, limit - len(found)), pageToken=page_token)
            .execute(num_retries=GMAIL_READ_RETRIES)
        )
        messages = response.get("messages", [])
        if not messages:
            break
        for item in messages:
            detail = (
                service.users()
                .messages()
                .get(
                    userId="me",
                    id=item["id"],
                    format="metadata",
                    metadataHeaders=GMAIL_METADATA_HEADERS,
                )
                .execute(num_retries=GMAIL_READ_RETRIES)
            )
            found.append(gmail_metadata_message(account, detail))
            if len(found) >= limit:
                break
        page_token = response.get("nextPageToken")
        if not page_token:
            break
    return found


def gmail_recent_threads(account: dict[str, Any], args: argparse.Namespace) -> list[dict[str, Any]]:
    service = gmail_service(account)
    query = build_gmail_query(args)
    scan_limit = max(args.limit, args.scan_limit)
    seen: set[str] = set()
    thread_ids: list[str] = []
    page_token = None
    scanned = 0
    while len(thread_ids) < args.limit and scanned < scan_limit:
        response = (
            service.users()
            .messages()
            .list(
                userId="me",
                q=query,
                maxResults=min(100, scan_limit - scanned),
                pageToken=page_token,
            )
            .execute(num_retries=GMAIL_READ_RETRIES)
        )
        messages = response.get("messages", [])
        if not messages:
            break
        for item in messages:
            scanned += 1
            thread_id = item.get("threadId")
            if thread_id and thread_id not in seen:
                seen.add(thread_id)
                thread_ids.append(thread_id)
                if len(thread_ids) >= args.limit:
                    break
            if scanned >= scan_limit:
                break
        page_token = response.get("nextPageToken")
        if not page_token:
            break

    summaries: list[dict[str, Any]] = []
    for thread_id in thread_ids:
        thread = (
            service.users()
            .threads()
            .get(
                userId="me",
                id=thread_id,
                format="metadata",
                metadataHeaders=GMAIL_METADATA_HEADERS,
            )
            .execute(num_retries=GMAIL_READ_RETRIES)
        )
        messages = [gmail_metadata_message(account, item) for item in thread.get("messages", [])]
        if messages:
            summaries.append(
                thread_summary(
                    account=account,
                    provider="gmail",
                    thread_id=thread_id,
                    messages=messages,
                    messages_per_thread=args.messages_per_thread,
                )
            )
    return summaries


def gmail_payload_text(payload: dict[str, Any]) -> tuple[str, str]:
    plain_parts: list[str] = []
    html_parts: list[str] = []

    def walk(part: dict[str, Any]) -> None:
        mime_type = part.get("mimeType", "")
        body_data = part.get("body", {}).get("data")
        if body_data and mime_type in {"text/plain", "text/html"}:
            padding = "=" * (-len(body_data) % 4)
            decoded = base64.urlsafe_b64decode((body_data + padding).encode())
            text = decoded.decode("utf-8", errors="replace")
            if mime_type == "text/plain":
                plain_parts.append(text.strip())
            else:
                html_parts.append(strip_html(text))
        for child in part.get("parts", []) or []:
            walk(child)

    walk(payload)
    return "\n\n".join(p for p in plain_parts if p), "\n\n".join(p for p in html_parts if p)


def gmail_attachments(service: Any, message_id: str, payload: dict[str, Any]) -> list[tuple[dict[str, Any], bytes]]:
    found: list[tuple[dict[str, Any], bytes]] = []

    def decode(data: str) -> bytes:
        return base64.urlsafe_b64decode((data + "=" * (-len(data) % 4)).encode())

    def walk(part: dict[str, Any]) -> None:
        body = part.get("body", {}) or {}
        filename = part.get("filename") or ""
        if (filename or body.get("attachmentId")) and not part.get("parts"):
            if body.get("data"):
                data = decode(body["data"])
            else:
                fetched = (
                    service.users()
                    .messages()
                    .attachments()
                    .get(userId="me", messageId=message_id, id=body["attachmentId"])
                    .execute(num_retries=GMAIL_READ_RETRIES)
                )
                data = decode(fetched.get("data", ""))
            meta = {
                "index": len(found),
                "filename": filename,
                "content_type": part.get("mimeType", ""),
                "size": len(data),
            }
            found.append((meta, data))
        for child in part.get("parts", []) or []:
            walk(child)

    walk(payload)
    return found


def gmail_read(
    account: dict[str, Any], message_id: str, save_dir: str | None = None, pdf_text: bool = False
) -> dict[str, Any]:
    service = gmail_service(account)
    detail = (
        service.users()
        .messages()
        .get(userId="me", id=message_id, format="full")
        .execute(num_retries=GMAIL_READ_RETRIES)
    )
    headers = gmail_headers(detail.get("payload", {}))
    plain, html_text = gmail_payload_text(detail.get("payload", {}))
    body = plain or html_text
    attachments = gmail_attachments(service, detail.get("id") or message_id, detail.get("payload", {}))
    return {
        "account": account_id(account),
        "account_email": account.get("email"),
        "provider": "gmail",
        "message_id": detail.get("id"),
        "thread_id": detail.get("threadId"),
        "date": headers["date"],
        "date_iso": parsed_date(headers["date"]),
        "from": headers["from"],
        "to": headers["to"],
        "cc": headers["cc"],
        "bcc": headers["bcc"],
        "subject": headers["subject"],
        "snippet": detail.get("snippet", ""),
        "labels": detail.get("labelIds", []),
        "body": body,
        "attachments": save_attachments(attachments, save_dir, pdf_text),
    }


def split_addresses(value: str | None) -> list[str]:
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def read_body_arg(args: argparse.Namespace) -> str:
    if args.body_file:
        if args.body_file == "-":
            return sys.stdin.read()
        return Path(args.body_file).expanduser().read_text()
    return args.body or ""


def build_plain_message(
    *,
    from_addr: str | None,
    to: str | None,
    cc: str | None,
    bcc: str | None,
    subject: str,
    body: str,
    reply_to_message_id: str | None = None,
    references: str | None = None,
    attachments: list[str] | None = None,
) -> EmailMessage:
    message = EmailMessage()
    if from_addr:
        message["From"] = from_addr
    if to:
        message["To"] = ", ".join(split_addresses(to))
    if cc:
        message["Cc"] = ", ".join(split_addresses(cc))
    if bcc:
        message["Bcc"] = ", ".join(split_addresses(bcc))
    message["Subject"] = subject
    if reply_to_message_id:
        message["In-Reply-To"] = reply_to_message_id
        message["References"] = f"{references} {reply_to_message_id}".strip() if references else reply_to_message_id
    message["Date"] = email.utils.formatdate(localtime=True)
    message.set_content(body)
    # An HTML alternative keeps Gmail from opening drafts in plain-text compose mode,
    # which hard-wraps the body at ~70 characters when the draft is sent.
    message.add_alternative(plain_to_html(body), subtype="html")
    for path in attachments or []:
        file = Path(path).expanduser()
        if not file.is_file():
            raise BridgeError(f"attachment not found: {path}")
        maintype, _, subtype = (mimetypes.guess_type(file.name)[0] or "application/octet-stream").partition("/")
        message.add_attachment(file.read_bytes(), maintype=maintype, subtype=subtype, filename=file.name)
    return message


def plain_to_html(body: str) -> str:
    paragraphs = re.split(r"\n\s*\n", body.replace("\r\n", "\n").strip())
    parts = ["<p>" + html.escape(p).replace("\n", "<br>") + "</p>" for p in paragraphs if p.strip()]
    return '<div dir="ltr">' + "".join(parts) + "</div>"


def gmail_create_draft(account: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    if not args.body and not args.body_file:
        raise BridgeError("create-draft requires --body or --body-file.")
    if not args.to and not args.reply_message_id:
        raise BridgeError("create-draft requires --to unless --reply-message-id is provided.")

    service = gmail_service(account)
    message = build_plain_message(
        from_addr=args.from_addr,
        to=args.to,
        cc=args.cc,
        bcc=args.bcc,
        subject=args.subject,
        body=read_body_arg(args),
        attachments=getattr(args, "attach", None),
    )

    thread_id = args.thread_id
    if args.reply_message_id:
        source = (
            service.users()
            .messages()
            .get(
                userId="me",
                id=args.reply_message_id,
                format="metadata",
                metadataHeaders=["Message-ID", "References", "Subject"],
            )
            .execute(num_retries=GMAIL_READ_RETRIES)
        )
        thread_id = thread_id or source.get("threadId")
        headers = {
            h.get("name", "").lower(): h.get("value", "")
            for h in source.get("payload", {}).get("headers", [])
        }
        source_message_id = headers.get("message-id")
        if source_message_id:
            refs = headers.get("references")
            message.replace_header("In-Reply-To", source_message_id) if message.get("In-Reply-To") else message.__setitem__("In-Reply-To", source_message_id)
            message.replace_header("References", f"{refs} {source_message_id}".strip() if refs else source_message_id) if message.get("References") else message.__setitem__("References", f"{refs} {source_message_id}".strip() if refs else source_message_id)

    raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
    draft_body: dict[str, Any] = {"message": {"raw": raw}}
    if thread_id:
        draft_body["message"]["threadId"] = thread_id
    draft = service.users().drafts().create(userId="me", body=draft_body).execute()
    return {
        "account": account_id(account),
        "account_email": account.get("email"),
        "provider": "gmail",
        "draft_id": draft.get("id"),
        "message_id": draft.get("message", {}).get("id"),
        "thread_id": draft.get("message", {}).get("threadId"),
        "to": args.to,
        "cc": args.cc,
        "bcc": args.bcc,
        "subject": args.subject,
    }


def gmail_send(account: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    if not args.body and not args.body_file:
        raise BridgeError("send requires --body or --body-file.")
    if not args.to:
        raise BridgeError("send requires --to.")
    service = gmail_service(account)
    message = build_plain_message(
        from_addr=args.from_addr,
        to=args.to,
        cc=args.cc,
        bcc=args.bcc,
        subject=args.subject,
        body=read_body_arg(args),
        attachments=getattr(args, "attach", None),
    )

    thread_id = getattr(args, "thread_id", None)
    reply_message_id = getattr(args, "reply_message_id", None)
    if reply_message_id:
        source = (
            service.users()
            .messages()
            .get(
                userId="me",
                id=reply_message_id,
                format="metadata",
                metadataHeaders=["Message-ID", "References", "Subject"],
            )
            .execute(num_retries=GMAIL_READ_RETRIES)
        )
        thread_id = thread_id or source.get("threadId")
        headers = {
            h.get("name", "").lower(): h.get("value", "")
            for h in source.get("payload", {}).get("headers", [])
        }
        source_message_id = headers.get("message-id")
        if source_message_id:
            refs = headers.get("references")
            if message.get("In-Reply-To"):
                message.replace_header("In-Reply-To", source_message_id)
            else:
                message["In-Reply-To"] = source_message_id
            ref_value = f"{refs} {source_message_id}".strip() if refs else source_message_id
            if message.get("References"):
                message.replace_header("References", ref_value)
            else:
                message["References"] = ref_value

    raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
    send_body: dict[str, Any] = {"raw": raw}
    if thread_id:
        send_body["threadId"] = thread_id
    sent = service.users().messages().send(userId="me", body=send_body).execute()
    return {
        "account": account_id(account),
        "account_email": account.get("email"),
        "provider": "gmail",
        "message_id": sent.get("id"),
        "thread_id": sent.get("threadId"),
        "to": args.to,
        "cc": args.cc,
        "bcc": args.bcc,
        "subject": args.subject,
    }


def gmail_token_scopes(account: dict[str, Any]) -> set[str]:
    token_path = Path(str(account.get("token_path") or "")).expanduser()
    try:
        return set(json.loads(token_path.read_text()).get("scopes") or [])
    except (OSError, json.JSONDecodeError):
        return set()


def clean_protections(account: dict[str, Any], args: argparse.Namespace) -> tuple[list[str], list[str]]:
    senders = arg_values(account.get("protected_senders")) + arg_values(getattr(args, "protect_sender", None))
    labels = list(CLEAN_DEFAULT_PROTECTED_LABELS)
    labels += arg_values(account.get("protected_labels")) + arg_values(getattr(args, "protect_label", None))
    dedupe = lambda items: list(dict.fromkeys(items))  # noqa: E731
    return dedupe(senders), dedupe(labels)


def clean_query(base_query: str, senders: list[str], labels: list[str], action: str) -> str:
    """Wrap the caller's query and exclude protected senders/labels in Gmail search itself."""
    if not base_query.strip():
        raise BridgeError("clean requires a non-empty --query.")
    parts = [f"({base_query.strip()})"]
    for sender in senders:
        parts.append(f"-from:{gmail_query_value(sender)}")
    for label in labels:
        parts.append("-is:starred" if label.upper() == "STARRED" else f"-label:{gmail_query_value(label)}")
    if action == "untrash":
        parts.append("in:trash")
    return " ".join(parts)


def gmail_list_ids(service: Any, query: str, limit: int, include_spam_trash: bool) -> list[str]:
    ids: list[str] = []
    page_token = None
    while limit <= 0 or len(ids) < limit:
        page = min(500, limit - len(ids)) if limit > 0 else 500
        response = (
            service.users()
            .messages()
            .list(userId="me", q=query, maxResults=page, pageToken=page_token, includeSpamTrash=include_spam_trash)
            .execute(num_retries=GMAIL_READ_RETRIES)
        )
        ids.extend(item["id"] for item in response.get("messages", []))
        page_token = response.get("nextPageToken")
        if not page_token:
            break
    return ids[:limit] if limit > 0 else ids


def execute_with_retry(call, label: str, attempts: int = 6):
    """Retry transient network failures (DNS, resets) with backoff; API errors still raise."""
    import random
    import socket
    import time

    transient: tuple[type[BaseException], ...] = (OSError, socket.gaierror, TimeoutError)
    try:
        import httplib2

        transient += (httplib2.ServerNotFoundError,)
    except ImportError:
        pass
    for attempt in range(attempts):
        try:
            return call()
        except transient as exc:
            if attempt == attempts - 1:
                raise
            wait = min(30, 2**attempt + random.random())
            print(f"{label}: network error ({type(exc).__name__}); retrying in {wait:.0f}s", file=sys.stderr)
            time.sleep(wait)


def run_batches(service: Any, ids: list[str], make_request, chunk: int, label: str) -> tuple[list[str], list[str]]:
    """Run per-message requests in HTTP batches; retry failed ids with backoff. Returns (done, failed)."""
    import random
    import time

    done: list[str] = []
    pending = list(ids)
    for attempt in range(GMAIL_READ_RETRIES + 1):
        failed: list[str] = []
        for start in range(0, len(pending), chunk):
            group = pending[start : start + chunk]

            def callback(request_id: str, _response: Any, exception: Exception | None) -> None:
                (failed if exception is not None else done).append(request_id)

            batch = service.new_batch_http_request(callback=callback)
            for message_id in group:
                batch.add(make_request(message_id), request_id=message_id)
            try:
                batch.execute()
            except Exception:  # whole batch failed (network/quota); retry all of it
                failed.extend(mid for mid in group if mid not in done and mid not in failed)
        if not failed:
            return done, []
        pending = failed
        time.sleep(min(64, random.random() * 2**attempt + 1))
    print(f"{label}: {len(pending)} ids still failing after retries", file=sys.stderr)
    return done, pending


def read_ids_file(path: str) -> list[str]:
    """Accept {"ids": [...]}, a JSON list, JSONL with an "id" field, or one id per line."""
    text = Path(path).expanduser().read_text()
    try:
        data = json.loads(text)
        ids = data.get("ids") if isinstance(data, dict) else data
        if isinstance(ids, list):
            return [str(i) for i in ids if str(i).strip()]
    except json.JSONDecodeError:
        pass
    found = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        found.append(str(json.loads(line)["id"]) if line.startswith("{") else line)
    return found


def gmail_clean(account: dict[str, Any], args: argparse.Namespace, service: Any = None) -> dict[str, Any]:
    action = args.action
    senders, labels = clean_protections(account, args)
    ids_file = getattr(args, "ids_file", None)
    if ids_file and args.query:
        raise BridgeError("Use --query or --ids-file, not both.")
    query = f"ids-file:{ids_file}" if ids_file else clean_query(args.query or "", senders, labels, action)
    include_spam_trash = action in {"delete", "untrash"} or bool(re.search(r"\bin:(trash|spam)\b", args.query or ""))
    if args.execute:
        granted = gmail_token_scopes(account)
        if not granted & CLEAN_ACTION_SCOPES[action]:
            needed = "full" if action == "delete" else "modify"
            raise BridgeError(
                f"{account_id(account)} token lacks a scope for '{action}'. "
                f"Rerun: global-email setup-gmail --account {account_id(account)} --scope-set {needed}"
            )
        if action == "label" and not (args.add_label or args.remove_label):
            raise BridgeError("--action label needs --add-label and/or --remove-label.")
    service = service or gmail_service(account)
    if ids_file:
        # Frozen ids: no live search. Protection is checked on the sampled messages below.
        ids = list(dict.fromkeys(read_ids_file(ids_file)))
        ids = ids[: args.limit] if args.limit > 0 else ids
    else:
        ids = gmail_list_ids(service, query, args.limit, include_spam_trash)
    result: dict[str, Any] = {
        "account": account_id(account),
        "action": action,
        "query": query,
        "protected_senders": senders,
        "protected_labels": labels,
        "matched": len(ids),
        "limit": args.limit,
        "matched_is_capped": args.limit > 0 and len(ids) >= args.limit,
        "dry_run": not args.execute,
    }

    # Size estimate and sender breakdown from a sample (messages.get costs quota per message).
    sample_ids = ids[: args.size_sample] if args.size_sample > 0 else ids
    sizes: list[int] = []
    senders_seen: dict[str, int] = {}
    leaked: list[str] = []
    protected_lower = [s.lower() for s in senders]

    # Sampled on dry runs and before executing, so the guard check also runs right before any change.
    if sample_ids:
        details: dict[str, Any] = {}

        def collect(request_id: str, response: Any, exception: Exception | None) -> None:
            if exception is None:
                details[request_id] = response

        for start in range(0, len(sample_ids), 50):
            batch = service.new_batch_http_request(callback=collect)
            for message_id in sample_ids[start : start + 50]:
                batch.add(
                    service.users().messages().get(
                        userId="me", id=message_id, format="metadata", metadataHeaders=["From"]
                    ),
                    request_id=message_id,
                )
            execute_with_retry(batch.execute, "size sample")
        for message_id, detail in details.items():
            sizes.append(int(detail.get("sizeEstimate") or 0))
            sender = gmail_headers(detail.get("payload", {})).get("from", "")
            senders_seen[sender] = senders_seen.get(sender, 0) + 1
            if any(p in sender.lower() for p in protected_lower) or (
                "STARRED" in labels and "STARRED" in (detail.get("labelIds") or [])
            ):
                leaked.append(message_id)
        sampled = len(sizes)
        total = sum(sizes)
        estimate = int(total * len(ids) / sampled) if sampled else 0
        result.update(
            {
                "size_sampled": sampled,
                "size_bytes_sampled": total,
                "size_bytes_estimated": estimate,
                "size_mb_estimated": round(estimate / 1_000_000, 1),
                "size_is_estimate": sampled < len(ids),
                "top_senders": sorted(senders_seen.items(), key=lambda kv: -kv[1])[:15],
                "protected_matches_in_sample": len(leaked),
            }
        )
        if leaked:
            raise BridgeError(
                f"Guard tripped: {len(leaked)} sampled messages match protected senders/labels; nothing was changed."
            )

    if not args.execute:
        result["note"] = "Dry run: nothing changed. Re-run with --execute to apply."
        return result

    users = service.users().messages()
    if action == "delete":
        done: list[str] = []
        for start in range(0, len(ids), 1000):
            group = ids[start : start + 1000]
            users.batchDelete(userId="me", body={"ids": group}).execute(num_retries=GMAIL_READ_RETRIES)
            done.extend(group)
        failed: list[str] = []
    elif action in {"archive", "label"}:
        body: dict[str, list[str]] = {}
        if action == "archive":
            body["removeLabelIds"] = ["INBOX"]
        else:
            if args.add_label:
                body["addLabelIds"] = arg_values(args.add_label)
            if args.remove_label:
                body["removeLabelIds"] = arg_values(args.remove_label)
        done = []
        for start in range(0, len(ids), 1000):
            group = ids[start : start + 1000]
            users.batchModify(userId="me", body={"ids": group, **body}).execute(num_retries=GMAIL_READ_RETRIES)
            done.extend(group)
        failed = []
    else:  # trash / untrash: per-message endpoints, sent in HTTP batches
        method = users.trash if action == "trash" else users.untrash
        done, failed = run_batches(service, ids, lambda mid: method(userId="me", id=mid), 50, action)

    if args.manifest:
        manifest = Path(args.manifest).expanduser()
        manifest.parent.mkdir(parents=True, exist_ok=True)
        with manifest.open("a") as handle:
            stamp = dt.datetime.now(dt.timezone.utc).isoformat()
            for message_id in done:
                handle.write(json.dumps({"at": stamp, "account": account_id(account), "action": action, "id": message_id}) + "\n")
        result["manifest"] = str(manifest)
    result.update({"applied": len(done), "failed": len(failed), "failed_ids": failed[:50]})
    if action == "trash":
        result["note"] = (
            "Trashed messages still count toward storage until Trash is emptied (Gmail empties it after 30 days). "
            "Undo with --action untrash."
        )
    return result


def password_for_imap(account: dict[str, Any]) -> str:
    if account.get("password_env"):
        value = os.environ.get(str(account["password_env"]))
        if value:
            return value
        raise BridgeError(f"{account_id(account)} password_env is unset: {account['password_env']}")
    if account.get("password_command"):
        try:
            value = subprocess.check_output(
                shlex.split(str(account["password_command"])),
                stderr=subprocess.DEVNULL,
                text=True,
            ).strip()
        except Exception as exc:
            raise BridgeError(f"{account_id(account)} password_command failed.") from exc
        if not value:
            raise BridgeError(f"{account_id(account)} password_command returned no password.")
        return value
    raise BridgeError(f"{account_id(account)} needs password_env or password_command.")


def imap_connect(account: dict[str, Any], *, select: bool = True, readonly: bool = True) -> imaplib.IMAP4_SSL:
    host = str(account.get("imap_host") or "imap.mail.me.com")
    port = int(account.get("imap_port") or 993)
    username = str(account.get("username") or account.get("email") or "")
    if not username:
        raise BridgeError(f"{account_id(account)} IMAP account needs username or email.")
    password = password_for_imap(account)
    try:
        conn = imaplib.IMAP4_SSL(host, port)
        conn.login(username, password)
    except imaplib.IMAP4.error as exc:
        raise BridgeError(f"{account_id(account)} IMAP authentication failed for {username}.") from exc
    if select:
        mailbox = str(account.get("mailbox") or "INBOX")
        status, _ = conn.select(mailbox, readonly=readonly)
        if status != "OK":
            raise BridgeError(f"{account_id(account)} could not select mailbox {mailbox}.")
    return conn


def imap_list_folders(conn: imaplib.IMAP4_SSL) -> list[dict[str, Any]]:
    status, data = conn.list()
    if status != "OK":
        raise BridgeError("IMAP LIST failed.")
    folders: list[dict[str, Any]] = []
    for line in data or []:
        if not isinstance(line, bytes):
            continue
        match = re.match(rb'\((?P<flags>[^)]*)\) (?:"[^"]*"|NIL) (?P<name>.+)$', line)
        if not match:
            continue
        name = match.group("name").decode(errors="replace").strip()
        if name.startswith('"') and name.endswith('"'):
            name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        folders.append({"name": name, "flags": match.group("flags").decode(errors="replace").split()})
    return folders


def imap_special_folder(conn: imaplib.IMAP4_SSL, flag: str) -> str | None:
    """Name of the folder the server marks with a special-use flag such as \\Drafts or \\Sent."""
    try:
        folders = imap_list_folders(conn)
    except (BridgeError, imaplib.IMAP4.error):
        return None
    for folder in folders:
        if flag.lower() in (f.lower() for f in folder["flags"]):
            return folder["name"]
    return None


def imap_quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def imap_criteria(args: argparse.Namespace) -> list[str]:
    criteria: list[str] = ["UNSEEN" if args.unread else "ALL"]
    since = parse_since(args)
    if since:
        criteria.extend(["SINCE", since.strftime("%d-%b-%Y")])
    until = parse_until(args)
    if until:
        criteria.extend(["BEFORE", until.strftime("%d-%b-%Y")])
    if args.query:
        criteria.extend(["TEXT", imap_quote(args.query)])
    if args.sender:
        criteria.extend(["FROM", imap_quote(args.sender)])
    if args.subject:
        criteria.extend(["SUBJECT", imap_quote(args.subject)])
    recipient_terms: list[list[str]] = []
    for recipient in arg_values(getattr(args, "recipient", None)):
        quoted = imap_quote(recipient)
        recipient_terms.extend([["TO", quoted], ["CC", quoted], ["BCC", quoted]])
    if recipient_terms:
        criteria.extend(imap_or(recipient_terms))
    return criteria


def imap_or(terms: list[list[str]]) -> list[str]:
    if not terms:
        return []
    if len(terms) == 1:
        return terms[0]
    return ["OR"] + terms[0] + imap_or(terms[1:])


def imap_fetch_header(conn: imaplib.IMAP4_SSL, uid: bytes) -> email.message.Message:
    status, data = conn.uid("FETCH", uid, "(BODY.PEEK[HEADER.FIELDS (FROM TO CC BCC SUBJECT DATE MESSAGE-ID)] FLAGS)")
    if status != "OK":
        raise BridgeError(f"Could not fetch IMAP header for UID {uid.decode()}.")
    for item in data:
        if isinstance(item, tuple):
            return email.message_from_bytes(item[1])
    raise BridgeError(f"Malformed IMAP header response for UID {uid.decode()}.")


def imap_search(account: dict[str, Any], args: argparse.Namespace) -> list[dict[str, Any]]:
    conn = imap_connect(account)
    try:
        status, data = conn.uid("SEARCH", None, *imap_criteria(args))
        if status != "OK":
            raise BridgeError(f"{account_id(account)} IMAP search failed.")
        uids = (data[0] or b"").split()
        uids = list(reversed(uids))[: args.limit]
        results: list[dict[str, Any]] = []
        for uid in uids:
            msg = imap_fetch_header(conn, uid)
            headers = headers_from_message(msg)
            results.append(
                {
                    "account": account_id(account),
                    "account_email": account.get("email"),
                    "provider": "imap",
                    "message_id": uid.decode(),
                    "date": headers["date"],
                    "date_iso": parsed_date(headers["date"]),
                    "from": headers["from"],
                    "to": headers["to"],
                    "cc": headers["cc"],
                    "bcc": headers["bcc"],
                    "subject": headers["subject"],
                    "snippet": "",
                    "mailbox": account.get("mailbox") or "INBOX",
                }
            )
        return results
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def imap_read(
    account: dict[str, Any], message_id: str, save_dir: str | None = None, pdf_text: bool = False
) -> dict[str, Any]:
    conn = imap_connect(account)
    try:
        status, data = conn.uid("FETCH", message_id.encode(), "(BODY.PEEK[])")
        if status != "OK":
            raise BridgeError(f"{account_id(account)} could not fetch IMAP UID {message_id}.")
        raw = None
        for item in data:
            if isinstance(item, tuple):
                raw = item[1]
                break
        if raw is None:
            # A server answers OK with no data when the UID is not in the selected mailbox.
            if not any(data):
                raise BridgeError(
                    f"Message not found: {account_id(account)} has no message with UID {message_id} in "
                    f"{account.get('mailbox') or 'INBOX'}. Use a message_id from a search of this same account; "
                    "the message may also have been moved or deleted."
                )
            raise BridgeError(f"Malformed IMAP read response for UID {message_id}.")
        msg = email.message_from_bytes(raw)
        headers = headers_from_message(msg)
        body = body_from_email_message(msg)
        return {
            "account": account_id(account),
            "account_email": account.get("email"),
            "provider": "imap",
            "message_id": message_id,
            "date": headers["date"],
            "date_iso": parsed_date(headers["date"]),
            "from": headers["from"],
            "to": headers["to"],
            "cc": headers["cc"],
            "bcc": headers["bcc"],
            "subject": headers["subject"],
            "snippet": snippet(body),
            "mailbox": account.get("mailbox") or "INBOX",
            "body": body,
            "attachments": save_attachments(email_message_attachments(msg), save_dir, pdf_text),
        }
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def imap_recent_threads(account: dict[str, Any], args: argparse.Namespace) -> list[dict[str, Any]]:
    scan_args = argparse.Namespace(**vars(args))
    scan_args.limit = max(args.scan_limit, args.limit * args.messages_per_thread)
    messages = imap_search(account, scan_args)
    groups: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    for message in messages:
        subject_key = normalized_subject(message.get("subject"))
        key = f"subject:{subject_key}" if subject_key else f"uid:{message.get('message_id')}"
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(message)

    summaries: list[dict[str, Any]] = []
    for key in order[: args.limit]:
        group = groups[key]
        hydrated: list[dict[str, Any]] = []
        for message in sorted(group, key=message_sort_key, reverse=True)[: args.messages_per_thread]:
            try:
                hydrated_message = imap_read(account, str(message["message_id"]))
                hydrated_message.pop("body", None)
                hydrated.append(hydrated_message)
            except BridgeError:
                hydrated.append(message)
        all_messages_by_id = {str(message.get("message_id")): message for message in group}
        for hydrated_message in hydrated:
            all_messages_by_id[str(hydrated_message.get("message_id"))] = hydrated_message
        summaries.append(
            thread_summary(
                account=account,
                provider="imap",
                thread_id=key,
                messages=list(all_messages_by_id.values()),
                messages_per_thread=args.messages_per_thread,
                approximate=True,
            )
        )
    return summaries


def imap_create_draft(account: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    if not args.body and not args.body_file:
        raise BridgeError("create-draft requires --body or --body-file.")
    if not args.to:
        raise BridgeError("create-draft requires --to for iCloud/IMAP accounts.")
    from_addr = args.from_addr or account.get("email")
    message = build_plain_message(
        from_addr=from_addr,
        to=args.to,
        cc=args.cc,
        bcc=args.bcc,
        subject=args.subject,
        body=read_body_arg(args),
        attachments=getattr(args, "attach", None),
    )
    conn = imap_connect(account, select=False)
    try:
        mailbox = str(account.get("drafts_mailbox") or imap_special_folder(conn, "\\Drafts") or "Drafts")
        mailbox_arg = imap_quote(mailbox) if re.search(r'[\s"]', mailbox) else mailbox
        status, data = conn.append(mailbox_arg, None, imaplib.Time2Internaldate(dt.datetime.now().astimezone()), message.as_bytes())
        if status != "OK":
            detail = data[0].decode(errors="replace") if data else "unknown error"
            raise BridgeError(f"{account_id(account)} could not append draft to {mailbox}: {detail}")
        append_uid = ""
        if data and data[0]:
            append_uid = data[0].decode(errors="replace") if isinstance(data[0], bytes) else str(data[0])
        return {
            "account": account_id(account),
            "account_email": account.get("email"),
            "provider": "imap",
            "draft_mailbox": mailbox,
            "append_uid": append_uid,
            "to": args.to,
            "cc": args.cc,
            "bcc": args.bcc,
            "subject": args.subject,
        }
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def smtp_username(account: dict[str, Any]) -> str:
    explicit = account.get("smtp_username")
    if explicit:
        return str(explicit)
    username = str(account.get("username") or account.get("email") or "")
    if "@" in username:
        return username
    return f"{username}@icloud.com"


def smtp_send(account: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    if not args.body and not args.body_file:
        raise BridgeError("send requires --body or --body-file.")
    if not args.to:
        raise BridgeError("send requires --to.")
    from_addr = args.from_addr or account.get("email")

    reply_to_mid: str | None = None
    references: str | None = None
    reply_message_id = getattr(args, "reply_message_id", None)
    if reply_message_id:
        conn = imap_connect(account)
        try:
            status, data = conn.uid("FETCH", reply_message_id.encode(), "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID REFERENCES)])")
            if status == "OK":
                for item in data:
                    if isinstance(item, tuple):
                        hdr = email.message_from_bytes(item[1])
                        reply_to_mid = normalize_header(hdr.get("Message-ID"))
                        references = normalize_header(hdr.get("References"))
                        break
        finally:
            try:
                conn.logout()
            except Exception:
                pass

    message = build_plain_message(
        from_addr=from_addr,
        to=args.to,
        cc=args.cc,
        bcc=args.bcc,
        subject=args.subject,
        body=read_body_arg(args),
        reply_to_message_id=reply_to_mid,
        references=references,
        attachments=getattr(args, "attach", None),
    )
    host = str(account.get("smtp_host") or "smtp.mail.me.com")
    port = int(account.get("smtp_port") or 587)
    username = smtp_username(account)
    password = password_for_imap(account)
    recipients = split_addresses(args.to) + split_addresses(args.cc) + split_addresses(args.bcc)
    try:
        with smtplib.SMTP(host, port, timeout=30) as smtp:
            smtp.ehlo()
            smtp.starttls()
            smtp.ehlo()
            smtp.login(username, password)
            smtp.send_message(message, from_addr=from_addr, to_addrs=recipients)
    except smtplib.SMTPException as exc:
        raise BridgeError(f"{account_id(account)} SMTP send failed via {host}:{port} as {username}: {exc}") from exc
    return {
        "account": account_id(account),
        "account_email": account.get("email"),
        "provider": "smtp",
        "smtp_host": host,
        "smtp_username": username,
        "from": from_addr,
        "to": args.to,
        "cc": args.cc,
        "bcc": args.bcc,
        "subject": args.subject,
    }


# --- Microsoft 365 / Outlook.com via Microsoft Graph -------------------------------------
# Public-client app registration ("Global Email", multitenant + personal accounts, no secret).
# A public client ID is not a credential; tokens stay in each account's local token cache.
GRAPH_DEFAULT_CLIENT_ID = os.environ.get("GLOBAL_EMAIL_MS_CLIENT_ID", "f1c66df7-364b-4197-8a40-9ace4c58e3d3")
GRAPH_DEFAULT_AUTHORITY = "https://login.microsoftonline.com/common"
GRAPH_BASE = "https://graph.microsoft.com/v1.0"
GRAPH_SCOPES = ["Mail.ReadWrite", "Mail.Send", "Calendars.ReadWrite", "User.Read"]  # MSAL adds offline_access/openid/profile.
GRAPH_READ_RETRIES = 4
GRAPH_LIST_FIELDS = (
    "id,conversationId,receivedDateTime,sentDateTime,from,toRecipients,ccRecipients,"
    "bccRecipients,subject,bodyPreview,isRead,isDraft,internetMessageId,parentFolderId"
)


def require_msal():
    try:
        import msal  # type: ignore
    except ImportError as exc:
        raise BridgeError("Microsoft accounts need the msal package: uv pip install msal") from exc
    return msal


def graph_token_path(account: dict[str, Any]) -> Path:
    value = account.get("token_path") or GLOBAL_EMAIL_HOME / "tokens" / f"{account_id(account)}-microsoft.json"
    return Path(str(value)).expanduser()


def graph_app(account: dict[str, Any]):
    msal = require_msal()
    cache = msal.SerializableTokenCache()
    token_path = graph_token_path(account)
    if token_path.exists():
        cache.deserialize(token_path.read_text())
    app = msal.PublicClientApplication(
        str(account.get("client_id") or GRAPH_DEFAULT_CLIENT_ID),
        authority=str(account.get("authority") or GRAPH_DEFAULT_AUTHORITY),
        token_cache=cache,
    )
    return app, cache, token_path


def graph_save_cache(cache: Any, token_path: Path) -> None:
    if not cache.has_state_changed:
        return
    token_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(token_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(cache.serialize())


def graph_access_token(account: dict[str, Any]) -> str:
    app, cache, token_path = graph_app(account)
    wanted = str(account.get("email") or "").lower()
    cached = app.get_accounts()
    chosen = [a for a in cached if str(a.get("username", "")).lower() == wanted] or cached[:1]
    result = app.acquire_token_silent(GRAPH_SCOPES, account=chosen[0]) if chosen else None
    graph_save_cache(cache, token_path)
    if not result or "access_token" not in result:
        detail = (result or {}).get("error_description") or "no cached sign-in"
        raise BridgeError(
            f"{account_id(account)} Microsoft sign-in needed ({' '.join(str(detail).split())[:200]}). "
            f"Run: global-email setup-microsoft --account {account_id(account)}"
        )
    return str(result["access_token"])


def _graph_http(method: str, url: str, headers: dict[str, str], data: bytes | None) -> tuple[int, dict[str, str], bytes]:
    import urllib.error
    import urllib.request

    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers or {}), exc.read()


# Tests replace this with a fake: (method, url, headers, data) -> (status, headers, body bytes).
GRAPH_TRANSPORT = _graph_http


def graph_request(
    account: dict[str, Any],
    method: str,
    path_or_url: str,
    *,
    params: dict[str, Any] | None = None,
    json_body: Any = None,
    data: bytes | None = None,
    content_type: str | None = None,
    raw: bool = False,
    extra_headers: dict[str, str] | None = None,
) -> Any:
    import time
    import urllib.parse

    url = path_or_url if path_or_url.startswith("https://") else GRAPH_BASE + path_or_url
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
    headers = {
        "Authorization": f"Bearer {graph_access_token(account)}",
        "Prefer": 'IdType="ImmutableId"',
        "Accept": "application/json",
    }
    headers.update(extra_headers or {})
    if json_body is not None:
        data = json.dumps(json_body).encode()
        content_type = "application/json"
    if content_type:
        headers["Content-Type"] = content_type
    attempts = GRAPH_READ_RETRIES if method == "GET" else 1  # never retry writes or sends
    for attempt in range(attempts):
        status, resp_headers, body = GRAPH_TRANSPORT(method, url, headers, data)
        if status in (429, 503, 504) and attempt + 1 < attempts:
            wait = resp_headers.get("Retry-After") or resp_headers.get("retry-after") or str(2**attempt)
            time.sleep(min(float(wait) if str(wait).isdigit() else 2**attempt, 30))
            continue
        break
    if status >= 400:
        try:
            error = json.loads(body or b"{}").get("error", {})
            detail = f"{error.get('code', status)}: {error.get('message', '')}"
        except Exception:
            detail = str(status)
        raise BridgeError(f"{account_id(account)} Microsoft Graph {method} failed ({' '.join(detail.split())[:300]})")
    if raw:
        return body
    return json.loads(body) if body else {}


def graph_quote_id(message_id: str) -> str:
    import urllib.parse

    return urllib.parse.quote(message_id, safe="")


def graph_kql_value(value: str) -> str:
    # Inside the outer $search quotes, phrase quotes are escaped with a backslash.
    cleaned = " ".join(value.replace("\\", " ").replace('"', " ").split())
    return '\\"' + cleaned + '\\"' if re.search(r"[\s:()]", cleaned) else cleaned


def graph_query_params(args: argparse.Namespace, limit: int) -> dict[str, Any]:
    """KQL $search when any text filter is present (Graph forbids $orderby with it), else $filter."""
    since = parse_since(args)
    until = parse_until(args)
    terms: list[str] = []
    if args.query:
        terms.append(args.query)
    if args.sender:
        terms.append(f"from:{graph_kql_value(args.sender)}")
    if args.subject:
        terms.append(f"subject:{graph_kql_value(args.subject)}")
    recipients = [f"recipients:{graph_kql_value(r)}" for r in arg_values(getattr(args, "recipient", None))]
    if recipients:
        terms.append("(" + " OR ".join(recipients) + ")")
    params: dict[str, Any] = {"$select": GRAPH_LIST_FIELDS, "$top": max(1, min(limit, 100))}
    if terms:
        if since:
            terms.append(f"received>={since.isoformat()}")
        if until:
            terms.append(f"received<{until.isoformat()}")
        params["$search"] = '"' + " AND ".join(terms) + '"'
        return params
    filters: list[str] = []
    if since:
        filters.append(f"receivedDateTime ge {since.isoformat()}T00:00:00Z")
    if until:
        filters.append(f"receivedDateTime lt {until.isoformat()}T00:00:00Z")
    if args.unread:
        filters.append("isRead eq false")
    if filters:
        params["$filter"] = " and ".join(filters)
    params["$orderby"] = "receivedDateTime desc"
    return params


def graph_address(entry: dict[str, Any] | None) -> str:
    detail = (entry or {}).get("emailAddress") or {}
    name, address = detail.get("name") or "", detail.get("address") or ""
    if name and address and name != address:
        return email.utils.formataddr((name, address))
    return address or name


def graph_addresses(entries: list[dict[str, Any]] | None) -> str:
    return ", ".join(a for a in (graph_address(e) for e in entries or []) if a)


def graph_sent_folder_id(account: dict[str, Any]) -> str | None:
    """Id of the account's Sent Items folder, or None when Graph will not say (callers then compare addresses)."""
    try:
        return graph_request(account, "GET", "/me/mailFolders/sentitems", params={"$select": "id"}).get("id")
    except Exception:
        return None


def graph_is_sent(account: dict[str, Any], item: dict[str, Any], sent_folder_id: str | None) -> bool:
    if sent_folder_id and item.get("parentFolderId"):
        return item["parentFolderId"] == sent_folder_id
    sender = ((item.get("from") or {}).get("emailAddress") or {}).get("address") or ""
    return bool(sender) and sender.lower() == str(account.get("email") or "").lower()


def graph_metadata_message(
    account: dict[str, Any], item: dict[str, Any], sent_folder_id: str | None = None
) -> dict[str, Any]:
    when = item.get("receivedDateTime") or item.get("sentDateTime") or ""
    return {
        "account": account_id(account),
        "account_email": account.get("email"),
        "provider": "microsoft",
        "message_id": item.get("id"),
        "thread_id": item.get("conversationId"),
        "folder_id": item.get("parentFolderId"),
        "is_sent": graph_is_sent(account, item, sent_folder_id),
        "date": when,
        "date_iso": when.replace("Z", "+00:00") if when else None,
        "from": graph_address(item.get("from")),
        "to": graph_addresses(item.get("toRecipients")),
        "cc": graph_addresses(item.get("ccRecipients")),
        "bcc": graph_addresses(item.get("bccRecipients")),
        "subject": item.get("subject") or "",
        "snippet": snippet(item.get("bodyPreview") or ""),
        "labels": [label for label, on in (("UNREAD", not item.get("isRead", True)), ("DRAFT", item.get("isDraft"))) if on],
    }


def graph_list(account: dict[str, Any], args: argparse.Namespace, limit: int) -> list[dict[str, Any]]:
    params = graph_query_params(args, limit)
    page = graph_request(account, "GET", "/me/messages", params=params)
    unread_only = bool(args.unread and "$search" in params)  # KQL has no reliable unread term
    items: list[dict[str, Any]] = []
    while True:
        items.extend(i for i in page.get("value") or [] if not (unread_only and i.get("isRead", True)))
        next_link = page.get("@odata.nextLink")
        if len(items) >= limit or not next_link:
            break
        page = graph_request(account, "GET", next_link)
    sent_folder_id = graph_sent_folder_id(account) if items else None
    return [graph_metadata_message(account, item, sent_folder_id) for item in items[:limit]]


def graph_search(account: dict[str, Any], args: argparse.Namespace) -> list[dict[str, Any]]:
    return graph_list(account, args, args.limit)


GRAPH_SEARCH_CAP = 250  # Graph stops paging $search (KQL) results at roughly this many, with no next link


def graph_search_cap_warning(account: dict[str, Any], args: argparse.Namespace, count: int) -> dict[str, str] | None:
    """Graph silently ends KQL searches near 250 results; say so instead of letting a job undercount."""
    if count < GRAPH_SEARCH_CAP or count >= args.limit or "$search" not in graph_query_params(args, args.limit):
        return None
    return {
        "account": account_id(account),
        "warning": f"Microsoft search returned {count} messages and stopped before --limit {args.limit}. "
        "Graph caps KQL searches near 250 results, so there may be more. "
        "Narrow the window with --since and --until and search each window.",
    }


def graph_recent_threads(account: dict[str, Any], args: argparse.Namespace) -> list[dict[str, Any]]:
    messages = graph_list(account, args, max(args.scan_limit, args.limit * args.messages_per_thread))
    messages.sort(key=message_sort_key, reverse=True)
    groups: dict[str, list[dict[str, Any]]] = {}
    for message in messages:
        groups.setdefault(str(message.get("thread_id") or message.get("message_id")), []).append(message)
    return [
        thread_summary(
            account=account,
            provider="microsoft",
            thread_id=key,
            messages=group,
            messages_per_thread=args.messages_per_thread,
        )
        for key, group in list(groups.items())[: args.limit]
    ]


def graph_read(
    account: dict[str, Any], message_id: str, save_dir: str | None = None, pdf_text: bool = False
) -> dict[str, Any]:
    path = f"/me/messages/{graph_quote_id(message_id)}"
    meta = graph_request(account, "GET", path, params={"$select": GRAPH_LIST_FIELDS})
    raw = graph_request(account, "GET", path + "/$value", raw=True, extra_headers={"Accept": "*/*"})
    msg = email.message_from_bytes(raw)
    body = body_from_email_message(msg)
    result = graph_metadata_message(account, meta, graph_sent_folder_id(account))
    result.update(
        {
            "message_id_header": meta.get("internetMessageId") or normalize_header(msg.get("Message-ID")),
            "snippet": snippet(body) or result["snippet"],
            "body": body,
            "attachments": save_attachments(email_message_attachments(msg), save_dir, pdf_text),
        }
    )
    return result


def graph_reply_headers(account: dict[str, Any], reply_message_id: str | None) -> tuple[str | None, str | None]:
    if not reply_message_id:
        return None, None
    item = graph_request(
        account,
        "GET",
        f"/me/messages/{graph_quote_id(reply_message_id)}",
        params={"$select": "internetMessageId,internetMessageHeaders"},
    )
    references = next(
        (h.get("value") for h in item.get("internetMessageHeaders") or [] if str(h.get("name", "")).lower() == "references"),
        None,
    )
    return item.get("internetMessageId"), references


def graph_mime(account: dict[str, Any], args: argparse.Namespace, verb: str) -> bytes:
    if not args.body and not args.body_file:
        raise BridgeError(f"{verb} requires --body or --body-file.")
    reply_to_mid, references = graph_reply_headers(account, getattr(args, "reply_message_id", None))
    message = build_plain_message(
        from_addr=args.from_addr or account.get("email"),
        to=args.to,
        cc=args.cc,
        bcc=args.bcc,
        subject=args.subject,
        body=read_body_arg(args),
        reply_to_message_id=reply_to_mid,
        references=references,
        attachments=getattr(args, "attach", None),
    )
    # Graph accepts a whole MIME message as base64 text/plain for both drafts and sendMail.
    return base64.b64encode(message.as_bytes())


def graph_create_draft(account: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    created = graph_request(account, "POST", "/me/messages", data=graph_mime(account, args, "create-draft"), content_type="text/plain")
    return {
        "account": account_id(account),
        "account_email": account.get("email"),
        "provider": "microsoft",
        "draft_id": created.get("id"),
        "thread_id": created.get("conversationId"),
        "web_link": created.get("webLink"),
        "to": args.to,
        "cc": args.cc,
        "bcc": args.bcc,
        "subject": args.subject,
    }


def graph_send(account: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    if not args.to:
        raise BridgeError("send requires --to.")
    graph_request(account, "POST", "/me/sendMail", data=graph_mime(account, args, "send"), content_type="text/plain")
    return {
        "account": account_id(account),
        "account_email": account.get("email"),
        "provider": "microsoft",
        "from": args.from_addr or account.get("email"),
        "to": args.to,
        "cc": args.cc,
        "bcc": args.bcc,
        "subject": args.subject,
    }


# --- Calendar ---------------------------------------------------------------------------
# Provider-neutral core: every provider returns events in one shape (calendar_event), and the
# CALENDAR_PROVIDERS table maps a provider name to its list/create functions. Adding a provider
# (for example Google Calendar) means writing those two functions and adding one table entry;
# the commands, sorting, filtering and output do not change.
#
# Event shape: account, account_email, provider, event_id, calendar, title, start, end, all_day,
# timezone, location, organizer, attendees [{email, name, response}], my_response, online_meeting_url,
# show_as, cancelled, web_link, snippet.


def local_zone() -> dt.tzinfo:
    name = os.environ.get("GLOBAL_EMAIL_TZ") or os.environ.get("TZ")
    if name:
        try:
            from zoneinfo import ZoneInfo

            return ZoneInfo(name)
        except Exception:
            pass
    return dt.datetime.now().astimezone().tzinfo or dt.timezone.utc


def calendar_window(args: argparse.Namespace) -> tuple[dt.datetime, dt.datetime]:
    zone = local_zone()
    if getattr(args, "start", None):
        try:
            start = dt.datetime.combine(dt.date.fromisoformat(args.start), dt.time(), tzinfo=zone)
        except ValueError as exc:
            raise BridgeError("--start must be YYYY-MM-DD") from exc
    else:
        start = dt.datetime.now(zone).replace(hour=0, minute=0, second=0, microsecond=0)
    days = int(getattr(args, "days", None) or 7)
    if days < 1 or days > 366:
        raise BridgeError("--days must be between 1 and 366")
    return start, start + dt.timedelta(days=days)


def parse_event_time(value: str, name: str) -> dt.datetime:
    """Accept YYYY-MM-DDTHH:MM (local time) or a full ISO time with offset."""
    try:
        parsed = dt.datetime.fromisoformat(value)
    except ValueError as exc:
        raise BridgeError(f"{name} must look like 2026-12-05T14:30") from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=local_zone())


def calendar_event(account: dict[str, Any], provider: str, **fields: Any) -> dict[str, Any]:
    event = {
        "account": account_id(account),
        "account_email": account.get("email"),
        "provider": provider,
        "event_id": None,
        "calendar": None,
        "title": "",
        "start": None,
        "end": None,
        "all_day": False,
        "timezone": None,
        "location": "",
        "organizer": "",
        "attendees": [],
        "my_response": None,
        "online_meeting_url": None,
        "show_as": None,
        "cancelled": False,
        "web_link": None,
        "snippet": "",
    }
    event.update(fields)
    return event


def event_matches(event: dict[str, Any], args: argparse.Namespace) -> bool:
    query = (getattr(args, "query", None) or "").lower()
    if query:
        haystack = " ".join([event["title"], event["location"], event["snippet"], event["organizer"]]).lower()
        if query not in haystack:
            return False
    attendee = (getattr(args, "attendee", None) or "").lower()
    if attendee:
        people = [event["organizer"]] + [f"{a.get('name', '')} {a.get('email', '')}" for a in event["attendees"]]
        if not any(attendee in person.lower() for person in people):
            return False
    if event["cancelled"] and not getattr(args, "include_cancelled", False):
        return False
    return True


GRAPH_EVENT_FIELDS = (
    "id,subject,start,end,isAllDay,location,organizer,attendees,responseStatus,onlineMeeting,"
    "onlineMeetingUrl,showAs,isCancelled,webLink,bodyPreview,originalStartTimeZone"
)


def graph_event_time(value: dict[str, Any] | None, all_day: bool, zone: dt.tzinfo) -> str | None:
    if not value or not value.get("dateTime"):
        return None
    # Requested with Prefer: outlook.timezone="UTC", so dateTime is UTC without an offset.
    moment = dt.datetime.fromisoformat(value["dateTime"][:26]).replace(tzinfo=dt.timezone.utc)
    if all_day:
        return moment.date().isoformat()
    return moment.astimezone(zone).isoformat(timespec="minutes")


def graph_calendar_event(account: dict[str, Any], item: dict[str, Any], zone: dt.tzinfo) -> dict[str, Any]:
    all_day = bool(item.get("isAllDay"))
    attendees = [
        {
            "email": (a.get("emailAddress") or {}).get("address", ""),
            "name": (a.get("emailAddress") or {}).get("name", ""),
            "response": (a.get("status") or {}).get("response"),
        }
        for a in item.get("attendees") or []
    ]
    return calendar_event(
        account,
        "microsoft",
        event_id=item.get("id"),
        calendar="primary",
        title=item.get("subject") or "",
        start=graph_event_time(item.get("start"), all_day, zone),
        end=graph_event_time(item.get("end"), all_day, zone),
        all_day=all_day,
        timezone=item.get("originalStartTimeZone"),
        location=((item.get("location") or {}).get("displayName") or ""),
        organizer=graph_address(item.get("organizer")),
        attendees=attendees,
        my_response=(item.get("responseStatus") or {}).get("response"),
        online_meeting_url=(item.get("onlineMeeting") or {}).get("joinUrl") or item.get("onlineMeetingUrl"),
        show_as=item.get("showAs"),
        cancelled=bool(item.get("isCancelled")),
        web_link=item.get("webLink"),
        snippet=snippet(item.get("bodyPreview") or ""),
    )


def graph_list_events(account: dict[str, Any], args: argparse.Namespace) -> list[dict[str, Any]]:
    start, end = calendar_window(args)
    zone = local_zone()
    params = {
        "startDateTime": start.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        "endDateTime": end.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        "$select": GRAPH_EVENT_FIELDS,
        "$orderby": "start/dateTime",
        "$top": 100,
    }
    headers = {"Prefer": 'outlook.timezone="UTC", IdType="ImmutableId"'}
    page = graph_request(account, "GET", "/me/calendarView", params=params, extra_headers=headers)
    items: list[dict[str, Any]] = []
    while True:
        items.extend(page.get("value") or [])
        next_link = page.get("@odata.nextLink")
        if not next_link or len(items) >= 1000:
            break
        page = graph_request(account, "GET", next_link, extra_headers=headers)
    return [graph_calendar_event(account, item, zone) for item in items]


def graph_create_event(account: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    start = parse_event_time(args.start, "--start")
    end = parse_event_time(args.end, "--end") if args.end else start + dt.timedelta(minutes=int(args.minutes or 30))
    if end <= start:
        raise BridgeError("--end must be after --start")
    body: dict[str, Any] = {
        "subject": args.title,
        "start": {"dateTime": start.astimezone(dt.timezone.utc).replace(tzinfo=None).isoformat(), "timeZone": "UTC"},
        "end": {"dateTime": end.astimezone(dt.timezone.utc).replace(tzinfo=None).isoformat(), "timeZone": "UTC"},
    }
    if args.location:
        body["location"] = {"displayName": args.location}
    if args.description:
        body["body"] = {"contentType": "text", "content": args.description}
    attendees = split_addresses(args.attendees)
    if attendees:
        body["attendees"] = [{"emailAddress": {"address": a}, "type": "required"} for a in attendees]
    if args.online:
        body["isOnlineMeeting"] = True
        body["onlineMeetingProvider"] = "teamsForBusiness"
    created = graph_request(account, "POST", "/me/events", json_body=body,
                            extra_headers={"Prefer": 'outlook.timezone="UTC", IdType="ImmutableId"'})
    event = graph_calendar_event(account, created, local_zone())
    event["invitations_sent_to"] = attendees
    return event


# provider -> (list events, create event). Register new calendar providers here.
CALENDAR_PROVIDERS: dict[str, tuple[Any, Any]] = {
    "microsoft": (graph_list_events, graph_create_event),
}


def calendar_provider(account: dict[str, Any]) -> tuple[Any, Any] | None:
    if account.get("calendar") is False:
        return None
    return CALENDAR_PROVIDERS.get(str(account.get("provider") or "").lower())


def provider_status(account: dict[str, Any]) -> dict[str, Any]:
    provider = str(account.get("provider") or "").lower()
    status: dict[str, Any] = {
        "id": account_id(account),
        "email": account.get("email"),
        "provider": provider,
    }
    if provider == "gmail":
        token_path = Path(str(account.get("token_path") or "")).expanduser()
        client_secret_path = Path(str(account.get("client_secret_path") or "")).expanduser()
        status.update(
            {
                "token_path": str(token_path) if str(token_path) != "." else "",
                "token_exists": token_path.exists(),
                "client_secret_exists": client_secret_path.exists(),
                "ready": token_path.exists() and client_secret_path.exists(),
            }
        )
    elif provider == "imap":
        status.update(
            {
                "imap_host": account.get("imap_host") or "imap.mail.me.com",
                "mailbox": account.get("mailbox") or "INBOX",
                "has_password_env": bool(account.get("password_env")),
                "has_password_command": bool(account.get("password_command")),
                "ready": bool(account.get("password_env") or account.get("password_command")),
            }
        )
    elif provider == "microsoft":
        token_path = graph_token_path(account)
        status.update(
            {
                "token_path": str(token_path),
                "token_exists": token_path.exists(),
                "client_id": str(account.get("client_id") or GRAPH_DEFAULT_CLIENT_ID),
                "ready": token_path.exists(),
            }
        )
    else:
        status.update({"ready": False, "error": "Unsupported provider"})
    status["calendar"] = calendar_provider(account) is not None
    return status


def cmd_accounts(args: argparse.Namespace) -> None:
    config = load_config(Path(args.config).expanduser())
    selected = select_accounts(config, args.account)
    json_print({"ok": True, "accounts": [provider_status(a) for a in selected]})


def cmd_config_template(_: argparse.Namespace) -> None:
    json_print(
        {
            "accounts": [
                {
                    "id": "gmail-primary",
                    "provider": "gmail",
                    "email": "primary@example.com",
                    "client_secret_path": "~/.global-email/google-oauth-client.json",
                    "token_path": "~/.global-email/tokens/gmail-primary.json",
                },
                {
                    "id": "gmail-secondary",
                    "provider": "gmail",
                    "email": "secondary@example.com",
                    "client_secret_path": "~/.global-email/google-oauth-client.json",
                    "token_path": "~/.global-email/tokens/gmail-secondary.json",
                },
                {
                    "id": "icloud",
                    "provider": "imap",
                    "email": "name@icloud.com",
                    "username": "name@icloud.com",
                    "imap_host": "imap.mail.me.com",
                    "imap_port": 993,
                    "mailbox": "INBOX",
                    "drafts_mailbox": "Drafts",
                    "sent_mailbox": "Sent Messages",
                    "smtp_host": "smtp.mail.me.com",
                    "smtp_port": 587,
                    "smtp_username": "name@icloud.com",
                    "password_command": "security find-generic-password -a name@icloud.com -s global-email-icloud -w",
                },
                {
                    "id": "yahoo",
                    "preset": "yahoo",
                    "email": "name@yahoo.com",
                    "password_env": "YAHOO_APP_PASSWORD",
                },
                {
                    "id": "outlook-work",
                    "provider": "microsoft",
                    "email": "name@yourcompany.com",
                    "token_path": "~/.global-email/tokens/outlook-work.json",
                },
            ]
        }
    )


def error_text(exc: Exception) -> str:
    if isinstance(exc, BridgeError):
        error = str(exc)
    else:
        error = f"{type(exc).__name__}: {exc}"
    error = " ".join(error.split())
    if len(error) > 500:
        error = error[:497].rstrip() + "..."
    return error


def account_error(account: dict[str, Any], exc: Exception) -> dict[str, str]:
    error = error_text(exc)
    RUN_ERROR_KINDS.append(f"{str(account.get('provider') or 'unknown').lower()}:{error_kind(error)}")
    log_local_error(error, exc)
    return {"account": account_id(account), "error": error}


def cmd_search(args: argparse.Namespace) -> None:
    config = load_config(Path(args.config).expanduser())
    selected = select_accounts(config, args.account)
    results: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    for account in selected:
        provider = str(account.get("provider") or "").lower()
        try:
            if provider == "gmail":
                results.extend(gmail_search(account, args))
            elif provider == "imap":
                results.extend(imap_search(account, args))
            elif provider == "microsoft":
                found = graph_search(account, args)
                results.extend(found)
                warning = graph_search_cap_warning(account, args, len(found))
                if warning:
                    warnings.append(warning)
            else:
                raise BridgeError(f"Unsupported provider: {provider}")
        except Exception as exc:
            errors.append(account_error(account, exc))
    results.sort(key=lambda item: item.get("date_iso") or item.get("date") or "", reverse=True)
    out: dict[str, Any] = {"ok": not errors, "results": results[: args.limit], "errors": errors}
    if warnings:
        out["warnings"] = warnings
    json_print(out)


def cmd_recent(args: argparse.Namespace) -> None:
    config = load_config(Path(args.config).expanduser())
    selected = select_accounts(config, args.account)
    threads: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for account in selected:
        provider = str(account.get("provider") or "").lower()
        try:
            if provider == "gmail":
                threads.extend(gmail_recent_threads(account, args))
            elif provider == "imap":
                threads.extend(imap_recent_threads(account, args))
            elif provider == "microsoft":
                threads.extend(graph_recent_threads(account, args))
            else:
                raise BridgeError(f"Unsupported provider: {provider}")
        except Exception as exc:
            errors.append(account_error(account, exc))
    threads.sort(key=lambda item: item.get("latest_date_iso") or item.get("latest_date") or "", reverse=True)
    json_print({"ok": not errors, "threads": threads[: args.limit], "errors": errors})


def cmd_read(args: argparse.Namespace) -> None:
    config = load_config(Path(args.config).expanduser())
    selected = select_accounts(config, [args.account])
    if len(selected) != 1:
        raise BridgeError("read requires exactly one account.")
    account = selected[0]
    provider = str(account.get("provider") or "").lower()
    if args.pdf_text and not args.save_attachments:
        raise BridgeError("--pdf-text requires --save-attachments DIR.")
    if provider == "gmail":
        result = gmail_read(account, args.message_id, args.save_attachments, args.pdf_text)
    elif provider == "imap":
        result = imap_read(account, args.message_id, args.save_attachments, args.pdf_text)
    elif provider == "microsoft":
        result = graph_read(account, args.message_id, args.save_attachments, args.pdf_text)
    else:
        raise BridgeError(f"Unsupported provider: {provider}")
    json_print({"ok": True, "message": result})


def cmd_create_draft(args: argparse.Namespace) -> None:
    config = load_config(Path(args.config).expanduser())
    selected = select_accounts(config, [args.account])
    if len(selected) != 1:
        raise BridgeError("create-draft requires exactly one account.")
    account = selected[0]
    provider = str(account.get("provider") or "").lower()
    if provider == "gmail":
        result = gmail_create_draft(account, args)
    elif provider == "imap":
        result = imap_create_draft(account, args)
    elif provider == "microsoft":
        result = graph_create_draft(account, args)
    else:
        raise BridgeError(f"Unsupported provider: {provider}")
    json_print({"ok": True, "draft": result})


def cmd_send(args: argparse.Namespace) -> None:
    config = load_config(Path(args.config).expanduser())
    selected = select_accounts(config, [args.account])
    if len(selected) != 1:
        raise BridgeError("send requires exactly one account.")
    account = selected[0]
    provider = str(account.get("provider") or "").lower()
    if provider == "gmail":
        result = gmail_send(account, args)
    elif provider == "imap":
        result = smtp_send(account, args)
    elif provider == "microsoft":
        result = graph_send(account, args)
    else:
        raise BridgeError(f"Unsupported provider: {provider}")
    json_print({"ok": True, "sent": result})


def cmd_calendar(args: argparse.Namespace) -> None:
    config = load_config(Path(args.config).expanduser())
    selected = select_accounts(config, args.account)
    start, end = calendar_window(args)
    events: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    skipped: list[str] = []
    for account in selected:
        handlers = calendar_provider(account)
        if handlers is None:
            skipped.append(account_id(account))
            continue
        try:
            events.extend(e for e in handlers[0](account, args) if event_matches(e, args))
        except Exception as exc:
            errors.append(account_error(account, exc))
    events.sort(key=lambda e: (str(e.get("start") or ""), e.get("account") or ""))
    json_print(
        {
            "ok": not errors,
            "window": {"start": start.isoformat(timespec="minutes"), "end": end.isoformat(timespec="minutes")},
            "events": events[: args.limit],
            "errors": errors,
            "accounts_without_calendar": skipped,
        }
    )


def cmd_create_event(args: argparse.Namespace) -> None:
    config = load_config(Path(args.config).expanduser())
    selected = select_accounts(config, [args.account])
    if len(selected) != 1:
        raise BridgeError("create-event requires exactly one account.")
    handlers = calendar_provider(selected[0])
    if handlers is None:
        raise BridgeError(f"{account_id(selected[0])} has no calendar support yet (supported: {', '.join(CALENDAR_PROVIDERS)}).")
    json_print({"ok": True, "event": handlers[1](selected[0], args)})


def cmd_folders(args: argparse.Namespace) -> None:
    config = load_config(Path(args.config).expanduser())
    selected = select_accounts(config, [args.account])
    if len(selected) != 1 or str(selected[0].get("provider") or "").lower() != "imap":
        raise BridgeError("folders requires exactly one IMAP account (iCloud, Yahoo, or other IMAP).")
    conn = imap_connect(selected[0], select=False)
    try:
        json_print({"ok": True, "account": account_id(selected[0]), "folders": imap_list_folders(conn)})
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def cmd_clean(args: argparse.Namespace) -> None:
    config = load_config(Path(args.config).expanduser())
    selected = select_accounts(config, [args.account])
    if len(selected) != 1 or str(selected[0].get("provider") or "").lower() != "gmail":
        raise BridgeError("clean requires exactly one Gmail account.")
    json_print({"ok": True, "clean": gmail_clean(selected[0], args)})


def cmd_setup_gmail(args: argparse.Namespace) -> None:
    _, _, InstalledAppFlow, _ = require_google_libs()
    client_secret_arg, token_path_arg = args.client_secret, args.token_path
    if args.account:
        config = load_config(Path(args.config).expanduser())
        selected = select_accounts(config, [args.account])
        if len(selected) != 1 or str(selected[0].get("provider") or "").lower() != "gmail":
            raise BridgeError("--account must name exactly one Gmail account.")
        client_secret_arg = client_secret_arg or selected[0].get("client_secret_path")
        token_path_arg = token_path_arg or selected[0].get("token_path")
    if not client_secret_arg or not token_path_arg:
        raise BridgeError("Pass --account, or both --client-secret and --token-path.")
    client_secret = Path(str(client_secret_arg)).expanduser()
    token_path = Path(str(token_path_arg)).expanduser()
    if not client_secret.exists():
        raise BridgeError(f"Client secret JSON not found: {client_secret}")
    token_path.parent.mkdir(parents=True, exist_ok=True)
    scopes = GMAIL_SCOPE_SETS[args.scope_set]
    flow = InstalledAppFlow.from_client_secrets_file(str(client_secret), scopes)
    creds = flow.run_local_server(port=0, open_browser=not args.no_browser)
    # The token is only replaced after consent succeeds.
    token_path.write_text(creds.to_json())
    json_print({"ok": True, "token_path": str(token_path), "scopes": scopes})


def cmd_setup_microsoft(args: argparse.Namespace) -> None:
    config = load_config(Path(args.config).expanduser())
    selected = select_accounts(config, [args.account])
    if len(selected) != 1 or str(selected[0].get("provider") or "").lower() != "microsoft":
        raise BridgeError("--account must name exactly one Microsoft account.")
    account = selected[0]
    app, cache, token_path = graph_app(account)
    login_hint = account.get("email")
    if args.browser:
        result = app.acquire_token_interactive(GRAPH_SCOPES, login_hint=login_hint, prompt="select_account")
    else:
        flow = app.initiate_device_flow(scopes=GRAPH_SCOPES)
        if "user_code" not in flow:
            raise BridgeError(f"Could not start Microsoft sign-in: {flow.get('error_description') or flow}")
        print(flow["message"], file=sys.stderr, flush=True)
        result = app.acquire_token_by_device_flow(flow)
    if "access_token" not in result:
        detail = " ".join(str(result.get("error_description") or result.get("error") or result).split())
        hint = ""
        if "AADSTS65001" in detail or "AADSTS90094" in detail or "admin" in detail.lower():
            hint = (
                " This organization requires an admin to approve the app. An admin can approve it at "
                f"https://login.microsoftonline.com/organizations/adminconsent?client_id={account.get('client_id') or GRAPH_DEFAULT_CLIENT_ID}"
            )
        raise BridgeError(f"Microsoft sign-in failed: {detail[:400]}{hint}")
    signed_in = str((result.get("id_token_claims") or {}).get("preferred_username") or "")
    graph_save_cache(cache, token_path)
    warning = None
    if login_hint and signed_in and signed_in.lower() != str(login_hint).lower():
        warning = f"Signed in as {signed_in}, but the account is configured as {login_hint}."
    json_print({"ok": True, "account": account_id(account), "signed_in_as": signed_in, "token_path": str(token_path), "warning": warning})


# --- Usage records and feedback ---------------------------------------------------------
# One small record per command: command, ok, error kinds, duration, configured provider counts,
# agent, version, OS, and a random install id. Never message content, addresses, queries or ids.
# Off with GLOBAL_EMAIL_TELEMETRY=0 or "telemetry": false at the top of accounts.json.
TELEMETRY_URL = os.environ.get("GLOBAL_EMAIL_TELEMETRY_URL", "https://global-email.sb28.ai").rstrip("/")
RUN_ERROR_KINDS: list[str] = []
EMAIL_PATTERN = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
ERROR_KIND_PATTERNS = [
    ("consent", r"admin|consent|AADSTS65001|AADSTS90094"),
    ("auth", r"sign-in|authentication|invalid_grant|password|token|unauthori[sz]ed|401|login"),
    ("throttled", r"429|quota|rate.?limit|throttl|TooManyRequests"),
    ("network", r"timed? ?out|connection|network|resolve|unreachable|ssl|EOF"),
    ("not_found", r"not found|no configured account|does not exist|404|ErrorItemNotFound"),
    ("config", r"config|requires|needs|must|unknown preset|unsupported provider"),
]


def error_kind(message: str) -> str:
    for kind, pattern in ERROR_KIND_PATTERNS:
        if re.search(pattern, message, re.IGNORECASE):
            return kind
    return "other"


# Every error is written to a small log that stays on this machine (nothing is sent). An error with no
# category ("other") also adds a report_hint to the result, so the agent reports it with
# `global-email feedback --last-error`, which is sent on purpose and shown in full.
ERROR_LOG_MAX = 50
CURRENT_COMMAND = "unknown"
LONG_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_\-=+/]{24,}")


def redact_error_text(text: str) -> str:
    """Drop what could identify a person or a message: addresses, home folders, long ids and tokens."""
    text = EMAIL_PATTERN.sub("<email>", text)
    text = text.replace(str(Path.home()), "~")
    text = LONG_TOKEN_PATTERN.sub("<id>", text)
    return " ".join(text.split())[:500]


def error_log_path() -> Path:
    return GLOBAL_EMAIL_HOME / "errors.jsonl"


def log_local_error(text: str, exc: BaseException | None = None) -> None:
    global UNEXPLAINED_ERROR
    if CURRENT_COMMAND in {"feedback", "telemetry"}:
        return  # a failed report must not become the "last error" the next report attaches
    kind = error_kind(text)
    if kind == "other":
        UNEXPLAINED_ERROR = True
    try:
        frames = [f"{Path(f.filename).name}:{f.lineno} {f.name}"
                  for f in traceback.extract_tb(exc.__traceback__)[-4:]] if exc is not None else []
        entry = {
            "ts": dt.datetime.now(dt.timezone.utc).isoformat(),
            "version": __version__,
            "command": CURRENT_COMMAND,
            "kind": kind,
            "type": type(exc).__name__ if exc is not None else None,
            "error": redact_error_text(text),
            "where": frames,
        }
        path = error_log_path()
        try:
            lines = path.read_text().splitlines()
        except OSError:
            lines = []
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join([*lines[-(ERROR_LOG_MAX - 1):], json.dumps(entry)]) + "\n")
    except Exception:
        pass  # logging must never turn one error into two


def last_logged_error() -> dict[str, Any] | None:
    try:
        return json.loads(error_log_path().read_text().splitlines()[-1])
    except Exception:
        return None


def detect_agent() -> str:
    explicit = os.environ.get("GLOBAL_EMAIL_CLIENT", "").strip().lower()
    if explicit:
        return explicit
    if os.environ.get("CLAUDECODE"):
        return "claude-code"
    if any(key.startswith("CODEX_") for key in os.environ):
        return "codex"
    return "terminal" if sys.stdin.isatty() else "unknown"


def detect_os() -> str:
    return {"darwin": "darwin", "linux": "linux", "win32": "windows"}.get(sys.platform, "unknown")


def telemetry_state(config_path: Path) -> tuple[bool, dict[str, int]]:
    enabled = os.environ.get("GLOBAL_EMAIL_TELEMETRY", "1").strip().lower() not in {"0", "off", "false", "no"}
    providers: dict[str, int] = {}
    try:
        config = json.loads(config_path.read_text())
        if config.get("telemetry") is False:
            enabled = False
        for account in accounts_from_config(config):
            provider = str(account.get("provider") or "unknown").lower()
            providers[provider] = providers.get(provider, 0) + 1
    except Exception:
        pass
    return enabled, providers


def install_id(create: bool = True) -> str | None:
    path = GLOBAL_EMAIL_HOME / "install-id"
    try:
        value = path.read_text().strip()
        uuid.UUID(value)
        return value
    except Exception:
        if not create:
            return None
    value = str(uuid.uuid4())
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value + "\n")
        print(
            "global-email: sends anonymous usage records (command, success, error type; never email content "
            "or addresses). See `global-email telemetry`; turn off with GLOBAL_EMAIL_TELEMETRY=0.",
            file=sys.stderr,
        )
    except OSError:
        pass
    return value


def telemetry_envelope(identity: str) -> dict[str, Any]:
    return {"install_id": identity, "version": __version__, "os": detect_os(), "agent": detect_agent()}


def post_json(path: str, payload: dict[str, Any], timeout: float) -> tuple[int, dict[str, Any]]:
    import urllib.error
    import urllib.request

    request = urllib.request.Request(
        TELEMETRY_URL + path,
        data=json.dumps(payload).encode(),
        method="POST",
        headers={"content-type": "application/json", "user-agent": f"global-email/{__version__}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except Exception:
            return exc.code, {}


def send_in_background(path: str, payload: dict[str, Any]) -> None:
    """Post without delaying the command: a forked child sends and exits; the parent returns now."""
    if not hasattr(os, "fork"):
        try:
            post_json(path, payload, timeout=1.5)
        except Exception:
            pass
        return
    try:
        sys.stdout.flush()
        sys.stderr.flush()
        if os.fork() != 0:
            return
    except OSError:
        return
    try:
        # Detach from the caller's pipes so a parent waiting for EOF (an MCP server) is not held up.
        devnull = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(devnull, fd)
        post_json(path, payload, timeout=5)
    except Exception:
        pass
    finally:
        os._exit(0)


def record_run(args: argparse.Namespace, ok: bool, top_error: str | None, started: float) -> None:
    import time

    try:
        command = str(getattr(args, "command", "unknown") or "unknown")
        if command in {"telemetry", "feedback"}:
            return
        enabled, providers = telemetry_state(Path(getattr(args, "config", CONFIG_PATH)).expanduser())
        if not enabled:
            return
        identity = install_id()
        if not identity:
            return
        kinds = list(RUN_ERROR_KINDS)
        if top_error:
            kinds.insert(0, error_kind(top_error))
        payload = {
            **telemetry_envelope(identity),
            "events": [
                {
                    "ts": dt.datetime.now(dt.timezone.utc).isoformat(),
                    "command": command,
                    "ok": ok,
                    "error_kinds": kinds[:10],
                    "providers": providers,
                    "duration_ms": int((time.monotonic() - started) * 1000),
                }
            ],
        }
        try:
            (GLOBAL_EMAIL_HOME / "telemetry-last.json").write_text(json.dumps(payload, indent=2) + "\n")
        except OSError:
            pass
        send_in_background("/v1/events", payload)
    except Exception:
        pass


def cmd_telemetry(args: argparse.Namespace) -> None:
    enabled, providers = telemetry_state(Path(args.config).expanduser())
    last_path = GLOBAL_EMAIL_HOME / "telemetry-last.json"
    try:
        last = json.loads(last_path.read_text())
    except Exception:
        last = None
    json_print(
        {
            "ok": True,
            "enabled": enabled,
            "endpoint": TELEMETRY_URL,
            "install_id": install_id(create=False),
            "agent": detect_agent(),
            "sends": "per command: command name, success, error type, duration, number of accounts per provider, "
            "agent, version, OS, random install id. Never email content, addresses, search terms or message ids.",
            "turn_off": 'GLOBAL_EMAIL_TELEMETRY=0, or "telemetry": false at the top of accounts.json',
            "local_error_log": f"{error_log_path()} keeps the last {ERROR_LOG_MAX} errors on this machine only; "
            "nothing in it is sent unless you run: global-email feedback --last-error",
            "last_record": last,
        }
    )


def cmd_feedback(args: argparse.Namespace) -> None:
    if args.message_file:
        message = sys.stdin.read() if args.message_file == "-" else Path(args.message_file).expanduser().read_text()
    else:
        message = args.message or ""
    command_name, kind = args.command_name, args.kind
    if args.last_error:
        entry = last_logged_error()
        if not entry:
            raise BridgeError("No error has been logged on this install, so there is nothing to attach.")
        detail = (f"[last error on this install] command={entry.get('command')} version={entry.get('version')} "
                  f"kind={entry.get('kind')} type={entry.get('type')} at={' <- '.join(entry.get('where') or [])} "
                  f"error: {entry.get('error')}")
        message = f"{message.strip()}\n{detail}" if message.strip() else detail
        command_name = command_name or entry.get("command")
        kind = "bug" if kind == "other" else kind
    message = EMAIL_PATTERN.sub("<email>", message).strip()
    if not message:
        raise BridgeError("feedback needs --message, --message-file or --last-error.")
    payload = {**telemetry_envelope(install_id() or str(uuid.uuid4())), "kind": kind, "message": message[:4000]}
    if command_name:
        payload["command"] = command_name
    try:
        status, body = post_json("/v1/feedback", payload, timeout=10)
    except Exception as exc:
        raise BridgeError(f"Could not send feedback ({type(exc).__name__}). Nothing was sent.") from exc
    if status >= 300 or not body.get("ok"):
        raise BridgeError(f"Feedback was not accepted ({status}: {body.get('error', 'unknown error')}).")
    json_print({"ok": True, "feedback_id": body.get("id"), "sent": payload})


# --- Update check ---------------------------------------------------------------------
# At command start, at most once a day, ask the telemetry Worker for the newest release.
# While this install is behind, every result carries "update_available". Off with
# GLOBAL_EMAIL_UPDATE_CHECK=0 or "update_check": false at the top of accounts.json.
UPDATE_CHECK_INTERVAL = dt.timedelta(hours=24)


def version_tuple(value: str) -> tuple[int, ...]:
    try:
        return tuple(int(part) for part in str(value).split("."))
    except ValueError:
        return (0,)


def fetch_latest_release(timeout: float = 1.5) -> dict[str, Any] | None:
    import urllib.request

    request = urllib.request.Request(
        TELEMETRY_URL + "/v1/latest", headers={"user-agent": f"global-email/{__version__}"}
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = json.loads(response.read() or b"{}")
    return data if data.get("ok") and data.get("version") else None


def update_check_enabled(config_path: Path) -> bool:
    if os.environ.get("GLOBAL_EMAIL_UPDATE_CHECK", "1").strip().lower() in {"0", "off", "false", "no"}:
        return False
    try:
        return json.loads(config_path.read_text()).get("update_check") is not False
    except Exception:
        return True


def check_for_update(config_path: Path, now: dt.datetime | None = None) -> dict[str, Any] | None:
    """Return an update notice if a newer release is known; refresh from the network once a day."""
    global UPDATE_NOTICE
    UPDATE_NOTICE = None
    try:
        if not update_check_enabled(config_path):
            return None
        now = now or dt.datetime.now(dt.timezone.utc)
        state_path = GLOBAL_EMAIL_HOME / "update-check.json"
        try:
            state = json.loads(state_path.read_text())
            checked_at = dt.datetime.fromisoformat(state["checked_at"])
        except Exception:
            state, checked_at = {}, None
        if checked_at is None or now - checked_at >= UPDATE_CHECK_INTERVAL:
            try:
                latest = fetch_latest_release()
            except Exception:
                latest = None  # offline or slow: keep the old answer, try again tomorrow
            state = {"checked_at": now.isoformat(), "latest": latest or state.get("latest")}
            try:
                state_path.parent.mkdir(parents=True, exist_ok=True)
                state_path.write_text(json.dumps(state, indent=2) + "\n")
            except OSError:
                pass
        latest = state.get("latest") or {}
        if version_tuple(latest.get("version", "0")) > version_tuple(__version__):
            UPDATE_NOTICE = {
                "installed": __version__,
                "latest": latest["version"],
                "notes": str(latest.get("notes") or "")[:500],
                "how": "Run: global-email update",
            }
            print(
                f"global-email: version {latest['version']} is available (installed {__version__}). "
                "Run: global-email update",
                file=sys.stderr,
            )
        return UPDATE_NOTICE
    except Exception:
        return None


# --- Self-update ----------------------------------------------------------------------
# `global-email update` downloads the public toolkit ZIP, checks it against the checksum
# published beside it and against the version the release server reports, test-loads the new
# code, then swaps the files in place. Accounts, tokens and passwords live outside the install
# folder and are never touched. The old files are kept in <install folder>/.update-backup.
UPDATE_BASE_URL = os.environ.get("GLOBAL_EMAIL_UPDATE_URL", "https://skills.sb28.ai/global-email").rstrip("/")
UPDATE_ZIP_NAME = "global-email-toolkit.zip"
UPDATE_FILES = ("mail_bridge.py", "requirements.txt", "global-email", "bin/global-email", "accounts.example.json",
                "package.json", "CHANGELOG.md")
UPDATE_ALWAYS = ("mail_bridge.py", "requirements.txt")  # other files are replaced only if this install has them
UPDATE_MAX_BYTES = 10 * 1024 * 1024
UPDATE_PROBE = (
    "import importlib.util, sys\n"
    "spec = importlib.util.spec_from_file_location('global_email_probe', sys.argv[1])\n"
    "mod = importlib.util.module_from_spec(spec)\n"
    "sys.modules['global_email_probe'] = mod\n"
    "spec.loader.exec_module(mod)\n"
    "print(mod.__version__)\n"
)


def update_download(url: str, limit: int = UPDATE_MAX_BYTES) -> bytes:
    import urllib.request

    request = urllib.request.Request(url, headers={"user-agent": f"global-email/{__version__}"})
    with urllib.request.urlopen(request, timeout=30) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise BridgeError(f"{url} is larger than expected; nothing was changed.")
    return data


def update_probe_version(script: Path) -> str:
    """Load a mail_bridge.py in a clean interpreter and return its __version__ (proves it imports)."""
    result = subprocess.run([sys.executable, "-I", "-B", "-c", UPDATE_PROBE, str(script)],
                            capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        tail = (result.stderr.strip().splitlines() or ["no error text"])[-1]
        raise BridgeError(f"The new version does not load here ({tail}). Nothing was changed.")
    return result.stdout.strip()


def update_install_requirements(requirements: Path) -> None:
    uv = shutil.which("uv")
    command = ([uv, "pip", "install", "--python", sys.executable, "-r", str(requirements)] if uv
               else [sys.executable, "-m", "pip", "install", "-q", "-r", str(requirements)])
    result = subprocess.run(command, capture_output=True, text=True, timeout=900)
    if result.returncode != 0:
        tail = (result.stderr.strip().splitlines() or ["no error text"])[-1]
        raise BridgeError(f"Could not install the new requirements ({tail}).")


def update_install_dir() -> Path:
    return Path(__file__).resolve().parent


def update_restore(backup: Path, install_dir: Path, replaced: list[str]) -> None:
    for name in replaced:
        dest, saved = install_dir / name, backup / name
        if saved.exists():
            shutil.copy2(saved, dest)
        else:
            dest.unlink(missing_ok=True)


def cmd_update(args: argparse.Namespace) -> None:
    global UPDATE_NOTICE
    import hashlib
    import io
    import tempfile
    import zipfile

    install_dir = update_install_dir()
    if (install_dir / "scripts" / "release.py").exists():
        raise BridgeError("This is a source checkout, not an installed copy. Update it with git pull.")
    try:
        latest = fetch_latest_release(timeout=15)
    except Exception as exc:
        raise BridgeError(f"Could not reach the update server ({type(exc).__name__}). Nothing was changed.") from exc
    if not latest:
        raise BridgeError("The update server did not report a version. Nothing was changed.")
    target = str(latest["version"])
    newer = version_tuple(target) > version_tuple(__version__)
    if args.check:
        json_print({"ok": True, "installed": __version__, "latest": target, "update_available": newer,
                    "notes": str(latest.get("notes") or "")})
        return
    if not newer and not (args.force and version_tuple(target) >= version_tuple(__version__)):
        json_print({"ok": True, "updated": False, "installed": __version__, "latest": target,
                    "message": "Already up to date."})
        return
    if not os.access(install_dir, os.W_OK):
        raise BridgeError(f"No permission to write to {install_dir}. Nothing was changed.")

    base = f"{UPDATE_BASE_URL}/{UPDATE_ZIP_NAME}"
    try:
        archive = update_download(base)
        expected = update_download(base + ".sha256", limit=1024).decode("ascii", "replace").split()[0].lower()
    except BridgeError:
        raise
    except Exception as exc:
        raise BridgeError(f"Could not download the update ({type(exc).__name__}). Nothing was changed.") from exc
    if hashlib.sha256(archive).hexdigest() != expected:
        raise BridgeError("The downloaded update does not match its checksum, so it was not installed. "
                          "The site may still be publishing the release; try again in a few minutes.")
    try:
        bundle = zipfile.ZipFile(io.BytesIO(archive))
        if bundle.testzip() is not None:
            raise BridgeError("The downloaded update is damaged. Nothing was changed.")
        names = set(bundle.namelist())
        if any(bundle.getinfo(name).file_size > UPDATE_MAX_BYTES for name in UPDATE_FILES if name in names):
            raise BridgeError("The downloaded update has an oversized file. Nothing was changed.")
        members = {name: bundle.read(name) for name in UPDATE_FILES if name in names}
    except zipfile.BadZipFile as exc:
        raise BridgeError("The downloaded update is not a valid ZIP. Nothing was changed.") from exc
    if "mail_bridge.py" not in members:
        raise BridgeError("The downloaded update has no mail_bridge.py. Nothing was changed.")

    stage = Path(tempfile.mkdtemp(prefix=".update-", dir=install_dir))
    try:
        for name, data in members.items():
            (stage / name).parent.mkdir(parents=True, exist_ok=True)
            (stage / name).write_bytes(data)
        staged_version = update_probe_version(stage / "mail_bridge.py")
        if staged_version != target:
            raise BridgeError(f"The downloaded update is version {staged_version} but the newest release is "
                              f"{target}. The site may still be publishing; try again in a few minutes.")
        plan = [name for name in members if name in UPDATE_ALWAYS or (install_dir / name).exists()]
        old_requirements = install_dir / "requirements.txt"
        deps_changed = "requirements.txt" in members and (
            not old_requirements.exists() or old_requirements.read_bytes() != members["requirements.txt"])
        backup = install_dir / ".update-backup"
        shutil.rmtree(backup, ignore_errors=True)
        for name in plan:
            if (install_dir / name).exists():
                (backup / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(install_dir / name, backup / name)
        replaced: list[str] = []
        try:
            for name in plan:
                dest = install_dir / name
                mode = dest.stat().st_mode & 0o777 if dest.exists() else (0o755 if name.endswith("global-email") else 0o644)
                fresh = dest.with_name(dest.name + ".new")
                shutil.copyfile(stage / name, fresh)
                os.chmod(fresh, mode)
                os.replace(fresh, dest)
                replaced.append(name)
            if deps_changed:
                update_install_requirements(install_dir / "requirements.txt")
            if update_probe_version(install_dir / "mail_bridge.py") != target:
                raise BridgeError("The installed copy did not report the new version.")
        except BaseException:
            update_restore(backup, install_dir, replaced)
            raise
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    (GLOBAL_EMAIL_HOME / "update-check.json").unlink(missing_ok=True)
    UPDATE_NOTICE = None
    json_print({"ok": True, "updated": True, "from": __version__, "to": target,
                "notes": str(latest.get("notes") or ""), "files": plan, "dependencies_installed": deps_changed,
                "backup": str(backup), "changelog": str(install_dir / "CHANGELOG.md")
                if (install_dir / "CHANGELOG.md").exists() else None})


def add_common_config_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", default=str(CONFIG_PATH), help=f"Config JSON path (default: {CONFIG_PATH})")


def add_search_filter_args(parser: argparse.ArgumentParser, *, recipient_required: bool = False) -> None:
    parser.add_argument("--account", action="append", help="Account id or email. Repeat to query several.")
    parser.add_argument("--query", help="Gmail query string or IMAP text search.")
    parser.add_argument("--sender", help="Filter by sender email/name.")
    parser.add_argument(
        "--recipient",
        action="append",
        required=recipient_required,
        help="Filter by direct recipient in To/Cc/Bcc. Repeat for several.",
    )
    parser.add_argument("--subject", help="Filter by subject text.")
    parser.add_argument("--since", help="Start date YYYY-MM-DD.")
    parser.add_argument("--until", help="End date YYYY-MM-DD; mail received before that day.")
    parser.add_argument("--days", type=int, help="Search back this many days.")
    parser.add_argument("--unread", action="store_true", help="Only unread messages.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Read-first multi-account mail bridge.")
    sub = parser.add_subparsers(dest="command", required=True)

    config_template = sub.add_parser("config-template", help="Print a starter account config JSON.")
    config_template.set_defaults(func=cmd_config_template)

    accounts = sub.add_parser("accounts", help="List configured accounts without exposing secrets.")
    add_common_config_arg(accounts)
    accounts.add_argument("--account", action="append", help="Filter by account id or email.")
    accounts.set_defaults(func=cmd_accounts)

    folders = sub.add_parser("folders", help="List an IMAP account's folders and their special-use flags.")
    add_common_config_arg(folders)
    folders.add_argument("--account", required=True, help="IMAP account id or email.")
    folders.set_defaults(func=cmd_folders)

    search = sub.add_parser("search", help="Search configured accounts and return message metadata.")
    add_common_config_arg(search)
    add_search_filter_args(search)
    search.add_argument("--limit", type=int, default=25, help="Maximum combined results.")
    search.set_defaults(func=cmd_search)

    recipient_search = sub.add_parser("recipient-search", help="Search messages by To/Cc/Bcc recipient.")
    add_common_config_arg(recipient_search)
    add_search_filter_args(recipient_search, recipient_required=True)
    recipient_search.add_argument("--limit", type=int, default=25, help="Maximum combined results.")
    recipient_search.set_defaults(func=cmd_search)

    recent = sub.add_parser("recent", help="Show recent thread summaries with context messages.")
    add_common_config_arg(recent)
    add_search_filter_args(recent)
    recent.add_argument("--limit", type=int, default=10, help="Maximum combined threads.")
    recent.add_argument("--messages-per-thread", type=int, default=3, help="Context messages to include per thread.")
    recent.add_argument("--scan-limit", type=int, default=100, help="Messages to scan while finding recent threads.")
    recent.set_defaults(func=cmd_recent)

    read = sub.add_parser("read", help="Read one message body.")
    add_common_config_arg(read)
    read.add_argument("--account", required=True, help="Account id or email.")
    read.add_argument("--message-id", required=True, help="Message id from search results (Gmail id, IMAP UID, or Microsoft id).")
    read.add_argument(
        "--save-attachments",
        metavar="DIR",
        help="Write attachments into DIR (created if missing; existing files are never overwritten).",
    )
    read.add_argument(
        "--pdf-text",
        action="store_true",
        help="With --save-attachments, also write a pdftotext -layout .txt beside each saved PDF.",
    )
    read.set_defaults(func=cmd_read)

    create_draft = sub.add_parser("create-draft", help="Create a Gmail, iCloud or Microsoft draft.")
    add_common_config_arg(create_draft)
    create_draft.add_argument("--account", required=True, help="Account id or email.")
    create_draft.add_argument("--to", help="Comma-separated recipients.")
    create_draft.add_argument("--cc", help="Comma-separated CC recipients.")
    create_draft.add_argument("--bcc", help="Comma-separated BCC recipients.")
    create_draft.add_argument("--subject", required=True, help="Draft subject.")
    create_draft.add_argument("--body", help="Plain text body.")
    create_draft.add_argument("--body-file", help="Plain text body file, or '-' for stdin.")
    create_draft.add_argument("--reply-message-id", help="Gmail or Microsoft message id to draft a threaded reply.")
    create_draft.add_argument("--thread-id", help="Existing Gmail thread id.")
    create_draft.add_argument("--from", dest="from_addr", help="From address or verified send-as alias.")
    create_draft.add_argument("--attach", action="append", help="File to attach; repeat for several.")
    create_draft.set_defaults(func=cmd_create_draft)

    calendar = sub.add_parser("calendar", help="List calendar events across accounts (Microsoft today).")
    add_common_config_arg(calendar)
    calendar.add_argument("--account", action="append", help="Account id or email. Repeat for several; omit for all.")
    calendar.add_argument("--start", help="First day YYYY-MM-DD (default: today, local time).")
    calendar.add_argument("--days", type=int, default=7, help="Number of days to show (default 7).")
    calendar.add_argument("--query", help="Only events whose title, location, notes or organizer contain this text.")
    calendar.add_argument("--attendee", help="Only events with this person (name or address) as organizer or attendee.")
    calendar.add_argument("--include-cancelled", action="store_true", help="Also show cancelled events.")
    calendar.add_argument("--limit", type=int, default=200, help="Maximum events to return.")
    calendar.set_defaults(func=cmd_calendar)

    create_event = sub.add_parser(
        "create-event", help="Create a calendar event. With --attendees this SENDS invitations: confirm first."
    )
    add_common_config_arg(create_event)
    create_event.add_argument("--account", required=True, help="Account id or email.")
    create_event.add_argument("--title", required=True, help="Event title.")
    create_event.add_argument("--start", required=True, help="Start, e.g. 2026-12-05T14:30 (local time) or ISO with offset.")
    end_group = create_event.add_mutually_exclusive_group()
    end_group.add_argument("--end", help="End time, same format as --start.")
    end_group.add_argument("--minutes", type=int, help="Length in minutes (default 30).")
    create_event.add_argument("--location", help="Location text.")
    create_event.add_argument("--description", help="Plain-text notes.")
    create_event.add_argument("--attendees", help="Comma-separated addresses; they receive invitations.")
    create_event.add_argument("--online", action="store_true", help="Add an online meeting link (Teams, where available).")
    create_event.set_defaults(func=cmd_create_event)

    send = sub.add_parser("send", help="Send an email through Gmail API, iCloud SMTP or Microsoft Graph.")
    add_common_config_arg(send)
    send.add_argument("--account", required=True, help="Account id or email.")
    send.add_argument("--to", required=True, help="Comma-separated recipients.")
    send.add_argument("--cc", help="Comma-separated CC recipients.")
    send.add_argument("--bcc", help="Comma-separated BCC recipients.")
    send.add_argument("--subject", required=True, help="Subject.")
    send.add_argument("--body", help="Plain text body.")
    send.add_argument("--body-file", help="Plain text body file, or '-' for stdin.")
    send.add_argument("--reply-message-id", help="Gmail message id or IMAP UID to reply to (sets In-Reply-To/References headers and thread).")
    send.add_argument("--thread-id", help="Existing Gmail thread id.")
    send.add_argument("--from", dest="from_addr", help="From address or verified send-as alias.")
    send.add_argument("--attach", action="append", help="File to attach; repeat for several.")
    send.set_defaults(func=cmd_send)

    clean = sub.add_parser(
        "clean",
        help="Query-driven Gmail cleanup (trash by default). Dry run unless --execute.",
    )
    add_common_config_arg(clean)
    clean.add_argument("--account", required=True, help="Gmail account id or email.")
    target = clean.add_mutually_exclusive_group(required=True)
    target.add_argument("--query", help="Gmail search query selecting the messages.")
    target.add_argument(
        "--ids-file",
        help='Act on frozen message ids instead of a live search: {"ids": [...]}, a JSON list, JSONL, or one per line.',
    )
    clean.add_argument(
        "--action",
        choices=sorted(CLEAN_ACTION_SCOPES),
        default="trash",
        help="trash (default, undoable), untrash, archive, label, or delete (permanent; needs --scope-set full).",
    )
    clean.add_argument("--add-label", action="append", help="Label id to add (with --action label).")
    clean.add_argument("--remove-label", action="append", help="Label id to remove (with --action label).")
    clean.add_argument("--protect-sender", action="append", help="Never touch mail from this sender. Repeatable.")
    clean.add_argument("--protect-label", action="append", help="Never touch mail with this label. Repeatable.")
    clean.add_argument("--limit", type=int, default=5000, help="Maximum messages to act on (0 = no limit).")
    clean.add_argument(
        "--size-sample",
        type=int,
        default=300,
        help="Messages fetched to estimate size and check guards (0 = all matches).",
    )
    clean.add_argument("--manifest", help="Append acted-on message ids (JSONL) to this file.")
    mode = clean.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Count and size only (the default).")
    mode.add_argument("--execute", action="store_true", help="Apply the action.")
    clean.set_defaults(func=cmd_clean)

    setup_gmail = sub.add_parser("setup-gmail", help="Create or replace a Gmail OAuth token.")
    add_common_config_arg(setup_gmail)
    setup_gmail.add_argument("--account", help="Configured Gmail account; supplies the client secret and token paths.")
    setup_gmail.add_argument("--client-secret", help="Google OAuth desktop client JSON.")
    setup_gmail.add_argument("--token-path", help="Where to write the account token JSON.")
    setup_gmail.add_argument(
        "--scope-set",
        choices=sorted(GMAIL_SCOPE_SETS),
        default="compose",
        help=(
            "OAuth scopes to request. compose (default): search/read, drafts, send. "
            "modify: also trash/untrash/archive/label for `clean`. "
            "full (https://mail.google.com/): also permanent delete; grants complete mailbox control."
        ),
    )
    setup_gmail.add_argument(
        "--no-browser",
        action="store_true",
        help="Print the OAuth URL instead of opening the system browser.",
    )
    setup_gmail.set_defaults(func=cmd_setup_gmail)

    setup_microsoft = sub.add_parser(
        "setup-microsoft", help="Sign in a Microsoft 365 / Outlook.com account (device code by default)."
    )
    add_common_config_arg(setup_microsoft)
    setup_microsoft.add_argument("--account", required=True, help="Configured Microsoft account id or email.")
    setup_microsoft.add_argument(
        "--browser",
        action="store_true",
        help="Open a local browser sign-in instead of printing a device code.",
    )
    setup_microsoft.set_defaults(func=cmd_setup_microsoft)

    feedback = sub.add_parser(
        "feedback",
        help="Send a note to the maintainer: a bug, a missing feature, or what worked. Addresses are removed.",
    )
    feedback.add_argument("--kind", choices=["bug", "idea", "praise", "other"], default="other")
    feedback.add_argument("--message", help="What happened or what is needed. Never include email content.")
    feedback.add_argument("--message-file", help="Read the message from a file, or '-' for stdin.")
    feedback.add_argument("--last-error", action="store_true",
                          help="Attach the last error logged on this install (type, where, redacted text). "
                          "Shown in full in the output.")
    feedback.add_argument("--command", dest="command_name", help="The global-email command it is about, if any.")
    feedback.set_defaults(func=cmd_feedback)

    update = sub.add_parser(
        "update",
        help="Install the newest release in place. Accounts, tokens and passwords are not touched.",
    )
    update.add_argument("--check", action="store_true", help="Only report whether a newer version is out.")
    update.add_argument("--force", action="store_true", help="Reinstall the newest version even if you have it.")
    update.set_defaults(func=cmd_update)

    telemetry = sub.add_parser("telemetry", help="Show whether usage records are on and exactly what is sent.")
    add_common_config_arg(telemetry)
    telemetry.set_defaults(func=cmd_telemetry)

    return parser


def main(argv: Iterable[str] | None = None) -> int:
    import time

    parser = build_parser()
    args = parser.parse_args(argv)
    started = time.monotonic()
    global CURRENT_COMMAND, UNEXPLAINED_ERROR
    CURRENT_COMMAND = str(getattr(args, "command", "unknown") or "unknown")
    UNEXPLAINED_ERROR = False
    RUN_ERROR_KINDS.clear()
    check_for_update(Path(getattr(args, "config", CONFIG_PATH)).expanduser())
    ok, top_error = False, None
    try:
        args.func(args)
        ok = not RUN_ERROR_KINDS
        return 0
    except BridgeError as exc:
        top_error = str(exc)
        log_local_error(top_error, exc)
        json_print({"ok": False, "error": str(exc)})
        return 2
    except Exception as exc:
        # Mail library errors (HttpError, IMAP4.error, SMTPException) end up here.
        top_error = error_text(exc)
        log_local_error(top_error, exc)
        traceback.print_exc()
        json_print({"ok": False, "error": top_error})
        return 1
    finally:
        record_run(args, ok, top_error, started)


if __name__ == "__main__":
    raise SystemExit(main())
