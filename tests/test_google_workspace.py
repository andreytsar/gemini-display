from __future__ import annotations

import base64
import email
import importlib
import json
import os
import sys
import tempfile
import time
import types
import unittest
from email.header import decode_header, make_header
from pathlib import Path
from typing import Any

import httpx

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.google_workspace import GoogleWorkspaceService  # noqa: E402


def _b64url(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii")


def _decode_mime_header(val: str) -> str:
    return str(make_header(decode_header(val)))


def _install_missing_stubs() -> dict[str, Any]:
    """Install lightweight stubs only for optional deps missing outside .venv."""
    saved: dict[str, Any] = {}

    def set_stub(name: str, mod: types.ModuleType) -> None:
        saved[name] = sys.modules.get(name)
        sys.modules[name] = mod

    try:
        import dotenv  # noqa: F401
    except ImportError:
        dotenv_mod = types.ModuleType("dotenv")

        def dotenv_values(path: Path) -> dict[str, str]:
            out: dict[str, str] = {}
            for line in Path(path).read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
            return out

        dotenv_mod.dotenv_values = dotenv_values  # type: ignore[attr-defined]
        set_stub("dotenv", dotenv_mod)

    try:
        import fastapi  # noqa: F401
    except ImportError:
        fastapi_mod = types.ModuleType("fastapi")
        fastapi_mod.WebSocket = type("WebSocket", (), {})  # type: ignore[attr-defined]
        fastapi_mod.WebSocketDisconnect = type("WebSocketDisconnect", (Exception,), {})  # type: ignore[attr-defined]
        set_stub("fastapi", fastapi_mod)

    try:
        from google import genai  # noqa: F401
    except ImportError:
        google_pkg = sys.modules.get("google") or types.ModuleType("google")
        if "google" not in sys.modules:
            set_stub("google", google_pkg)

        genai_mod = types.ModuleType("google.genai")
        types_mod = types.ModuleType("google.genai.types")

        class _StubObj:
            def __init__(self, **kwargs: Any) -> None:
                for k, v in kwargs.items():
                    setattr(self, k, v)

        class _TypeEnum:
            OBJECT = "OBJECT"
            STRING = "STRING"
            INTEGER = "INTEGER"
            BOOLEAN = "BOOLEAN"
            ARRAY = "ARRAY"

        types_mod.FunctionDeclaration = _StubObj  # type: ignore[attr-defined]
        types_mod.Schema = _StubObj  # type: ignore[attr-defined]
        types_mod.Tool = _StubObj  # type: ignore[attr-defined]
        types_mod.Type = _TypeEnum  # type: ignore[attr-defined]
        types_mod.VoiceConfig = _StubObj  # type: ignore[attr-defined]
        types_mod.PrebuiltVoiceConfig = _StubObj  # type: ignore[attr-defined]
        types_mod.SpeechConfig = _StubObj  # type: ignore[attr-defined]
        types_mod.AudioTranscriptionConfig = _StubObj  # type: ignore[attr-defined]
        types_mod.LiveConnectConfig = _StubObj  # type: ignore[attr-defined]
        types_mod.Content = _StubObj  # type: ignore[attr-defined]
        types_mod.Part = _StubObj  # type: ignore[attr-defined]
        types_mod.Blob = _StubObj  # type: ignore[attr-defined]
        types_mod.FunctionResponse = _StubObj  # type: ignore[attr-defined]
        types_mod.GenerateContentConfig = _StubObj  # type: ignore[attr-defined]

        genai_mod.types = types_mod  # type: ignore[attr-defined]
        genai_mod.Client = _StubObj  # type: ignore[attr-defined]
        google_pkg.genai = genai_mod  # type: ignore[attr-defined]
        set_stub("google.genai", genai_mod)
        set_stub("google.genai.types", types_mod)

    try:
        import astral  # noqa: F401
    except ImportError:
        astral_mod = types.ModuleType("astral")
        astral_mod.Observer = type("Observer", (), {})  # type: ignore[attr-defined]
        astral_moon = types.ModuleType("astral.moon")
        astral_moon.moonrise = lambda *a, **k: None  # type: ignore[attr-defined]
        astral_moon.moonset = lambda *a, **k: None  # type: ignore[attr-defined]
        astral_moon.phase = lambda *a, **k: 0.0  # type: ignore[attr-defined]
        astral_sun = types.ModuleType("astral.sun")
        astral_sun.sun = lambda *a, **k: {}  # type: ignore[attr-defined]
        set_stub("astral", astral_mod)
        set_stub("astral.moon", astral_moon)
        set_stub("astral.sun", astral_sun)

    try:
        import samsungtvws  # noqa: F401
    except ImportError:
        stv_mod = types.ModuleType("samsungtvws")
        stv_mod.SamsungTVWS = type("SamsungTVWS", (), {})  # type: ignore[attr-defined]
        set_stub("samsungtvws", stv_mod)

    try:
        import wakeonlan  # noqa: F401
    except ImportError:
        wol_mod = types.ModuleType("wakeonlan")
        wol_mod.send_magic_packet = lambda *a, **k: None  # type: ignore[attr-defined]
        set_stub("wakeonlan", wol_mod)

    return saved


def _restore_stubs(saved: dict[str, Any]) -> None:
    for name, orig in saved.items():
        if orig is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = orig


class TestGoogleWorkspaceService(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmpdir.name)
        self.token_file = self.tmp_path / "google_token.json"
        self.creds_file = self.tmp_path / "google_credentials.json"
        self.creds_file.write_text(
            json.dumps({
                "installed": {
                    "client_id": "test-client-id",
                    "client_secret": "test-client-secret",
                    "token_uri": "https://oauth2.googleapis.com/token",
                }
            }),
            encoding="utf-8",
        )

    async def asyncTearDown(self) -> None:
        self.tmpdir.cleanup()

    def _write_token(self, *, access_token: str = "tok-valid", expires_at: float | None = None) -> None:
        self.token_file.write_text(
            json.dumps({
                "access_token": access_token,
                "refresh_token": "ref-123",
                "expires_at": expires_at if expires_at is not None else time.time() + 3600,
                "client_id": "test-client-id",
                "client_secret": "test-client-secret",
                "token_uri": "https://oauth2.googleapis.com/token",
            }),
            encoding="utf-8",
        )

    async def test_configured_dynamic_toggle(self) -> None:
        svc = GoogleWorkspaceService(self.token_file, self.creds_file)
        try:
            self.assertFalse(svc.configured)
            st = await svc.get_status()
            self.assertFalse(st["ok"])
            self.assertFalse(st["configured"])

            self._write_token()
            self.assertTrue(svc.configured)
        finally:
            await svc.aclose()

    async def test_token_refresh_on_expiry_and_401_retry(self) -> None:
        self._write_token(access_token="expired-tok", expires_at=time.time() - 10)
        calls: list[tuple[str, str, str | None]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            auth = request.headers.get("Authorization")
            calls.append((request.method, str(request.url), auth))
            if str(request.url) == "https://oauth2.googleapis.com/token":
                tok = "refreshed-1" if calls.count(("POST", "https://oauth2.googleapis.com/token", None)) == 1 else "refreshed-2"
                return httpx.Response(200, json={"access_token": tok, "expires_in": 3600})
            if "/gmail/v1/users/me/profile" in str(request.url):
                if auth == "Bearer refreshed-1":
                    return httpx.Response(401, json={"error": {"message": "Invalid Credentials"}})
                return httpx.Response(200, json={"emailAddress": "andrey@example.com"})
            if "/gmail/v1/users/me/labels/INBOX" in str(request.url):
                return httpx.Response(200, json={"messagesUnread": 4})
            if "/calendar/v3/calendars/primary" in str(request.url):
                return httpx.Response(200, json={"id": "primary", "timeZone": "Asia/Jerusalem"})
            return httpx.Response(404, json={"error": "not found"})

        svc = GoogleWorkspaceService(self.token_file, self.creds_file, transport=httpx.MockTransport(handler))
        try:
            status = await svc.get_status()
            self.assertTrue(status["ok"])
            self.assertEqual(status["account_email"], "andrey@example.com")
            self.assertEqual(status["unread_inbox_count"], 4)
            self.assertEqual(status["calendar_timezone"], "Asia/Jerusalem")

            persisted = json.loads(self.token_file.read_text(encoding="utf-8"))
            self.assertEqual(persisted["access_token"], "refreshed-2")
        finally:
            await svc.aclose()

    async def test_calendar_list_create_and_update(self) -> None:
        self._write_token()
        requests_log: list[tuple[str, str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            body = json.loads(request.content.decode("utf-8")) if request.content else None
            requests_log.append((request.method, url, body))

            if url.endswith("/calendars/primary"):
                return httpx.Response(200, json={"id": "primary", "timeZone": "Asia/Jerusalem"})
            if "/users/me/calendarList" in url:
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {"id": "primary", "summary": "Andrey", "primary": True, "selected": True},
                            {"id": "family@group.calendar.google.com", "summary": "Family", "selected": True},
                            {"id": "hidden@group.calendar.google.com", "summary": "Hidden", "selected": False},
                        ]
                    },
                )
            if "/calendars/primary/events" in url and request.method == "GET" and not url.endswith("/ev-timed"):
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "id": "ev-timed",
                                "summary": "Dentist",
                                "start": {"dateTime": "2026-12-01T15:00:00+02:00"},
                                "end": {"dateTime": "2026-12-01T15:45:00+02:00"},
                                "location": "Tel Aviv",
                            },
                            {
                                "id": "ev-allday",
                                "summary": "Hanukkah Prep",
                                "start": {"date": "2026-12-01"},
                                "end": {"date": "2026-12-02"},
                            },
                        ]
                    },
                )
            if "family%40group.calendar.google.com/events" in url and request.method == "GET":
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "id": "ev-fam",
                                "summary": "School Pickup",
                                "start": {"dateTime": "2026-12-01T13:30:00+02:00"},
                                "end": {"dateTime": "2026-12-01T14:00:00+02:00"},
                            }
                        ]
                    },
                )
            if url.endswith("/calendars/primary/events") and request.method == "POST":
                return httpx.Response(
                    200,
                    json={
                        "id": "created-1",
                        "summary": body["summary"],
                        "start": body["start"],
                        "end": body["end"],
                        "htmlLink": "https://calendar.google.com/event?eid=1",
                    },
                )
            if url.endswith("/calendars/primary/events/ev-timed") and request.method == "GET":
                return httpx.Response(
                    200,
                    json={
                        "id": "ev-timed",
                        "summary": "Dentist",
                        "start": {"dateTime": "2026-12-01T15:00:00+02:00"},
                        "end": {"dateTime": "2026-12-01T15:45:00+02:00"},
                    },
                )
            if url.endswith("/calendars/primary/events/ev-timed") and request.method == "PATCH":
                return httpx.Response(
                    200,
                    json={
                        "id": "ev-timed",
                        "summary": body.get("summary", "Dentist"),
                        "start": body["start"],
                        "end": body["end"],
                    },
                )
            return httpx.Response(404, json={"error": {"message": f"Unhandled {request.method} {url}"}})

        svc = GoogleWorkspaceService(self.token_file, self.creds_file, transport=httpx.MockTransport(handler))
        try:
            listed = await svc.list_events(start_date="2026-12-01", days=1)
            self.assertTrue(listed["ok"])
            self.assertEqual(listed["count"], 3)
            # Chronological: all-day 00:00 -> School Pickup 13:30 -> Dentist 15:00
            self.assertEqual([e["event_id"] for e in listed["events"]], ["ev-allday", "ev-fam", "ev-timed"])
            # Single-day all-day event end normalized from exclusive 2026-12-02 to inclusive 2026-12-01
            self.assertEqual(listed["events"][0]["start"], "2026-12-01")
            self.assertEqual(listed["events"][0]["end"], "2026-12-01")
            self.assertEqual(listed["events"][1]["calendar_name"], "Family")

            created_timed = await svc.create_event(title="Call Mom", start="2026-12-02T18:00:00")
            self.assertTrue(created_timed["ok"])
            self.assertEqual(created_timed["start"], "2026-12-02T18:00:00+02:00")
            self.assertEqual(created_timed["end"], "2026-12-02T19:00:00+02:00")

            created_allday = await svc.create_event(title="Vacation", start="2026-12-10", end="2026-12-12")
            self.assertTrue(created_allday["ok"])
            post_body = requests_log[-1][2]
            self.assertEqual(post_body["start"], {"date": "2026-12-10"})
            self.assertEqual(post_body["end"], {"date": "2026-12-13"})
            self.assertEqual(created_allday["end"], "2026-12-12")

            # Reschedule ev-timed (45 min original duration preserved!)
            updated = await svc.update_event(event_id="ev-timed", start="2026-12-02T16:00:00")
            self.assertTrue(updated["ok"])
            self.assertEqual(updated["start"], "2026-12-02T16:00:00+02:00")
            self.assertEqual(updated["end"], "2026-12-02T16:45:00+02:00")
        finally:
            await svc.aclose()

    async def test_gmail_list_read_and_drafts(self) -> None:
        self._write_token()
        captured_drafts: list[dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "/gmail/v1/users/me/labels/INBOX" in url:
                return httpx.Response(200, json={"messagesUnread": 2})
            if "/gmail/v1/users/me/messages?" in url and "q=" in url:
                return httpx.Response(
                    200,
                    json={"messages": [{"id": "m1", "threadId": "t1"}, {"id": "m2", "threadId": "t2"}]},
                )
            if "/gmail/v1/users/me/messages/m1" in url and "format=metadata" in url:
                return httpx.Response(
                    200,
                    json={
                        "id": "m1",
                        "threadId": "t1",
                        "labelIds": ["INBOX", "UNREAD"],
                        "snippet": "Tom &amp; Jerry meeting at 4pm",
                        "payload": {
                            "headers": [
                                {"name": "From", "value": "Alice <alice@example.com>"},
                                {"name": "Subject", "value": "Quick update"},
                                {"name": "Date", "value": "Tue, 1 Dec 2026 10:00:00 +0200"},
                                {"name": "Message-ID", "value": "<orig-1@example.com>"},
                            ]
                        },
                    },
                )
            if "/gmail/v1/users/me/messages/m2" in url and "format=metadata" in url:
                return httpx.Response(
                    200,
                    json={
                        "id": "m2",
                        "threadId": "t2",
                        "labelIds": ["INBOX"],
                        "snippet": "Receipt attached",
                        "payload": {
                            "headers": [
                                {"name": "From", "value": "Billing <bill@example.com>"},
                                {"name": "Subject", "value": "Invoice #9"},
                                {"name": "Date", "value": "Tue, 1 Dec 2026 09:00:00 +0200"},
                            ]
                        },
                    },
                )
            if "/gmail/v1/users/me/messages/m2" in url and "format=full" in url:
                html_doc = (
                    "<html><head><style>body{color:red}</style><script>alert(1)</script></head>"
                    "<body><p>Hello Andrey,</p><p>See &amp; review invoice.<br>Thanks!</p></body></html>"
                )
                return httpx.Response(
                    200,
                    json={
                        "id": "m2",
                        "threadId": "t2",
                        "labelIds": ["INBOX"],
                        "payload": {
                            "mimeType": "multipart/mixed",
                            "headers": [
                                {"name": "From", "value": "Billing <bill@example.com>"},
                                {"name": "To", "value": "andrey@example.com"},
                                {"name": "Subject", "value": "Invoice #9"},
                            ],
                            "parts": [
                                {"mimeType": "text/html", "body": {"data": _b64url(html_doc)}},
                                {"filename": "invoice-9.pdf", "mimeType": "application/pdf", "body": {"attachmentId": "a1"}},
                            ],
                        },
                    },
                )
            if "/gmail/v1/users/me/messages/m3" in url and "format=full" in url:
                long_text = "A" * 4500
                return httpx.Response(
                    200,
                    json={
                        "id": "m3",
                        "threadId": "t3",
                        "labelIds": ["INBOX"],
                        "payload": {"mimeType": "text/plain", "body": {"data": _b64url(long_text)}},
                    },
                )
            if url.endswith("/gmail/v1/users/me/drafts") and request.method == "POST":
                payload = json.loads(request.content.decode("utf-8"))
                captured_drafts.append(payload)
                return httpx.Response(
                    200,
                    json={"id": f"draft-{len(captured_drafts)}", "message": {"threadId": payload["message"].get("threadId", "new-t")}},
                )
            return httpx.Response(404, json={"error": {"message": f"Unhandled {url}"}})

        svc = GoogleWorkspaceService(self.token_file, self.creds_file, transport=httpx.MockTransport(handler))
        try:
            listed = await svc.list_messages(unread_only=True, limit=5)
            self.assertTrue(listed["ok"])
            self.assertEqual(listed["unread_inbox_count"], 2)
            self.assertEqual(listed["messages"][0]["snippet"], "Tom & Jerry meeting at 4pm")
            self.assertTrue(listed["messages"][0]["unread"])

            full = await svc.read_message("m2")
            self.assertTrue(full["ok"])
            self.assertIn("See & review invoice.", full["body"])
            self.assertNotIn("alert(1)", full["body"])
            self.assertNotIn("color:red", full["body"])
            self.assertEqual(full["attachments"], ["invoice-9.pdf"])
            self.assertFalse(full["truncated"])

            long_msg = await svc.read_message("m3")
            self.assertTrue(long_msg["truncated"])
            self.assertLessEqual(len(long_msg["body"]), 4000)

            draft_reply = await svc.create_draft(
                to="alice@example.com",
                subject="Quick update / שלום / Привет",
                body="שלום Alice, Привет!",
                reply_to_message_id="m1",
            )
            self.assertTrue(draft_reply["ok"])
            self.assertEqual(draft_reply["thread_id"], "t1")
            self.assertIn("not sent", draft_reply["note"].lower())

            raw_bytes = base64.urlsafe_b64decode(captured_drafts[0]["message"]["raw"])
            parsed = email.message_from_bytes(raw_bytes)
            self.assertEqual(parsed["In-Reply-To"], "<orig-1@example.com>")
            self.assertEqual(_decode_mime_header(parsed["Subject"]), "Re: Quick update / שלום / Привет")
            self.assertEqual(parsed.get_payload(decode=True).decode("utf-8").strip(), "שלום Alice, Привет!")
        finally:
            await svc.aclose()


class TestGeminiLiveAndConfigIntegration(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._saved_stubs = _install_missing_stubs()
        cls.config_mod = importlib.import_module("app.config")
        cls.gemini_live_mod = importlib.import_module("app.gemini_live")

    @classmethod
    def tearDownClass(cls) -> None:
        _restore_stubs(cls._saved_stubs)

    async def test_build_tools_and_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            tok = td_path / "google_token.json"
            creds = td_path / "google_credentials.json"
            creds.write_text(
                json.dumps({"installed": {"client_id": "cid", "client_secret": "csec"}}),
                encoding="utf-8",
            )

            def handler(request: httpx.Request) -> httpx.Response:
                url = str(request.url)
                if url.endswith("/calendars/primary"):
                    return httpx.Response(200, json={"id": "primary", "timeZone": "UTC"})
                if "/calendarList" in url:
                    return httpx.Response(200, json={"items": [{"id": "primary", "primary": True, "selected": True}]})
                if "/calendars/primary/events" in url and request.method == "GET":
                    return httpx.Response(200, json={"items": []})
                if "/gmail/v1/users/me/labels/INBOX" in url:
                    return httpx.Response(200, json={"messagesUnread": 0})
                if "/gmail/v1/users/me/messages" in url:
                    return httpx.Response(200, json={"messages": []})
                return httpx.Response(404)

            svc = GoogleWorkspaceService(tok, creds, transport=httpx.MockTransport(handler))
            try:
                tools_off = self.gemini_live_mod.build_smart_home_tools(None, None, google=svc)
                self.assertEqual(tools_off, [])

                tok.write_text(json.dumps({"refresh_token": "r", "access_token": "a", "expires_at": time.time() + 999}), encoding="utf-8")
                tools_on = self.gemini_live_mod.build_smart_home_tools(None, None, google=svc)
                self.assertEqual(len(tools_on), 1)
                fn_names = [d.name for d in tools_on[0].function_declarations]
                self.assertEqual(
                    fn_names,
                    [
                        "calendar_list_events",
                        "calendar_create_event",
                        "calendar_update_event",
                        "gmail_list_messages",
                        "gmail_read_message",
                        "gmail_create_draft",
                    ],
                )

                res_cal, label_cal, icon_cal = await self.gemini_live_mod._execute_google_tool(
                    svc, "calendar_list_events", {"days": 2}
                )
                self.assertTrue(res_cal["ok"])
                self.assertEqual(icon_cal, "📅")
                self.assertIn("Calendar", label_cal)

                res_mail, label_mail, icon_mail = await self.gemini_live_mod._execute_google_tool(
                    svc, "gmail_list_messages", {"unread_only": True}
                )
                self.assertTrue(res_mail["ok"])
                self.assertEqual(icon_mail, "📧")
                self.assertIn("Gmail", label_mail)
            finally:
                await svc.aclose()

    async def test_config_roundtrip_google_settings(self) -> None:
        orig_env = self.config_mod.ENV_PATH
        with tempfile.TemporaryDirectory() as td:
            env_path = Path(td) / ".env"
            self.config_mod.ENV_PATH = env_path
            try:
                s = self.config_mod.Settings(
                    google_credentials_file="creds.json",
                    google_token_file=str(Path(td) / "tok.json"),
                    google_calendar_id="work@group.calendar.google.com",
                    google_timezone="Asia/Jerusalem",
                )
                self.config_mod.save_settings(s)
                loaded = self.config_mod.load_settings()
                self.assertEqual(loaded.google_credentials_file, "creds.json")
                self.assertEqual(loaded.google_token_file, str(Path(td) / "tok.json"))
                self.assertEqual(loaded.google_calendar_id, "work@group.calendar.google.com")
                self.assertEqual(loaded.google_timezone, "Asia/Jerusalem")
                self.assertFalse(loaded.to_public_dict()["google_configured"])

                (Path(td) / "tok.json").write_text("{}", encoding="utf-8")
                self.assertTrue(loaded.to_public_dict()["google_configured"])
            finally:
                self.config_mod.ENV_PATH = orig_env


if __name__ == "__main__":
    unittest.main()
