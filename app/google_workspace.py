from __future__ import annotations

import asyncio
import base64
import html
import logging
import os
import re
import time
from datetime import date, datetime, time as dt_time, timedelta, tzinfo
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx

logger = logging.getLogger(__name__)

GOOGLE_SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/calendar.readonly",
    "https://www.googleapis.com/auth/calendar.events",
]

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GMAIL_API_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"
CALENDAR_API_BASE = "https://www.googleapis.com/calendar/v3"

_SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_BLOCK_BREAK_RE = re.compile(r"<(?:br|/p|/div|/li|/tr|/h[1-6])\b[^>]*>", re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")


class GoogleAuthError(RuntimeError):
    """Raised when Google OAuth credentials or tokens are missing, expired, or revoked."""


def _decode_b64url(data: str) -> bytes:
    if not data:
        return b""
    padded = data + "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def _strip_html(raw_html: str) -> str:
    if not raw_html:
        return ""
    cleaned = _SCRIPT_STYLE_RE.sub(" ", raw_html)
    cleaned = _BLOCK_BREAK_RE.sub("\n", cleaned)
    cleaned = _TAG_RE.sub("", cleaned)
    cleaned = html.unescape(cleaned)
    lines = [re.sub(r"[ \t\r]+", " ", line).strip() for line in cleaned.splitlines()]
    non_empty: list[str] = []
    prev_blank = False
    for line in lines:
        if not line:
            if not prev_blank and non_empty:
                non_empty.append("")
            prev_blank = True
        else:
            non_empty.append(line)
            prev_blank = False
    return "\n".join(non_empty).strip()


def _extract_body_and_attachments(payload: dict[str, Any]) -> tuple[str, list[str]]:
    plain_parts: list[str] = []
    html_parts: list[str] = []
    attachments: list[str] = []

    def walk(node: dict[str, Any]) -> None:
        filename = (node.get("filename") or "").strip()
        mime = (node.get("mimeType") or "").lower()
        body = node.get("body") or {}
        data = body.get("data")

        if filename:
            attachments.append(filename)
        elif data:
            try:
                decoded = _decode_b64url(data).decode("utf-8", errors="replace")
            except Exception:
                decoded = ""
            if mime == "text/plain":
                plain_parts.append(decoded)
            elif mime == "text/html":
                html_parts.append(decoded)
            elif not node.get("parts") and not plain_parts and not html_parts:
                plain_parts.append(decoded)

        for sub in node.get("parts") or []:
            walk(sub)

    walk(payload)

    if plain_parts:
        text = "\n\n".join(p.strip() for p in plain_parts if p.strip())
    elif html_parts:
        text = "\n\n".join(_strip_html(h) for h in html_parts if h.strip())
    else:
        text = ""

    # Preserve order while deduplicating attachment names
    seen: set[str] = set()
    unique_attachments: list[str] = []
    for name in attachments:
        if name not in seen:
            seen.add(name)
            unique_attachments.append(name)

    return text.strip(), unique_attachments


def _headers_map(headers: list[dict[str, Any]] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in headers or []:
        name = (item.get("name") or "").strip().lower()
        if name and name not in out:
            out[name] = (item.get("value") or "").strip()
    return out


class GoogleWorkspaceService:
    """Async Gmail and Google Calendar client using OAuth 2.0 refresh tokens."""

    def __init__(
        self,
        token_file: Path,
        credentials_file: Path | None = None,
        calendar_id: str = "primary",
        default_timezone: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.token_file = Path(token_file)
        self.credentials_file = Path(credentials_file) if credentials_file else None
        self.calendar_id = (calendar_id or "primary").strip() or "primary"
        self._default_timezone = (default_timezone or "").strip() or None

        client_kwargs: dict[str, Any] = {"timeout": 12.0}
        if transport is not None:
            client_kwargs["transport"] = transport
        self._client = httpx.AsyncClient(**client_kwargs)

        self._token_lock = asyncio.Lock()
        self._token_data: dict[str, Any] | None = None
        self._token_mtime: float | None = None

        self._tz_cache: tuple[str, float] | None = None
        self._cal_list_cache: tuple[list[dict[str, str]], float] | None = None

    async def aclose(self) -> None:
        await self._client.aclose()

    def _load_client_credentials(self) -> tuple[str, str, str] | None:
        if not self.credentials_file or not self.credentials_file.exists():
            return None
        try:
            raw = json_loads_file(self.credentials_file)
        except Exception as exc:
            logger.warning("Failed reading Google credentials file %s: %s", self.credentials_file, exc)
            return None
        section = raw.get("installed") or raw.get("web") or raw
        cid = (section.get("client_id") or "").strip()
        csec = (section.get("client_secret") or "").strip()
        token_uri = (section.get("token_uri") or GOOGLE_TOKEN_URL).strip() or GOOGLE_TOKEN_URL
        if cid and csec:
            return cid, csec, token_uri
        return None

    def _load_token_data(self) -> dict[str, Any] | None:
        if not self.token_file.exists():
            self._token_data = None
            self._token_mtime = None
            return None
        try:
            stat = self.token_file.stat()
            if self._token_data is not None and self._token_mtime == stat.st_mtime:
                return self._token_data
            data = json_loads_file(self.token_file)
            if not isinstance(data, dict):
                return None
            self._token_data = data
            self._token_mtime = stat.st_mtime
            return data
        except Exception as exc:
            logger.warning("Failed reading Google token file %s: %s", self.token_file, exc)
            return None

    def _resolve_oauth_params(self, token_data: dict[str, Any]) -> tuple[str, str, str, str]:
        refresh_token = (token_data.get("refresh_token") or "").strip()
        client_id = (token_data.get("client_id") or "").strip()
        client_secret = (token_data.get("client_secret") or "").strip()
        token_uri = (token_data.get("token_uri") or "").strip()

        if not (client_id and client_secret):
            creds = self._load_client_credentials()
            if creds:
                client_id = client_id or creds[0]
                client_secret = client_secret or creds[1]
                token_uri = token_uri or creds[2]

        return refresh_token, client_id, client_secret, token_uri or GOOGLE_TOKEN_URL

    @property
    def configured(self) -> bool:
        data = self._load_token_data()
        if not data:
            return False
        refresh_token, client_id, client_secret, _ = self._resolve_oauth_params(data)
        return bool(refresh_token and client_id and client_secret)

    def _save_token_atomic(self, data: dict[str, Any]) -> None:
        self.token_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.token_file.with_name(f".{self.token_file.name}.{os.getpid()}.tmp")
        import json

        tmp_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, self.token_file)
        try:
            self._token_mtime = self.token_file.stat().st_mtime
        except OSError:
            self._token_mtime = None
        self._token_data = dict(data)

    async def _get_access_token(self, force_refresh: bool = False) -> str:
        async with self._token_lock:
            data = self._load_token_data()
            if not data:
                raise GoogleAuthError(
                    "Google OAuth token not configured. Run scripts/google_auth.py to connect Gmail and Calendar."
                )

            access_token = (data.get("access_token") or "").strip()
            expires_at = float(data.get("expires_at") or 0.0)
            if not force_refresh and access_token and time.time() < expires_at - 90:
                return access_token

            refresh_token, client_id, client_secret, token_uri = self._resolve_oauth_params(data)
            if not (refresh_token and client_id and client_secret):
                raise GoogleAuthError(
                    "Google OAuth credentials or refresh token missing. Re-run scripts/google_auth.py."
                )

            resp = await self._client.post(
                token_uri,
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "refresh_token": refresh_token,
                    "grant_type": "refresh_token",
                },
            )
            payload: dict[str, Any] = {}
            try:
                payload = resp.json()
            except Exception:
                pass

            if resp.status_code != 200 or "access_token" not in payload:
                err_code = str(payload.get("error") or "")
                err_desc = str(payload.get("error_description") or resp.text or f"HTTP {resp.status_code}")
                if err_code == "invalid_grant":
                    raise GoogleAuthError(
                        "Google OAuth refresh token was revoked or expired (if your Google Cloud OAuth app is in "
                        "Testing mode, tokens expire every 7 days — switch it to Production and re-run "
                        "scripts/google_auth.py)."
                    )
                raise GoogleAuthError(f"Google token refresh failed ({err_code or resp.status_code}): {err_desc}")

            new_token = str(payload["access_token"])
            expires_in = int(payload.get("expires_in") or 3600)
            updated = dict(data)
            updated["access_token"] = new_token
            updated["expires_at"] = time.time() + expires_in
            updated.setdefault("client_id", client_id)
            updated.setdefault("client_secret", client_secret)
            updated.setdefault("token_uri", token_uri)
            if payload.get("refresh_token"):
                updated["refresh_token"] = payload["refresh_token"]
            self._save_token_atomic(updated)
            return new_token

    async def _api_request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | list[tuple[str, Any]] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        token = await self._get_access_token(force_refresh=False)
        headers = {"Authorization": f"Bearer {token}"}
        resp = await self._client.request(method, url, params=params, json=json_body, headers=headers)

        if resp.status_code == 401:
            token = await self._get_access_token(force_refresh=True)
            headers = {"Authorization": f"Bearer {token}"}
            resp = await self._client.request(method, url, params=params, json=json_body, headers=headers)

        if resp.status_code == 204 or not resp.content:
            if 200 <= resp.status_code < 300:
                return {}
            raise RuntimeError(f"Google API returned HTTP {resp.status_code}")

        try:
            data = resp.json()
        except Exception:
            data = None

        if resp.status_code >= 400:
            msg = resp.text
            if isinstance(data, dict):
                err = data.get("error")
                if isinstance(err, dict):
                    msg = err.get("message") or str(err)
                elif isinstance(err, str):
                    msg = data.get("error_description") or err
            if resp.status_code == 401:
                raise GoogleAuthError(f"Google API unauthorized: {msg}")
            raise RuntimeError(f"Google API error ({resp.status_code}): {msg}")

        return data if isinstance(data, dict) else {}

    async def _get_timezone(self) -> tuple[str, tzinfo]:
        if self._default_timezone:
            try:
                return self._default_timezone, ZoneInfo(self._default_timezone)
            except Exception:
                logger.warning("Invalid GOOGLE_TIMEZONE %r; falling back to calendar timezone", self._default_timezone)

        now_ts = time.time()
        if self._tz_cache and now_ts - self._tz_cache[1] < 3600:
            tz_name = self._tz_cache[0]
            try:
                return tz_name, ZoneInfo(tz_name)
            except Exception:
                pass

        try:
            cal = await self._api_request("GET", f"{CALENDAR_API_BASE}/calendars/{quote(self.calendar_id, safe='')}")
            tz_name = (cal.get("timeZone") or "").strip()
            if tz_name:
                self._tz_cache = (tz_name, now_ts)
                return tz_name, ZoneInfo(tz_name)
        except Exception as exc:
            logger.debug("Could not fetch calendar timezone: %s", exc)

        local_tz = datetime.now().astimezone().tzinfo
        assert local_tz is not None
        return str(local_tz), local_tz

    async def _list_selected_calendars(self) -> list[dict[str, str]]:
        now_ts = time.time()
        if self._cal_list_cache and now_ts - self._cal_list_cache[1] < 600:
            return self._cal_list_cache[0]

        calendars: list[dict[str, str]] = []
        seen_ids: set[str] = set()
        try:
            data = await self._api_request("GET", f"{CALENDAR_API_BASE}/users/me/calendarList")
            for item in data.get("items") or []:
                cid = (item.get("id") or "").strip()
                if not cid or item.get("selected") is False:
                    continue
                if cid in seen_ids:
                    continue
                seen_ids.add(cid)
                calendars.append({
                    "id": cid,
                    "name": (item.get("summaryOverride") or item.get("summary") or cid).strip(),
                    "primary": "1" if item.get("primary") or cid == self.calendar_id else "",
                })
                if len(calendars) >= 6:
                    break
        except Exception as exc:
            logger.debug("calendarList fetch failed, using primary only: %s", exc)

        if self.calendar_id not in seen_ids:
            calendars.insert(0, {"id": self.calendar_id, "name": "Primary", "primary": "1"})

        self._cal_list_cache = (calendars, now_ts)
        return calendars

    @staticmethod
    def _normalize_event(raw: dict[str, Any], cal_id: str, cal_name: str, is_primary: bool) -> dict[str, Any]:
        start_obj = raw.get("start") or {}
        end_obj = raw.get("end") or {}
        all_day = "date" in start_obj and "dateTime" not in start_obj

        if all_day:
            start_str = str(start_obj.get("date") or "")
            end_raw = str(end_obj.get("date") or "")
            end_str = end_raw
            # Google Calendar all-day end.date is exclusive; convert to inclusive for spoken clarity
            if start_str and end_raw:
                try:
                    s_d = date.fromisoformat(start_str)
                    e_d = date.fromisoformat(end_raw)
                    end_incl = e_d - timedelta(days=1) if e_d > s_d else s_d
                    end_str = end_incl.isoformat()
                except ValueError:
                    pass
            sort_key = f"{start_str}T00:00:00"
        else:
            start_str = str(start_obj.get("dateTime") or "")
            end_str = str(end_obj.get("dateTime") or "")
            try:
                sort_key = datetime.fromisoformat(start_str.replace("Z", "+00:00")).astimezone().isoformat()
            except ValueError:
                sort_key = start_str

        attendees: list[str] = []
        for att in (raw.get("attendees") or [])[:6]:
            label = (att.get("displayName") or att.get("email") or "").strip()
            if label:
                attendees.append(label)

        desc = (raw.get("description") or "").strip()
        if len(desc) > 300:
            desc = desc[:297].rstrip() + "..."

        item: dict[str, Any] = {
            "event_id": raw.get("id") or "",
            "calendar_id": cal_id,
            "title": (raw.get("summary") or "(No title)").strip(),
            "start": start_str,
            "end": end_str,
            "all_day": all_day,
            "location": (raw.get("location") or "").strip(),
            "description": desc,
            "attendees": attendees,
            "status": raw.get("status") or "confirmed",
            "_sort_key": sort_key,
        }
        if not is_primary and cal_name:
            item["calendar_name"] = cal_name
        return item

    async def list_events(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        days: int | None = None,
        query: str | None = None,
        limit: int = 15,
        include_secondary: bool = True,
    ) -> dict[str, Any]:
        try:
            tz_name, tz = await self._get_timezone()
            today_d = datetime.now(tz).date()

            if start_date:
                start_d = date.fromisoformat(start_date.strip()[:10])
            else:
                start_d = today_d

            if end_date:
                end_d = date.fromisoformat(end_date.strip()[:10])
                if end_d < start_d:
                    end_d = start_d
            else:
                span = max(1, min(30, int(days or 1)))
                end_d = start_d + timedelta(days=span - 1)

            limit = max(1, min(25, int(limit or 15)))
            time_min = datetime.combine(start_d, dt_time(0, 0, 0), tzinfo=tz).isoformat()
            time_max = datetime.combine(end_d, dt_time(23, 59, 59), tzinfo=tz).isoformat()

            if include_secondary:
                calendars = await self._list_selected_calendars()
            else:
                calendars = [{"id": self.calendar_id, "name": "Primary", "primary": "1"}]

            q_clean = (query or "").strip()

            async def fetch_cal(cal: dict[str, str]) -> list[dict[str, Any]]:
                params: dict[str, Any] = {
                    "singleEvents": "true",
                    "orderBy": "startTime",
                    "timeMin": time_min,
                    "timeMax": time_max,
                    "maxResults": limit,
                }
                if q_clean:
                    params["q"] = q_clean
                resp = await self._api_request(
                    "GET",
                    f"{CALENDAR_API_BASE}/calendars/{quote(cal['id'], safe='')}/events",
                    params=params,
                )
                is_primary = bool(cal.get("primary"))
                return [
                    self._normalize_event(ev, cal["id"], cal["name"], is_primary)
                    for ev in (resp.get("items") or [])
                    if ev.get("status") != "cancelled"
                ]

            results = await asyncio.gather(*(fetch_cal(c) for c in calendars), return_exceptions=True)
            merged: list[dict[str, Any]] = []
            errors: list[str] = []
            for cal, res in zip(calendars, results):
                if isinstance(res, GoogleAuthError):
                    raise res
                if isinstance(res, Exception):
                    errors.append(f"{cal['name']}: {res}")
                else:
                    merged.extend(res)

            if not merged and errors and len(errors) == len(calendars):
                return {"ok": False, "error": errors[0]}

            merged.sort(key=lambda e: (e.get("_sort_key", ""), e.get("title", "")))
            trimmed = merged[:limit]
            for ev in trimmed:
                ev.pop("_sort_key", None)

            return {
                "ok": True,
                "timezone": tz_name,
                "start_date": start_d.isoformat(),
                "end_date": end_d.isoformat(),
                "count": len(trimmed),
                "events": trimmed,
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    @staticmethod
    def _is_date_only(value: str) -> bool:
        s = value.strip()
        return len(s) == 10 and "T" not in s and " " not in s

    @staticmethod
    def _parse_dt(value: str, tz: tzinfo) -> datetime:
        s = value.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz)
        return dt

    async def create_event(
        self,
        title: str,
        start: str,
        end: str | None = None,
        all_day: bool | None = None,
        location: str | None = None,
        description: str | None = None,
        attendees: list[str] | None = None,
    ) -> dict[str, Any]:
        try:
            clean_title = (title or "").strip()
            clean_start = (start or "").strip()
            if not clean_title:
                return {"ok": False, "error": "Event title is required."}
            if not clean_start:
                return {"ok": False, "error": "Event start date/time is required."}

            tz_name, tz = await self._get_timezone()
            is_all_day = bool(all_day) if all_day is not None else self._is_date_only(clean_start)

            body: dict[str, Any] = {"summary": clean_title}

            if is_all_day:
                start_d = date.fromisoformat(clean_start[:10])
                if end and end.strip():
                    end_incl = date.fromisoformat(end.strip()[:10])
                    if end_incl < start_d:
                        end_incl = start_d
                else:
                    end_incl = start_d
                end_excl = end_incl + timedelta(days=1)
                body["start"] = {"date": start_d.isoformat()}
                body["end"] = {"date": end_excl.isoformat()}
            else:
                start_dt = self._parse_dt(clean_start, tz)
                if end and end.strip():
                    end_dt = self._parse_dt(end, tz)
                    if end_dt <= start_dt:
                        end_dt = start_dt + timedelta(minutes=60)
                else:
                    end_dt = start_dt + timedelta(minutes=60)
                body["start"] = {"dateTime": start_dt.isoformat(), "timeZone": tz_name}
                body["end"] = {"dateTime": end_dt.isoformat(), "timeZone": tz_name}

            if location and location.strip():
                body["location"] = location.strip()
            if description and description.strip():
                body["description"] = description.strip()
            if attendees:
                valid = [{"email": a.strip()} for a in attendees if isinstance(a, str) and "@" in a]
                if valid:
                    body["attendees"] = valid

            created = await self._api_request(
                "POST",
                f"{CALENDAR_API_BASE}/calendars/{quote(self.calendar_id, safe='')}/events",
                json_body=body,
            )
            norm = self._normalize_event(created, self.calendar_id, "Primary", True)
            norm.pop("_sort_key", None)
            return {
                "ok": True,
                "event_id": norm["event_id"],
                "title": norm["title"],
                "start": norm["start"],
                "end": norm["end"],
                "all_day": norm["all_day"],
                "location": norm["location"],
                "html_link": created.get("htmlLink") or "",
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    async def update_event(
        self,
        event_id: str,
        calendar_id: str | None = None,
        title: str | None = None,
        start: str | None = None,
        end: str | None = None,
        all_day: bool | None = None,
        location: str | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        try:
            eid = (event_id or "").strip()
            if not eid:
                return {"ok": False, "error": "event_id is required."}
            cal_id = (calendar_id or self.calendar_id).strip() or self.calendar_id
            tz_name, tz = await self._get_timezone()

            existing = await self._api_request(
                "GET",
                f"{CALENDAR_API_BASE}/calendars/{quote(cal_id, safe='')}/events/{quote(eid, safe='')}",
            )
            ex_start = existing.get("start") or {}
            ex_end = existing.get("end") or {}
            ex_all_day = "date" in ex_start and "dateTime" not in ex_start

            patch: dict[str, Any] = {}
            if title is not None and title.strip():
                patch["summary"] = title.strip()
            if location is not None:
                patch["location"] = location.strip()
            if description is not None:
                patch["description"] = description.strip()

            if start is not None and start.strip():
                clean_start = start.strip()
                target_all_day = (
                    bool(all_day)
                    if all_day is not None
                    else (self._is_date_only(clean_start) or (ex_all_day and not end and len(clean_start) == 10))
                )
                if target_all_day:
                    start_d = date.fromisoformat(clean_start[:10])
                    if end and end.strip():
                        end_incl = date.fromisoformat(end.strip()[:10])
                        if end_incl < start_d:
                            end_incl = start_d
                        end_excl = end_incl + timedelta(days=1)
                    elif ex_all_day and ex_start.get("date") and ex_end.get("date"):
                        span_days = max(
                            1,
                            (date.fromisoformat(ex_end["date"]) - date.fromisoformat(ex_start["date"])).days,
                        )
                        end_excl = start_d + timedelta(days=span_days)
                    else:
                        end_excl = start_d + timedelta(days=1)
                    patch["start"] = {"date": start_d.isoformat(), "dateTime": None}
                    patch["end"] = {"date": end_excl.isoformat(), "dateTime": None}
                else:
                    start_dt = self._parse_dt(clean_start, tz)
                    if end and end.strip():
                        end_dt = self._parse_dt(end, tz)
                        if end_dt <= start_dt:
                            end_dt = start_dt + timedelta(minutes=60)
                    elif not ex_all_day and ex_start.get("dateTime") and ex_end.get("dateTime"):
                        try:
                            orig_s = self._parse_dt(ex_start["dateTime"], tz)
                            orig_e = self._parse_dt(ex_end["dateTime"], tz)
                            dur = orig_e - orig_s
                            if dur <= timedelta(0):
                                dur = timedelta(minutes=60)
                        except ValueError:
                            dur = timedelta(minutes=60)
                        end_dt = start_dt + dur
                    else:
                        end_dt = start_dt + timedelta(minutes=60)
                    patch["start"] = {"dateTime": start_dt.isoformat(), "timeZone": tz_name, "date": None}
                    patch["end"] = {"dateTime": end_dt.isoformat(), "timeZone": tz_name, "date": None}
            elif end is not None and end.strip():
                if ex_all_day:
                    start_d = date.fromisoformat(ex_start["date"])
                    end_incl = date.fromisoformat(end.strip()[:10])
                    if end_incl < start_d:
                        end_incl = start_d
                    patch["end"] = {"date": (end_incl + timedelta(days=1)).isoformat()}
                else:
                    end_dt = self._parse_dt(end, tz)
                    patch["end"] = {"dateTime": end_dt.isoformat(), "timeZone": tz_name}

            if not patch:
                return {"ok": False, "error": "No fields to update were provided."}

            updated = await self._api_request(
                "PATCH",
                f"{CALENDAR_API_BASE}/calendars/{quote(cal_id, safe='')}/events/{quote(eid, safe='')}",
                json_body=patch,
            )
            norm = self._normalize_event(updated, cal_id, "", cal_id == self.calendar_id)
            norm.pop("_sort_key", None)
            return {
                "ok": True,
                "event_id": norm["event_id"],
                "title": norm["title"],
                "start": norm["start"],
                "end": norm["end"],
                "all_day": norm["all_day"],
                "location": norm["location"],
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    async def list_messages(
        self,
        query: str = "",
        unread_only: bool = False,
        limit: int = 6,
    ) -> dict[str, Any]:
        try:
            limit = max(1, min(15, int(limit or 6)))
            q = (query or "").strip() or "in:inbox"
            if unread_only and "is:unread" not in q.lower():
                q = f"is:unread {q}"

            list_coro = self._api_request(
                "GET",
                f"{GMAIL_API_BASE}/messages",
                params={"q": q, "maxResults": limit},
            )
            inbox_coro = self._api_request("GET", f"{GMAIL_API_BASE}/labels/INBOX")
            list_res, inbox_res = await asyncio.gather(list_coro, inbox_coro, return_exceptions=True)

            if isinstance(list_res, Exception):
                raise list_res

            unread_inbox = (
                int(inbox_res.get("messagesUnread", 0))
                if isinstance(inbox_res, dict) and inbox_res.get("messagesUnread") is not None
                else None
            )

            msg_refs = (list_res.get("messages") or [])[:limit]
            if not msg_refs:
                return {
                    "ok": True,
                    "query": q,
                    "unread_inbox_count": unread_inbox,
                    "count": 0,
                    "messages": [],
                }

            async def fetch_meta(msg_id: str) -> dict[str, Any]:
                return await self._api_request(
                    "GET",
                    f"{GMAIL_API_BASE}/messages/{quote(msg_id, safe='')}",
                    params=[
                        ("format", "metadata"),
                        ("metadataHeaders", "From"),
                        ("metadataHeaders", "Subject"),
                        ("metadataHeaders", "Date"),
                    ],
                )

            metas = await asyncio.gather(
                *(fetch_meta(str(m["id"])) for m in msg_refs if m.get("id")),
                return_exceptions=True,
            )
            messages: list[dict[str, Any]] = []
            for item in metas:
                if isinstance(item, GoogleAuthError):
                    raise item
                if isinstance(item, Exception):
                    continue
                payload = item.get("payload") or {}
                hdrs = _headers_map(payload.get("headers"))
                labels = set(item.get("labelIds") or [])
                messages.append({
                    "message_id": item.get("id") or "",
                    "thread_id": item.get("threadId") or "",
                    "from": hdrs.get("from", ""),
                    "subject": hdrs.get("subject", "(No subject)"),
                    "date": hdrs.get("date", ""),
                    "snippet": html.unescape(item.get("snippet") or "").strip(),
                    "unread": "UNREAD" in labels,
                })

            return {
                "ok": True,
                "query": q,
                "unread_inbox_count": unread_inbox,
                "count": len(messages),
                "messages": messages,
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    async def read_message(self, message_id: str) -> dict[str, Any]:
        try:
            mid = (message_id or "").strip()
            if not mid:
                return {"ok": False, "error": "message_id is required."}

            data = await self._api_request(
                "GET",
                f"{GMAIL_API_BASE}/messages/{quote(mid, safe='')}",
                params={"format": "full"},
            )
            payload = data.get("payload") or {}
            hdrs = _headers_map(payload.get("headers"))
            body_text, attachments = _extract_body_and_attachments(payload)
            if not body_text:
                body_text = html.unescape(data.get("snippet") or "").strip()

            truncated = False
            if len(body_text) > 4000:
                body_text = body_text[:3997].rstrip() + "..."
                truncated = True

            labels = set(data.get("labelIds") or [])
            return {
                "ok": True,
                "message_id": data.get("id") or mid,
                "thread_id": data.get("threadId") or "",
                "from": hdrs.get("from", ""),
                "to": hdrs.get("to", ""),
                "cc": hdrs.get("cc", ""),
                "subject": hdrs.get("subject", "(No subject)"),
                "date": hdrs.get("date", ""),
                "unread": "UNREAD" in labels,
                "body": body_text,
                "truncated": truncated,
                "attachments": attachments,
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    async def create_draft(
        self,
        to: str,
        subject: str,
        body: str,
        cc: str | None = None,
        reply_to_message_id: str | None = None,
    ) -> dict[str, Any]:
        try:
            to_addr = (to or "").strip()
            subj = (subject or "").strip()
            body_text = body or ""
            if not to_addr:
                return {"ok": False, "error": "Recipient 'to' is required."}
            if not subj and not reply_to_message_id:
                return {"ok": False, "error": "Email 'subject' is required."}

            thread_id: str | None = None
            in_reply_to: str | None = None
            references: str | None = None

            if reply_to_message_id and reply_to_message_id.strip():
                orig = await self._api_request(
                    "GET",
                    f"{GMAIL_API_BASE}/messages/{quote(reply_to_message_id.strip(), safe='')}",
                    params=[
                        ("format", "metadata"),
                        ("metadataHeaders", "Message-ID"),
                        ("metadataHeaders", "References"),
                        ("metadataHeaders", "Subject"),
                    ],
                )
                thread_id = orig.get("threadId") or None
                hdrs = _headers_map((orig.get("payload") or {}).get("headers"))
                orig_msg_id = hdrs.get("message-id", "").strip()
                orig_refs = hdrs.get("references", "").strip()
                if orig_msg_id:
                    in_reply_to = orig_msg_id
                    references = f"{orig_refs} {orig_msg_id}".strip() if orig_refs else orig_msg_id
                if not subj:
                    orig_subj = hdrs.get("subject", "")
                    subj = orig_subj if orig_subj.lower().startswith("re:") else f"Re: {orig_subj}".strip()
                elif not subj.lower().startswith("re:"):
                    subj = f"Re: {subj}"

            msg = EmailMessage()
            msg["To"] = to_addr
            if cc and cc.strip():
                msg["Cc"] = cc.strip()
            msg["Subject"] = subj
            if in_reply_to:
                msg["In-Reply-To"] = in_reply_to
            if references:
                msg["References"] = references
            msg.set_content(body_text, subtype="plain", charset="utf-8")

            raw_b64 = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")
            draft_msg: dict[str, Any] = {"raw": raw_b64}
            if thread_id:
                draft_msg["threadId"] = thread_id

            created = await self._api_request(
                "POST",
                f"{GMAIL_API_BASE}/drafts",
                json_body={"message": draft_msg},
            )
            created_msg = created.get("message") or {}
            return {
                "ok": True,
                "draft_id": created.get("id") or "",
                "thread_id": created_msg.get("threadId") or thread_id or "",
                "to": to_addr,
                "subject": subj,
                "note": "Saved as a draft in Gmail (not sent).",
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    async def get_status(self) -> dict[str, Any]:
        if not self.configured:
            return {
                "ok": False,
                "configured": False,
                "error": "Google OAuth token not configured. Run scripts/google_auth.py.",
            }
        try:
            profile_coro = self._api_request("GET", f"{GMAIL_API_BASE}/profile")
            inbox_coro = self._api_request("GET", f"{GMAIL_API_BASE}/labels/INBOX")
            cal_coro = self._api_request("GET", f"{CALENDAR_API_BASE}/calendars/{quote(self.calendar_id, safe='')}")
            profile, inbox, cal = await asyncio.gather(profile_coro, inbox_coro, cal_coro)
            return {
                "ok": True,
                "configured": True,
                "account_email": profile.get("emailAddress") or "",
                "unread_inbox_count": inbox.get("messagesUnread"),
                "calendar_timezone": cal.get("timeZone") or self._default_timezone or "",
            }
        except Exception as exc:
            return {
                "ok": False,
                "configured": True,
                "error": str(exc),
            }


def json_loads_file(path: Path) -> Any:
    import json

    return json.loads(path.read_text(encoding="utf-8"))
