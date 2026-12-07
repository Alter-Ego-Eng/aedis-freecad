# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: 2026 Alter Ego Engineering
"""Client of the Aedis server (https://mcp.aego.ai), standard library only.

* ``sign_in`` works like any MCP client: the add-on registers itself, opens the browser at
  the Aedis sign-in page (PKCE) and receives the answer on a one-time local address
  ``http://127.0.0.1:<free port>/callback``;
* the sign-in tokens are kept in ``~/.config/aedis/cloud-<host>.json``, readable by the
  user only, and renewed when they expire;
* ``call`` runs one tool of the server (MCP ``tools/call``); ``upload`` and ``read`` move
  text files in and out of the user's private Aedis workspace.

Nothing is sent until the user signs in and runs a command.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

DEFAULT_URL = "https://mcp.aego.ai"
TIMEOUT = 900.0


class CloudError(Exception):
    pass


def _post(
    url: str,
    data: dict[str, Any],
    *,
    form: bool = False,
    headers: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> tuple[int, Any]:
    body = (urllib.parse.urlencode(data) if form else json.dumps(data)).encode()
    h = {
        "content-type": "application/x-www-form-urlencoded" if form else "application/json",
        "accept": "application/json, text/event-stream",
        **(headers or {}),
    }
    req = urllib.request.Request(url, data=body, headers=h, method="POST")  # noqa: S310 (https only, checked)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"error": raw[:200].decode(errors="replace")}
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise CloudError(f"cannot reach the Aedis server: {e}") from None


class AedisCloud:
    def __init__(self, url: str = DEFAULT_URL, token_dir: Path | None = None) -> None:
        self.url = url.rstrip("/")
        if not self.url.startswith("https://") and not self.url.startswith("http://127.0.0.1"):
            raise CloudError("the Aedis server address must start with https://")
        host = urllib.parse.urlparse(self.url).netloc.replace(":", "_")
        d = token_dir or Path.home() / ".config" / "aedis"
        self.token_file = d / f"cloud-{host}.json"
        self._tok: dict[str, Any] | None = None

    # --- sign-in tokens ----------------------------------------------------------------
    def _load(self) -> dict[str, Any] | None:
        if self._tok is None and self.token_file.is_file():
            try:
                self._tok = json.loads(self.token_file.read_text(encoding="utf-8"))
            except ValueError:
                self._tok = None
        return self._tok

    def _save(self, tok: dict[str, Any]) -> None:
        self.token_file.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(tok, f)
        self._tok = tok

    @property
    def signed_in(self) -> bool:
        return self._load() is not None

    def sign_out(self) -> None:
        self._tok = None
        self.token_file.unlink(missing_ok=True)

    def sign_in(self, open_browser: Any = webbrowser.open, wait_s: float = 900.0) -> None:
        """Sign in through the browser (e-mail link). Blocks until the browser comes back."""
        got: dict[str, str] = {}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                got.update({k: v[0] for k, v in q.items()})
                self.send_response(200)
                self.send_header("content-type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(
                    b"<p style='font-family:sans-serif'>Signed in to Aedis. "
                    b"You can close this tab and go back to FreeCAD.</p>"
                )

            def log_message(self, *a: Any) -> None:
                pass

        srv = HTTPServer(("127.0.0.1", 0), Handler)
        redirect = f"http://127.0.0.1:{srv.server_address[1]}/callback"
        st, reg = _post(
            f"{self.url}/register",
            {
                "redirect_uris": [redirect],
                "client_name": "Aedis for FreeCAD",
                "token_endpoint_auth_method": "none",
                "response_types": ["code"],
                "grant_types": ["authorization_code", "refresh_token"],
            },
        )
        if st != 201:
            srv.server_close()
            raise CloudError(f"registration refused: {reg}")
        cid = reg["client_id"]
        verifier = secrets.token_urlsafe(48)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        state = secrets.token_urlsafe(16)
        q = urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": cid,
                "redirect_uri": redirect,
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "resource": f"{self.url}/mcp",
            }
        )
        srv.timeout = 1.0
        t = threading.Thread(target=lambda: open_browser(f"{self.url}/authorize?{q}"), daemon=True)
        t.start()
        end = time.monotonic() + wait_s
        try:
            while "code" not in got and "error" not in got and time.monotonic() < end:
                srv.handle_request()
        finally:
            srv.server_close()
        if got.get("state") != state or "code" not in got:
            raise CloudError(f"sign-in not completed: {got.get('error', 'timed out')}")
        st, tok = _post(
            f"{self.url}/token",
            {
                "grant_type": "authorization_code",
                "code": got["code"],
                "redirect_uri": redirect,
                "client_id": cid,
                "code_verifier": verifier,
                "resource": f"{self.url}/mcp",
            },
            form=True,
        )
        if st != 200:
            raise CloudError(f"token request refused: {tok}")
        self._save({**tok, "client_id": cid, "expires_at": time.time() + tok["expires_in"]})

    def _access(self) -> str:
        tok = self._load()
        if tok is None:
            raise CloudError("not signed in to Aedis")
        if time.time() > float(tok["expires_at"]) - 60:
            st, new = _post(
                f"{self.url}/token",
                {
                    "grant_type": "refresh_token",
                    "refresh_token": tok["refresh_token"],
                    "client_id": tok["client_id"],
                },
                form=True,
            )
            if st != 200:
                self.sign_out()
                raise CloudError("the Aedis sign-in has expired; please sign in again")
            tok = {
                **new,
                "client_id": tok["client_id"],
                "expires_at": time.time() + new["expires_in"],
            }
            self._save(tok)
        return str(tok["access_token"])

    # --- tools -------------------------------------------------------------------------
    def call(self, tool: str, arguments: dict[str, Any], timeout: float = TIMEOUT) -> Any:
        """Run one tool; returns its structured result or raises ``CloudError``."""
        st, body = _post(
            f"{self.url}/mcp",
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            },
            headers={
                "authorization": f"Bearer {self._access()}",
                "mcp-protocol-version": "2025-06-18",
            },
            timeout=timeout,
        )
        if st == 401:
            raise CloudError("the Aedis server refused the sign-in; please sign in again")
        if st != 200 or not isinstance(body, dict):
            raise CloudError(f"Aedis server error ({st}): {body}")
        if "error" in body:
            raise CloudError(str(body["error"].get("message", body["error"])))
        res = body["result"]
        if res.get("isError"):
            text = " ".join(c.get("text", "") for c in res.get("content", []))
            raise CloudError(text[:2000] or "the tool failed")
        return res.get("structuredContent")

    def upload(self, text: str, name: str) -> None:
        self.call("workspace_write", {"path": name, "content": text, "overwrite": True})

    def read(self, name: str) -> str:
        return str(self.call("workspace_read", {"path": name})["result"]["content"])
