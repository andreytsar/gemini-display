#!/usr/bin/env python3
"""One-time Google OAuth 2.0 setup for S.A.R.A.H. (Gmail + Google Calendar)."""

from __future__ import annotations

import argparse
import html
import json
import os
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from app.google_workspace import (  # noqa: E402
    CALENDAR_API_BASE,
    GMAIL_API_BASE,
    GOOGLE_AUTH_URL,
    GOOGLE_SCOPES,
    GOOGLE_TOKEN_URL,
)


def _http_post_form(url: str, data: dict[str, str]) -> dict[str, Any]:
    try:
        import httpx

        with httpx.Client(timeout=15.0) as client:
            resp = client.post(url, data=data)
            payload = resp.json()
            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code}: {payload}")
            return payload
    except ImportError:
        encoded = urllib.parse.urlencode(data).encode("utf-8")
        req = urllib.request.Request(url, data=encoded, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=15.0) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"HTTP {exc.code}: {body}") from exc


def _http_get_json(url: str, access_token: str) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {access_token}"}
    try:
        import httpx

        with httpx.Client(timeout=15.0) as client:
            resp = client.get(url, headers=headers)
            payload = resp.json()
            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code}: {payload}")
            return payload
    except ImportError:
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=15.0) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"HTTP {exc.code}: {body}") from exc


def _load_client_info(credentials_path: Path) -> tuple[str, str, str]:
    if not credentials_path.exists():
        raise FileNotFoundError(
            f"Google OAuth credentials file not found: {credentials_path}\n"
            "Download your Desktop app OAuth JSON from Google Cloud Console and save it there."
        )
    raw = json.loads(credentials_path.read_text(encoding="utf-8"))
    section = raw.get("installed") or raw.get("web") or raw
    client_id = (section.get("client_id") or "").strip()
    client_secret = (section.get("client_secret") or "").strip()
    token_uri = (section.get("token_uri") or GOOGLE_TOKEN_URL).strip() or GOOGLE_TOKEN_URL
    if not client_id or not client_secret:
        raise ValueError(f"Invalid Google OAuth credentials JSON in {credentials_path}: missing client_id/client_secret.")
    return client_id, client_secret, token_uri


