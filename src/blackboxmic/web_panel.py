"""Catppuccin Latte/Macchiato web management panel, live controls, and update API."""

from __future__ import annotations

import hashlib
import hmac
import html
import io
import json
from pathlib import Path
import time
from typing import TYPE_CHECKING
from urllib.parse import quote

from aiohttp import web
import qrcode
import qrcode.image.svg

from blackboxmic.config import AppConfig
from blackboxmic.db import Database, hash_password, verify_password_hash
from blackboxmic.storage import sanitize_device_id

if TYPE_CHECKING:
    from blackboxmic.server import BlackboxServer

_COOKIE_NAME = "blackboxmic_session"
_DEVICE_COOKIE_NAME = "blackboxmic_device_session"
_SESSION_TTL_SECONDS = 86400 * 7


def _sign_session(username: str, secret: str) -> str:
    exp = int(time.time()) + _SESSION_TTL_SECONDS
    payload = f"{username}:{exp}"
    sig = hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}:{sig}"


def _verify_session(cookie_val: str | None, secret: str) -> str | None:
    if not cookie_val:
        return None
    parts = cookie_val.split(":")
    if len(parts) != 3:
        return None
    username, exp_str, sig = parts
    try:
        exp = int(exp_str)
    except ValueError:
        return None
    if exp < int(time.time()):
        return None
    expected = hmac.new(
        secret.encode("utf-8"), f"{username}:{exp_str}".encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected, sig):
        return None
    return username


def _qr_svg(payload: str) -> str:
    img = qrcode.make(payload, image_factory=qrcode.image.svg.SvgPathImage)
    buf = io.BytesIO()
    img.save(buf)
    return buf.getvalue().decode("utf-8")


def _base_html(title: str, body: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>
  :root {{
    --bg: #eff1f5;
    --mantle: #e6e9ef;
    --surface: #ccd0da;
    --text: #4c4f69;
    --subtext: #6c6f85;
    --accent: #7287fd;
    --accent-fg: #eff1f5;
    --danger: #d20f39;
    --ok: #40a02b;
    --warn: #df8e1d;
    --border: #bcc0cc;
  }}
  @media (prefers-color-scheme: dark) {{
    :root:not([data-theme="latte"]) {{
      --bg: #24273a;
      --mantle: #1e2030;
      --surface: #363a4f;
      --text: #cad3f5;
      --subtext: #a5adcb;
      --accent: #b7bdf8;
      --accent-fg: #1e2030;
      --danger: #ed8796;
      --ok: #a6da95;
      --warn: #eed49f;
      --border: #494d64;
    }}
  }}
  :root[data-theme="macchiato"] {{
    --bg: #24273a;
    --mantle: #1e2030;
    --surface: #363a4f;
    --text: #cad3f5;
    --subtext: #a5adcb;
    --accent: #b7bdf8;
    --accent-fg: #1e2030;
    --danger: #ed8796;
    --ok: #a6da95;
    --warn: #eed49f;
    --border: #494d64;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.5;
  }}
  .container {{ max-width: 1040px; margin: 0 auto; padding: 24px 16px; }}
  header {{
    display: flex; align-items: center; justify-content: space-between;
    gap: 12px; margin-bottom: 24px; flex-wrap: wrap;
  }}
  h1, h2, h3 {{ margin: 0 0 12px; }}
  .card {{
    background: var(--mantle);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 18px;
    margin-bottom: 18px;
    overflow-x: auto;
  }}
  .btn {{
    display: inline-flex; align-items: center; justify-content: center;
    padding: 8px 14px; border-radius: 8px; border: 1px solid transparent;
    background: var(--accent); color: var(--accent-fg);
    font-weight: 600; cursor: pointer; text-decoration: none; font-size: 14px;
  }}
  .btn-secondary {{
    background: var(--surface); color: var(--text); border-color: var(--border);
  }}
  .btn-danger {{ background: var(--danger); color: var(--accent-fg); }}
  .btn-sm {{ padding: 5px 10px; font-size: 13px; }}
  input[type=text], input[type=password] {{
    padding: 8px 10px; border-radius: 8px; border: 1px solid var(--border);
    background: var(--bg); color: var(--text); font-size: 14px;
  }}
  table {{ width: 100%; border-collapse: collapse; font-size: 14px; }}
  th, td {{ text-align: left; padding: 10px 8px; border-bottom: 1px solid var(--border); vertical-align: middle; }}
  th {{ color: var(--subtext); font-weight: 600; }}
  .badge {{
    display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 12px; font-weight: 600;
  }}
  .badge-ok {{ background: color-mix(in srgb, var(--ok) 20%, transparent); color: var(--ok); }}
  .badge-warn {{ background: color-mix(in srgb, var(--warn) 20%, transparent); color: var(--warn); }}
  .badge-danger {{ background: color-mix(in srgb, var(--danger) 20%, transparent); color: var(--danger); }}
  .mono {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }}
  .muted {{ color: var(--subtext); font-size: 13px; }}
  .row {{ display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }}
  .qr-box {{ background: #ffffff; padding: 12px; border-radius: 10px; display: inline-block; }}
  .banner {{
    border: 1px solid var(--accent);
    background: color-mix(in srgb, var(--accent) 14%, transparent);
    border-radius: 10px; padding: 12px 14px; margin-bottom: 16px;
  }}
  audio {{ height: 32px; max-width: 280px; }}
</style>
<script>
  (function() {{
    const saved = localStorage.getItem('bbm_theme');
    if (saved) document.documentElement.setAttribute('data-theme', saved);
  }})();
  function toggleTheme() {{
    const cur = document.documentElement.getAttribute('data-theme');
    const prefersDark = window.matchMedia('(prefers-color-scheme: dark)').matches;
    const isDark = cur ? cur === 'macchiato' : prefersDark;
    const next = isDark ? 'latte' : 'macchiato';
    document.documentElement.setAttribute('data-theme', next);
    localStorage.setItem('bbm_theme', next);
  }}
</script>
</head>
<body>
<div class="container">
{body}
</div>
</body>
</html>"""


class WebPanel:
    """HTTP handlers for the admin panel, recordings playback, live control, and update API."""

    def __init__(
        self,
        config: AppConfig,
        db: Database,
        server: BlackboxServer | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.server = server

    def register_routes(self, app: web.Application) -> None:
        app.router.add_get("/login", self.handle_login_page)
        app.router.add_post("/login", self.handle_login_post)
        app.router.add_post("/logout", self.handle_logout)
        app.router.add_get("/panel/pair", self.handle_create_pair)
        app.router.add_post("/panel/pair", self.handle_create_pair)
        app.router.add_get("/panel/state", self.handle_panel_state)
        app.router.add_post("/panel/devices/{device_id}/rename", self.handle_panel_rename)
        app.router.add_post("/panel/devices/{device_id}/reset", self.handle_panel_reset)
        app.router.add_post("/panel/devices/{device_id}/revoke", self.handle_panel_revoke)
        app.router.add_post("/panel/devices/{device_id}/delete", self.handle_panel_delete)
        app.router.add_post("/panel/sessions/{device_id}/pause", self.handle_session_pause)
        app.router.add_post("/panel/sessions/{device_id}/resume", self.handle_session_resume)
        app.router.add_post("/panel/sessions/{device_id}/force-stop", self.handle_session_force_stop)
        app.router.add_get("/panel/recordings/{rel_path:.+}", self.handle_get_recording)
        app.router.add_post("/panel/recordings/describe", self.handle_panel_describe_recording)
        app.router.add_post("/panel/recordings/delete", self.handle_panel_delete_recording)
        app.router.add_post("/panel/password", self.handle_panel_change_password)
        app.router.add_get("/device", self.handle_device_portal)
        app.router.add_get("/device/login", self.handle_device_login_page)
        app.router.add_post("/device/login", self.handle_device_login_post)
        app.router.add_post("/device/logout", self.handle_device_logout)
        app.router.add_get("/device/recordings/{rel_path:.+}", self.handle_device_get_recording)
        app.router.add_post("/device/recordings/describe", self.handle_device_describe_recording)
        app.router.add_post("/device/recordings/delete", self.handle_device_delete_recording)
        app.router.add_post("/api/pair", self.handle_api_pair)
        app.router.add_post("/api/device/rename", self.handle_api_device_rename)
        app.router.add_get("/api/update/latest", self.handle_api_update_latest)
        app.router.add_get("/api/update/apk", self.handle_api_update_apk)

    def _current_user(self, request: web.Request) -> str | None:
        return _verify_session(
            request.cookies.get(_COOKIE_NAME),
            self.config.panel.session_secret,
        )

    def _current_device(self, request: web.Request) -> str | None:
        val = _verify_session(
            request.cookies.get(_DEVICE_COOKIE_NAME),
            self.config.panel.session_secret,
        )
        if not val or not val.startswith("dev|"):
            return None
        return val[4:]

    def _verify_admin_password(self, password: str) -> bool:
        stored_hash = self.db.get_setting("admin_password_hash")
        if stored_hash:
            return verify_password_hash(password, stored_hash)
        expected_pw = self.config.panel.admin_password
        return bool(expected_pw) and hmac.compare_digest(password, expected_pw)

    async def handle_login_page(self, request: web.Request) -> web.Response:
        if not self.config.panel.enabled:
            raise web.HTTPNotFound()
        err = request.query.get("err", "")
        err_html = f'<p style="color:var(--danger)">{html.escape(err)}</p>' if err else ""
        body = f"""
        <header>
          <h1>BlackboxMic</h1>
          <button class="btn btn-secondary btn-sm" type="button" onclick="toggleTheme()">Theme</button>
        </header>
        <div class="card" style="max-width:420px;margin:40px auto">
          <h2>Admin Sign In</h2>
          {err_html}
          <form method="post" action="/login">
            <div style="margin-bottom:12px">
              <label class="muted">Username</label><br>
              <input type="text" name="username" required style="width:100%">
            </div>
            <div style="margin-bottom:16px">
              <label class="muted">Password</label><br>
              <input type="password" name="password" required style="width:100%">
            </div>
            <button class="btn" type="submit" style="width:100%">Sign In</button>
          </form>
          <p class="muted" style="margin-top:14px;text-align:center">
            Device owner? <a href="/device/login" style="color:var(--accent)">Sign in to Device Portal</a>
          </p>
        </div>
        """
        return web.Response(text=_base_html("BlackboxMic - Sign In", body), content_type="text/html")

    async def handle_login_post(self, request: web.Request) -> web.Response:
        if not self.config.panel.enabled:
            raise web.HTTPNotFound()
        form = await request.post()
        user = str(form.get("username", ""))
        pw = str(form.get("password", ""))
        if (
            hmac.compare_digest(user, self.config.panel.admin_username)
            and self._verify_admin_password(pw)
        ):
            resp = web.HTTPFound("/")
            resp.set_cookie(
                _COOKIE_NAME,
                _sign_session(user, self.config.panel.session_secret),
                httponly=True,
                samesite="Lax",
                max_age=_SESSION_TTL_SECONDS,
            )
            raise resp
        raise web.HTTPFound("/login?err=Invalid+credentials")

    async def handle_logout(self, request: web.Request) -> web.Response:
        resp = web.HTTPFound("/login")
        resp.del_cookie(_COOKIE_NAME)
        raise resp

    async def handle_dashboard(
        self,
        request: web.Request,
        *,
        pair_code: str | None = None,
        pair_expires: str | None = None,
        banner_msg: str | None = None,
    ) -> web.Response:
        if not self.config.panel.enabled:
            return web.Response(text="BlackboxMic WebSocket endpoint", content_type="text/plain")
        if self._current_user(request) is None:
            raise web.HTTPFound("/login")

        banner_html = f'<div class="banner">{banner_msg}</div>' if banner_msg else ""

        pair_html = ""
        auto_refresh_script = ""
        devices = self.db.list_devices()
        active_sessions = self.server.active_sessions if self.server else {}

        if pair_code:
            qr_payload = json.dumps({"url": self.config.panel.public_ws_url, "code": pair_code})
            svg = _qr_svg(qr_payload)
            pair_html = f"""
            <div class="card">
              <div class="row" style="justify-content:space-between">
                <h3>Pair New Device</h3>
                <a class="btn btn-secondary btn-sm" href="/">Close</a>
              </div>
              <div class="row">
                <div class="qr-box">{svg}</div>
                <div>
                  <p class="muted">Scan this QR code in BlackboxMic Android Settings, or enter code:</p>
                  <p class="mono" style="font-size:28px;font-weight:700;letter-spacing:4px;margin:8px 0">{html.escape(pair_code)}</p>
                  <p class="muted">Server URL: <span class="mono">{html.escape(self.config.panel.public_ws_url)}</span></p>
                  <p class="muted">Expires: <span class="mono">{html.escape(pair_expires or "")}</span></p>
                </div>
              </div>
            </div>
            """
            # Auto-reload when a new device pairs so it appears immediately.
            auto_refresh_script = f"""
            <script>
              const initialDevices = {len(devices)};
              setInterval(async () => {{
                try {{
                  const r = await fetch('/panel/state');
                  if (!r.ok) return;
                  const s = await r.json();
                  if (s.device_count !== initialDevices) window.location.href = '/';
                }} catch (_) {{}}
              }}, 2500);
            </script>
            """

        # Live Recordings section (Pause / Resume / Force Stop only)
        live_rows = []
        for dev_id, sess in active_sessions.items():
            dev_obj = self.db.get_device(dev_id)
            label = dev_obj.custom_name if dev_obj else dev_id
            state_badge = (
                '<span class="badge badge-warn">Paused</span>'
                if sess.paused
                else '<span class="badge badge-ok">Live</span>'
            )
            pause_btn = (
                f'<form method="post" action="/panel/sessions/{html.escape(dev_id)}/resume">'
                f'<button class="btn btn-sm" type="submit">Resume</button></form>'
                if sess.paused
                else f'<form method="post" action="/panel/sessions/{html.escape(dev_id)}/pause">'
                f'<button class="btn btn-secondary btn-sm" type="submit">Pause</button></form>'
            )
            live_rows.append(
                f"""
                <tr>
                  <td><b>{html.escape(label)}</b> <span class="muted mono">({html.escape(dev_id)})</span></td>
                  <td class="mono">{html.escape(sess.recording_path.name)}</td>
                  <td>{state_badge}</td>
                  <td>
                    <div class="row">
                      {pause_btn}
                      <form method="post" action="/panel/sessions/{html.escape(dev_id)}/force-stop">
                        <button class="btn btn-danger btn-sm" type="submit">Force Stop</button>
                      </form>
                    </div>
                  </td>
                </tr>
                """
            )
        live_html = (
            "<table><thead><tr><th>Device</th><th>File</th><th>State</th><th>Controls</th></tr></thead><tbody>"
            + "".join(live_rows)
            + "</tbody></table>"
            if live_rows
            else '<p class="muted">No active live streams right now.</p>'
        )

        # Enrolled Devices section
        rows_html = []
        for dev in devices:
            status_badge = (
                '<span class="badge badge-danger">Revoked</span>'
                if dev.revoked
                else '<span class="badge badge-ok">Active</span>'
            )
            revoke_label = "Restore" if dev.revoked else "Revoke"
            rows_html.append(
                f"""
                <tr>
                  <td>
                    <form method="post" action="/panel/devices/{html.escape(dev.device_id)}/rename" class="row">
                      <input type="text" name="custom_name" value="{html.escape(dev.custom_name)}" style="width:150px">
                      <button class="btn btn-secondary btn-sm" type="submit">Rename</button>
                    </form>
                  </td>
                  <td class="mono">{html.escape(dev.device_id)}</td>
                  <td>{html.escape(dev.model)}</td>
                  <td>{html.escape(dev.os_version)}</td>
                  <td>{status_badge}</td>
                  <td class="muted mono">{html.escape((dev.last_seen_at or "")[:19])}</td>
                  <td>
                    <div class="row">
                      <form method="post" action="/panel/devices/{html.escape(dev.device_id)}/reset">
                        <button class="btn btn-secondary btn-sm" type="submit">Reset Key</button>
                      </form>
                      <form method="post" action="/panel/devices/{html.escape(dev.device_id)}/revoke">
                        <input type="hidden" name="revoked" value="{0 if dev.revoked else 1}">
                        <button class="btn btn-secondary btn-sm" type="submit">{revoke_label}</button>
                      </form>
                      <form method="post" action="/panel/devices/{html.escape(dev.device_id)}/delete">
                        <button class="btn btn-danger btn-sm" type="submit">Delete</button>
                      </form>
                    </div>
                  </td>
                </tr>
                """
            )
        devices_table = (
            "<table><thead><tr><th>Name</th><th>Device ID</th><th>Model</th><th>OS</th><th>Status</th><th>Last Seen (UTC)</th><th>Actions</th></tr></thead><tbody>"
            + "".join(rows_html)
            + "</tbody></table>"
            if rows_html
            else '<p class="muted">No enrolled devices yet. Click "Pair New Device" to add one.</p>'
        )

        # Recent Recordings section with inline <audio> player, description, and delete
        rec_items = self._recent_recordings(limit=20)
        descriptions = self.db.get_recording_descriptions([rel for rel, _ in rec_items])
        rec_rows = []
        for rel, size in rec_items:
            url_path = "/panel/recordings/" + quote(rel, safe="/")
            desc = descriptions.get(rel, "")
            rec_rows.append(
                f"""
                <tr>
                  <td class="mono">{html.escape(rel)}</td>
                  <td class="mono">{max(1, size // 1024)} KB</td>
                  <td>
                    <form method="post" action="/panel/recordings/describe" class="row">
                      <input type="hidden" name="rel_path" value="{html.escape(rel)}">
                      <input type="text" name="description" value="{html.escape(desc)}" placeholder="Add description..." style="width:160px">
                      <button class="btn btn-secondary btn-sm" type="submit">Save</button>
                    </form>
                  </td>
                  <td><audio controls preload="none" src="{html.escape(url_path)}"></audio></td>
                  <td>
                    <div class="row">
                      <a class="btn btn-secondary btn-sm" href="{html.escape(url_path)}" download>Download</a>
                      <form method="post" action="/panel/recordings/delete">
                        <input type="hidden" name="rel_path" value="{html.escape(rel)}">
                        <button class="btn btn-danger btn-sm" type="submit">Delete</button>
                      </form>
                    </div>
                  </td>
                </tr>
                """
            )
        rec_html = (
            "<table><thead><tr><th>Recording Path</th><th>Size</th><th>Description</th><th>Listen</th><th>Actions</th></tr></thead><tbody>"
            + "".join(rec_rows)
            + "</tbody></table>"
            if rec_rows
            else '<p class="muted">No recordings yet.</p>'
        )

        pw_card = """
        <div class="card">
          <h2>Admin Password</h2>
          <form method="post" action="/panel/password" class="row">
            <input type="password" name="old_password" placeholder="Current password" required>
            <input type="password" name="new_password" placeholder="New password (min 8 chars)" required minlength="8">
            <input type="password" name="confirm_password" placeholder="Confirm new password" required minlength="8">
            <button class="btn btn-secondary" type="submit">Change Password</button>
          </form>
        </div>
        """

        body = f"""
        <header>
          <div>
            <h1>BlackboxMic</h1>
            <div class="muted">Hardware-bound audio streaming &amp; device manager</div>
          </div>
          <div class="row">
            <a class="btn btn-secondary" href="/">Refresh</a>
            <form method="post" action="/panel/pair">
              <button class="btn" type="submit">Pair New Device</button>
            </form>
            <button class="btn btn-secondary" type="button" onclick="toggleTheme()">Theme</button>
            <form method="post" action="/logout">
              <button class="btn btn-secondary" type="submit">Logout</button>
            </form>
          </div>
        </header>
        {banner_html}
        {pair_html}
        <div class="card">
          <h2>Live Recordings</h2>
          {live_html}
        </div>
        <div class="card">
          <h2>Enrolled Devices</h2>
          {devices_table}
        </div>
        <div class="card">
          <h2>Recent Recordings</h2>
          {rec_html}
        </div>
        {pw_card}
        {auto_refresh_script}
        """
        return web.Response(text=_base_html("BlackboxMic Panel", body), content_type="text/html")

    def _recent_recordings(
        self,
        limit: int = 20,
        device_id: str | None = None,
    ) -> list[tuple[str, int]]:
        root = self.config.storage.recordings_dir
        search_root = root / sanitize_device_id(device_id) if device_id else root
        if not search_root.exists():
            return []
        files = [p for p in search_root.rglob("*.opus") if p.is_file()]
        files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        result: list[tuple[str, int]] = []
        for p in files[:limit]:
            try:
                rel = p.relative_to(root).as_posix()
            except ValueError:
                rel = str(p)
            result.append((rel, p.stat().st_size))
        return result

    async def handle_panel_state(self, request: web.Request) -> web.Response:
        if self._current_user(request) is None:
            return web.json_response({"error": "Unauthorized"}, status=401)
        return web.json_response(
            {
                "device_count": len(self.db.list_devices()),
                "active_count": len(self.server.active_sessions) if self.server else 0,
            }
        )

    async def handle_create_pair(self, request: web.Request) -> web.Response:
        if self._current_user(request) is None:
            raise web.HTTPFound("/login")
        token = self.db.create_pairing_token(ttl_seconds=300)
        return await self.handle_dashboard(
            request,
            pair_code=token.code,
            pair_expires=token.expires_at,
        )

    async def handle_panel_rename(self, request: web.Request) -> web.Response:
        if self._current_user(request) is None:
            raise web.HTTPFound("/login")
        device_id = request.match_info["device_id"]
        form = await request.post()
        self.db.rename_device(device_id, str(form.get("custom_name", "")))
        raise web.HTTPFound("/")

    async def handle_panel_reset(self, request: web.Request) -> web.Response:
        if self._current_user(request) is None:
            raise web.HTTPFound("/login")
        device_id = request.match_info["device_id"]
        new_key = self.db.reset_device_key(device_id)
        if new_key is None:
            raise web.HTTPFound("/")
        msg = (
            f"New one-time API key for <span class='mono'>{html.escape(device_id)}</span> "
            f"(shown once): <span class='mono'><b>{html.escape(new_key)}</b></span>"
        )
        return await self.handle_dashboard(request, banner_msg=msg)

    async def handle_panel_revoke(self, request: web.Request) -> web.Response:
        if self._current_user(request) is None:
            raise web.HTTPFound("/login")
        device_id = request.match_info["device_id"]
        form = await request.post()
        revoked = str(form.get("revoked", "1")) == "1"
        self.db.set_device_revoked(device_id, revoked)
        raise web.HTTPFound("/")

    async def handle_panel_delete(self, request: web.Request) -> web.Response:
        if self._current_user(request) is None:
            raise web.HTTPFound("/login")
        device_id = request.match_info["device_id"]
        self.db.delete_device(device_id)
        raise web.HTTPFound("/")

    async def handle_session_pause(self, request: web.Request) -> web.Response:
        if self._current_user(request) is None:
            raise web.HTTPFound("/login")
        if self.server:
            await self.server.control_session(request.match_info["device_id"], "pause")
        raise web.HTTPFound("/")

    async def handle_session_resume(self, request: web.Request) -> web.Response:
        if self._current_user(request) is None:
            raise web.HTTPFound("/login")
        if self.server:
            await self.server.control_session(request.match_info["device_id"], "resume")
        raise web.HTTPFound("/")

    async def handle_session_force_stop(self, request: web.Request) -> web.Response:
        if self._current_user(request) is None:
            raise web.HTTPFound("/login")
        if self.server:
            await self.server.control_session(request.match_info["device_id"], "force_stop")
        raise web.HTTPFound("/")

    def _resolve_recording(self, rel_path: str, device_id: str | None = None) -> Path | None:
        root = self.config.storage.recordings_dir.resolve()
        scope_root = (root / sanitize_device_id(device_id)).resolve() if device_id else root
        target = (root / rel_path).resolve()
        if not target.is_relative_to(scope_root) or not target.is_file():
            return None
        return target

    async def handle_get_recording(self, request: web.Request) -> web.StreamResponse:
        if self._current_user(request) is None:
            raise web.HTTPUnauthorized()
        target = self._resolve_recording(request.match_info["rel_path"])
        if target is None:
            raise web.HTTPNotFound()
        return web.FileResponse(target, headers={"Content-Type": "audio/ogg"})

    async def handle_panel_describe_recording(self, request: web.Request) -> web.Response:
        if self._current_user(request) is None:
            raise web.HTTPFound("/login")
        form = await request.post()
        rel_path = str(form.get("rel_path", ""))
        description = str(form.get("description", ""))
        if self._resolve_recording(rel_path) is not None:
            self.db.set_recording_description(rel_path, description)
        raise web.HTTPFound("/")

    async def handle_panel_delete_recording(self, request: web.Request) -> web.Response:
        if self._current_user(request) is None:
            raise web.HTTPFound("/login")
        form = await request.post()
        rel_path = str(form.get("rel_path", ""))
        target = self._resolve_recording(rel_path)
        if target is not None:
            target.unlink(missing_ok=True)
            self.db.delete_recording_meta(rel_path)
        raise web.HTTPFound("/")

    async def handle_panel_change_password(self, request: web.Request) -> web.Response:
        if self._current_user(request) is None:
            raise web.HTTPFound("/login")
        form = await request.post()
        old_pw = str(form.get("old_password", ""))
        new_pw = str(form.get("new_password", ""))
        confirm_pw = str(form.get("confirm_password", ""))

        if not self._verify_admin_password(old_pw):
            return await self.handle_dashboard(
                request,
                banner_msg='<span style="color:var(--danger)">Current password is incorrect.</span>',
            )
        if len(new_pw) < 8 or new_pw != confirm_pw:
            return await self.handle_dashboard(
                request,
                banner_msg='<span style="color:var(--danger)">New passwords must match and be at least 8 characters.</span>',
            )
        self.db.set_setting("admin_password_hash", hash_password(new_pw))
        return await self.handle_dashboard(request, banner_msg="Admin password updated.")

    async def handle_device_login_page(self, request: web.Request) -> web.Response:
        if not self.config.panel.enabled:
            raise web.HTTPNotFound()
        err = request.query.get("err", "")
        err_html = f'<p style="color:var(--danger)">{html.escape(err)}</p>' if err else ""
        body = f"""
        <header>
          <h1>BlackboxMic Device Portal</h1>
          <button class="btn btn-secondary btn-sm" type="button" onclick="toggleTheme()">Theme</button>
        </header>
        <div class="card" style="max-width:440px;margin:40px auto">
          <h2>Sign In With Device Credentials</h2>
          {err_html}
          <form method="post" action="/device/login">
            <div style="margin-bottom:12px">
              <label class="muted">Device ID</label><br>
              <input type="text" name="device_id" required style="width:100%">
            </div>
            <div style="margin-bottom:16px">
              <label class="muted">API Key / Token</label><br>
              <input type="password" name="api_key" required style="width:100%">
            </div>
            <button class="btn" type="submit" style="width:100%">View My Recordings</button>
          </form>
          <p class="muted" style="margin-top:14px;text-align:center">
            Admin? <a href="/login" style="color:var(--accent)">Admin Sign In</a>
          </p>
        </div>
        """
        return web.Response(text=_base_html("BlackboxMic - Device Portal", body), content_type="text/html")

    async def handle_device_login_post(self, request: web.Request) -> web.Response:
        if not self.config.panel.enabled:
            raise web.HTTPNotFound()
        form = await request.post()
        raw_device_id = str(form.get("device_id", ""))
        api_key = str(form.get("api_key", ""))
        try:
            device_id = sanitize_device_id(raw_device_id)
        except ValueError:
            raise web.HTTPFound("/device/login?err=Invalid+device+ID")

        static_tok = self.config.auth.devices.get(device_id)
        ok = self.db.verify_device_key(device_id, api_key) is not None or (
            bool(static_tok) and bool(api_key) and hmac.compare_digest(static_tok, api_key)
        )
        if not ok:
            raise web.HTTPFound("/device/login?err=Invalid+device+credentials")

        resp = web.HTTPFound("/device")
        resp.set_cookie(
            _DEVICE_COOKIE_NAME,
            _sign_session(f"dev|{device_id}", self.config.panel.session_secret),
            httponly=True,
            samesite="Lax",
            max_age=_SESSION_TTL_SECONDS,
        )
        raise resp

    async def handle_device_logout(self, request: web.Request) -> web.Response:
        resp = web.HTTPFound("/device/login")
        resp.del_cookie(_DEVICE_COOKIE_NAME)
        raise resp

    async def handle_device_portal(self, request: web.Request) -> web.Response:
        device_id = self._current_device(request)
        if device_id is None:
            raise web.HTTPFound("/device/login")

        dev_obj = self.db.get_device(device_id)
        label = dev_obj.custom_name if dev_obj else device_id
        rec_items = self._recent_recordings(limit=50, device_id=device_id)
        descriptions = self.db.get_recording_descriptions([rel for rel, _ in rec_items])

        rec_rows = []
        for rel, size in rec_items:
            url_path = "/device/recordings/" + quote(rel, safe="/")
            desc = descriptions.get(rel, "")
            rec_rows.append(
                f"""
                <tr>
                  <td class="mono">{html.escape(rel)}</td>
                  <td class="mono">{max(1, size // 1024)} KB</td>
                  <td>
                    <form method="post" action="/device/recordings/describe" class="row">
                      <input type="hidden" name="rel_path" value="{html.escape(rel)}">
                      <input type="text" name="description" value="{html.escape(desc)}" placeholder="Add description..." style="width:160px">
                      <button class="btn btn-secondary btn-sm" type="submit">Save</button>
                    </form>
                  </td>
                  <td><audio controls preload="none" src="{html.escape(url_path)}"></audio></td>
                  <td>
                    <div class="row">
                      <a class="btn btn-secondary btn-sm" href="{html.escape(url_path)}" download>Download</a>
                      <form method="post" action="/device/recordings/delete">
                        <input type="hidden" name="rel_path" value="{html.escape(rel)}">
                        <button class="btn btn-danger btn-sm" type="submit">Delete</button>
                      </form>
                    </div>
                  </td>
                </tr>
                """
            )
        rec_html = (
            "<table><thead><tr><th>Recording Path</th><th>Size</th><th>Description</th><th>Listen</th><th>Actions</th></tr></thead><tbody>"
            + "".join(rec_rows)
            + "</tbody></table>"
            if rec_rows
            else '<p class="muted">No recordings for this device yet.</p>'
        )

        body = f"""
        <header>
          <div>
            <h1>{html.escape(label)}</h1>
            <div class="muted mono">Device ID: {html.escape(device_id)}</div>
          </div>
          <div class="row">
            <a class="btn btn-secondary" href="/device">Refresh</a>
            <button class="btn btn-secondary" type="button" onclick="toggleTheme()">Theme</button>
            <form method="post" action="/device/logout">
              <button class="btn btn-secondary" type="submit">Logout</button>
            </form>
          </div>
        </header>
        <div class="card">
          <h2>My Recordings</h2>
          {rec_html}
        </div>
        """
        return web.Response(text=_base_html("BlackboxMic - My Recordings", body), content_type="text/html")

    async def handle_device_get_recording(self, request: web.Request) -> web.StreamResponse:
        device_id = self._current_device(request)
        if device_id is None:
            raise web.HTTPUnauthorized()
        target = self._resolve_recording(request.match_info["rel_path"], device_id=device_id)
        if target is None:
            raise web.HTTPNotFound()
        return web.FileResponse(target, headers={"Content-Type": "audio/ogg"})

    async def handle_device_describe_recording(self, request: web.Request) -> web.Response:
        device_id = self._current_device(request)
        if device_id is None:
            raise web.HTTPFound("/device/login")
        form = await request.post()
        rel_path = str(form.get("rel_path", ""))
        description = str(form.get("description", ""))
        if self._resolve_recording(rel_path, device_id=device_id) is not None:
            self.db.set_recording_description(rel_path, description)
        raise web.HTTPFound("/device")

    async def handle_device_delete_recording(self, request: web.Request) -> web.Response:
        device_id = self._current_device(request)
        if device_id is None:
            raise web.HTTPFound("/device/login")
        form = await request.post()
        rel_path = str(form.get("rel_path", ""))
        target = self._resolve_recording(rel_path, device_id=device_id)
        if target is not None:
            target.unlink(missing_ok=True)
            self.db.delete_recording_meta(rel_path)
        raise web.HTTPFound("/device")

    async def handle_api_pair(self, request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)

        code = str(data.get("code", "")).strip()
        public_key = str(data.get("public_key", "")).strip()
        model = str(data.get("model", "Unknown")).strip()
        os_version = str(data.get("os_version", "Android")).strip()
        custom_name = data.get("custom_name")

        if not code or not public_key:
            return web.json_response({"error": "code and public_key are required"}, status=400)

        if not self.db.consume_pairing_token(code):
            return web.json_response({"error": "Invalid or expired pairing code"}, status=403)

        try:
            device_id, api_key = self.db.register_device(
                model=model,
                os_version=os_version,
                public_key_b64=public_key,
                custom_name=str(custom_name) if custom_name else None,
            )
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)

        return web.json_response(
            {"device_id": device_id, "api_key": api_key},
            status=201,
        )

    async def handle_api_device_rename(self, request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)

        device_id = str(data.get("device_id", "")).strip()
        api_key = str(data.get("api_key", "")).strip()
        custom_name = str(data.get("custom_name", "")).strip()

        if self.db.verify_device_key(device_id, api_key) is None:
            return web.json_response({"error": "Unauthorized"}, status=401)
        if not self.db.rename_device(device_id, custom_name):
            return web.json_response({"error": "Invalid custom_name"}, status=400)

        return web.json_response({"ok": True, "custom_name": custom_name})

    async def handle_api_update_latest(self, request: web.Request) -> web.Response:
        manifest_path = self.config.storage.updates_dir / "latest.json"
        if not manifest_path.is_file():
            return web.json_response({"error": "No update manifest available"}, status=404)
        return web.Response(text=manifest_path.read_text("utf-8"), content_type="application/json")

    async def handle_api_update_apk(self, request: web.Request) -> web.StreamResponse:
        apk_path = self.config.storage.updates_dir / "blackboxmic.apk"
        if not apk_path.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(
            apk_path,
            headers={
                "Content-Type": "application/vnd.android.package-archive",
                "Content-Disposition": 'attachment; filename="blackboxmic.apk"',
            },
        )