def _wait_for_callback(port: int, expected_state: str, open_browser: bool, auth_url: str) -> str:
    result: dict[str, str] = {}
    done = threading.Event()

    class CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return
            qs = urllib.parse.parse_qs(parsed.query)
            err = (qs.get("error") or [""])[0]
            state = (qs.get("state") or [""])[0]
            code = (qs.get("code") or [""])[0]

            if err:
                result["error"] = f"Google returned OAuth error: {err}"
                body = f"<h2>Authorization failed</h2><p>{html.escape(err)}</p><p>You may close this window.</p>"
                status = 400
            elif state != expected_state:
                result["error"] = "CSRF state mismatch on OAuth callback."
                body = "<h2>State mismatch</h2><p>Please retry scripts/google_auth.py.</p>"
                status = 400
            elif not code:
                result["error"] = "Missing authorization code in callback."
                body = "<h2>Missing code</h2><p>Please retry scripts/google_auth.py.</p>"
                status = 400
            else:
                result["code"] = code
                body = "<h2>S.A.R.A.H. connected!</h2><p>Gmail and Google Calendar authorized. You may close this tab.</p>"
                status = 200

            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body.encode("utf-8"))
            done.set()

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = HTTPServer(("127.0.0.1", port), CallbackHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        print("\nOpen this URL in your browser to authorize S.A.R.A.H.:\n")
        print(auth_url)
        print()
        if open_browser:
            try:
                webbrowser.open(auth_url)
            except Exception:
                pass
        print(f"Waiting for callback on http://127.0.0.1:{port}/callback ...")
        if not done.wait(timeout=300):
            raise TimeoutError("Timed out after 5 minutes waiting for OAuth callback.")
        if "error" in result:
            raise RuntimeError(result["error"])
        return result["code"]
    finally:
        server.shutdown()
        server.server_close()


def _prompt_manual_code(auth_url: str, expected_state: str, redirect_uri: str) -> str:
    print("\n1. Open this URL in any browser on your computer or phone:\n")
    print(auth_url)
    print(
        "\n2. Approve access. Your browser will redirect to a URL starting with:\n"
        f"   {redirect_uri}?state=...&code=...\n"
        "   (The browser page will show 'connection refused' — that is expected in --manual mode.)\n"
    )
    pasted = input("3. Copy the FULL redirected URL from your browser address bar and paste it here:\n> ").strip()
    if not pasted:
        raise RuntimeError("No callback URL provided.")

    if "://" in pasted or "?" in pasted:
        parsed = urllib.parse.urlparse(pasted)
        qs = urllib.parse.parse_qs(parsed.query)
        if qs.get("error"):
            raise RuntimeError(f"Google returned OAuth error: {qs['error'][0]}")
        state = (qs.get("state") or [""])[0]
        if state and state != expected_state:
            raise RuntimeError("OAuth state mismatch. Please re-run and use the URL from this session.")
        code = (qs.get("code") or [""])[0]
        if not code:
            raise RuntimeError("Could not find 'code=' query parameter in the pasted URL.")
        return code

    return pasted


def _save_token(token_path: Path, data: dict[str, Any]) -> None:
    token_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = token_path.with_name(f".{token_path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, token_path)


def main() -> int:
    parser = argparse.ArgumentParser(description="Authorize S.A.R.A.H. with Gmail & Google Calendar (OAuth 2.0).")
    parser.add_argument(
        "--credentials",
        type=Path,
        default=BASE_DIR / "google_credentials.json",
        help="Path to downloaded Google OAuth client JSON (default: google_credentials.json).",
    )
    parser.add_argument(
        "--token",
        type=Path,
        default=BASE_DIR / "google_token.json",
        help="Output path for saved OAuth tokens (default: google_token.json).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8765,
        help="Loopback redirect port (default: 8765).",
    )
    parser.add_argument(
        "--manual",
        action="store_true",
        help="Skip local HTTP server and paste the redirected callback URL manually (best over SSH).",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not attempt to auto-open a local browser.",
    )
    args = parser.parse_args()

    try:
        client_id, client_secret, token_uri = _load_client_info(args.credentials)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    redirect_uri = f"http://127.0.0.1:{args.port}/callback"
    state = secrets.token_urlsafe(24)
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(GOOGLE_SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": state,
    }
    auth_url = f"{GOOGLE_AUTH_URL}?{urllib.parse.urlencode(params)}"

    try:
        if args.manual:
            code = _prompt_manual_code(auth_url, state, redirect_uri)
        else:
            code = _wait_for_callback(args.port, state, not args.no_browser, auth_url)

        token_resp = _http_post_form(
            token_uri,
            {
                "code": code,
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
        )
    except Exception as exc:
        print(f"\nAuthorization failed: {exc}", file=sys.stderr)
        return 1

    access_token = (token_resp.get("access_token") or "").strip()
    refresh_token = (token_resp.get("refresh_token") or "").strip()
    if not access_token:
        print(f"Error: token response missing access_token: {token_resp}", file=sys.stderr)
        return 1
    if not refresh_token:
        print(
            "Error: Google did not return a refresh_token. Revoke previous app access in your Google Account "
            "(https://myaccount.google.com/permissions) and re-run this script.",
            file=sys.stderr,
        )
        return 1

    token_data = {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expires_at": time.time() + int(token_resp.get("expires_in") or 3600),
        "token_uri": token_uri,
        "client_id": client_id,
        "client_secret": client_secret,
        "scopes": GOOGLE_SCOPES,
    }
    _save_token(args.token, token_data)

    print(f"\nSaved OAuth token to {args.token} (mode 600).")

    try:
        profile = _http_get_json(f"{GMAIL_API_BASE}/profile", access_token)
        cal = _http_get_json(f"{CALENDAR_API_BASE}/calendars/primary", access_token)
        print(f"Verified Gmail account: {profile.get('emailAddress', 'unknown')}")
        print(f"Verified primary Calendar timezone: {cal.get('timeZone', 'unknown')}")
    except Exception as exc:
        print(f"Warning: token saved, but verification API check failed: {exc}", file=sys.stderr)
        return 1

    print("\nDone! Restart gemini-display.service if running, and S.A.R.A.H. is ready for Gmail & Calendar.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
