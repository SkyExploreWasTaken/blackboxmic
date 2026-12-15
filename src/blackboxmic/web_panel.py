"""Catppuccin Latte/Macchiato web management panel, live controls, and update API."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
import html
import importlib.metadata
import io
import json
from pathlib import Path
import platform
import secrets
import shutil
import sqlite3
import time
from typing import TYPE_CHECKING
from urllib.parse import quote

from aiohttp import web
import qrcode
import qrcode.image.svg

from blackboxmic import __version__
from blackboxmic.config import AppConfig
from blackboxmic.crypto_io import decrypt_recording_bytes, is_encrypted_file, parse_master_key
from blackboxmic.db import Database, hash_password, verify_password_hash
from blackboxmic.storage import sanitize_device_id
from blackboxmic.version_compat import COMPAT_KEY

if TYPE_CHECKING:
    from blackboxmic.server import BlackboxServer

_COOKIE_NAME = "blackboxmic_session"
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


_FAVICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
  <rect width="64" height="64" rx="14" fill="#1e2030"/>
  <rect x="24" y="12" width="16" height="26" rx="8" fill="#b7bdf8"/>
  <path d="M16 32a16 16 0 0 0 32 0" fill="none" stroke="#b7bdf8" stroke-width="4.5" stroke-linecap="round"/>
  <line x1="32" y1="48" x2="32" y2="54" stroke="#b7bdf8" stroke-width="4.5" stroke-linecap="round"/>
  <line x1="23" y1="54" x2="41" y2="54" stroke="#b7bdf8" stroke-width="4.5" stroke-linecap="round"/>
</svg>"""


_PANEL_CSS = """
  :root {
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
    --border: rgba(255, 255, 255, 0.55);
    --glass: rgba(239, 241, 245, 0.58);
    --glass-input: rgba(255, 255, 255, 0.55);
    --glass-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.72), 0 12px 32px rgba(76, 79, 105, 0.10);
    --glow-1: rgba(114, 135, 253, 0.24);
    --glow-2: rgba(136, 57, 239, 0.14);
    --bg-tint: transparent;
    --bg-image: none;
    --font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "SF Pro Display", system-ui, sans-serif;
  }
  @media (prefers-color-scheme: dark) {
    :root:not([data-theme="latte"]) {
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
      --border: rgba(255, 255, 255, 0.14);
      --glass: rgba(30, 32, 48, 0.56);
      --glass-input: rgba(36, 39, 58, 0.62);
      --glass-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.16), 0 16px 40px rgba(0, 0, 0, 0.36);
      --glow-1: rgba(183, 189, 248, 0.20);
      --glow-2: rgba(138, 173, 244, 0.15);
    }
  }
  :root[data-theme="macchiato"] {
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
    --border: rgba(255, 255, 255, 0.14);
    --glass: rgba(30, 32, 48, 0.56);
    --glass-input: rgba(36, 39, 58, 0.62);
    --glass-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.16), 0 16px 40px rgba(0, 0, 0, 0.36);
    --glow-1: rgba(183, 189, 248, 0.20);
    --glow-2: rgba(138, 173, 244, 0.15);
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    min-height: 100vh;
    font-family: var(--font-family);
    background-color: var(--bg);
    background-image:
      linear-gradient(var(--bg-tint), var(--bg-tint)),
      radial-gradient(60% 50% at 12% 8%, var(--glow-1), transparent 70%),
      radial-gradient(55% 45% at 88% 14%, var(--glow-2), transparent 70%),
      var(--bg-image);
    background-size: cover;
    background-position: center;
    background-attachment: fixed;
    color: var(--text);
    line-height: 1.5;
    -webkit-font-smoothing: antialiased;
  }
  .container { width: 100%; max-width: min(1600px, 94vw); margin: 0 auto; padding: 20px 24px 40px; }
  header {
    position: sticky; top: 12px; z-index: 10;
    display: flex; align-items: center; justify-content: space-between;
    gap: 12px; margin-bottom: 22px; flex-wrap: wrap;
    padding: 14px 20px;
    background: var(--glass);
    backdrop-filter: blur(14px) saturate(160%);
    -webkit-backdrop-filter: blur(14px) saturate(160%);
    border: 1px solid var(--border);
    border-radius: 22px;
    box-shadow: var(--glass-shadow);
  }
  h1, h2, h3 { margin: 0 0 10px; letter-spacing: -0.02em; font-weight: 700; }
  h1 { font-size: 22px; }
  h2 { font-size: 17px; }
  .card {
    background: var(--glass);
    backdrop-filter: blur(20px) saturate(180%);
    -webkit-backdrop-filter: blur(20px) saturate(180%);
    border: 1px solid var(--border);
    border-radius: 22px;
    padding: 20px;
    margin-bottom: 18px;
    box-shadow: var(--glass-shadow);
    overflow-x: auto;
  }
  .btn {
    display: inline-flex; align-items: center; justify-content: center;
    padding: 8px 16px; border-radius: 999px; border: 1px solid rgba(255, 255, 255, 0.25);
    background: var(--accent); color: var(--accent-fg);
    font-weight: 600; cursor: pointer; text-decoration: none; font-size: 13px;
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.35), 0 4px 12px rgba(0, 0, 0, 0.10);
    transition: transform 0.14s ease, filter 0.14s ease;
  }
  .btn:hover { filter: brightness(1.06); transform: translateY(-1px); }
  .btn:active { transform: scale(0.97); }
  .btn-secondary {
    background: var(--glass-input); color: var(--text); border-color: var(--border);
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.22);
  }
  .btn-danger { background: var(--danger); color: var(--accent-fg); }
  .btn-sm { padding: 5px 12px; font-size: 12px; }
  input[type=text], input[type=password] {
    padding: 8px 12px; border-radius: 12px; border: 1px solid var(--border);
    background: var(--glass-input); color: var(--text); font-size: 14px;
    outline: none; transition: border-color 0.15s ease, box-shadow 0.15s ease;
  }
  input[type=text]:focus, input[type=password]:focus {
    border-color: var(--accent);
    box-shadow: 0 0 0 3px color-mix(in srgb, var(--accent) 26%, transparent);
  }
  table { width: 100%; border-collapse: collapse; font-size: 14px; }
  th, td { text-align: left; padding: 11px 10px; border-bottom: 1px solid color-mix(in srgb, var(--border) 60%, transparent); vertical-align: middle; }
  th { color: var(--subtext); font-weight: 600; font-size: 12px; text-transform: uppercase; letter-spacing: 0.04em; }
  tr:last-child td { border-bottom: none; }
  .badge {
    display: inline-block; padding: 3px 10px; border-radius: 999px; font-size: 12px; font-weight: 600;
    backdrop-filter: blur(8px);
  }
  .badge-ok { background: color-mix(in srgb, var(--ok) 20%, transparent); color: var(--ok); }
  .badge-warn { background: color-mix(in srgb, var(--warn) 20%, transparent); color: var(--warn); }
  .badge-danger { background: color-mix(in srgb, var(--danger) 20%, transparent); color: var(--danger); }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
  .muted { color: var(--subtext); font-size: 13px; }
  .row { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
  .qr-box { background: #ffffff; padding: 14px; border-radius: 16px; display: inline-block; box-shadow: 0 6px 20px rgba(0, 0, 0, 0.10); }
  .banner {
    border: 1px solid color-mix(in srgb, var(--accent) 45%, var(--border));
    background: color-mix(in srgb, var(--accent) 16%, var(--glass));
    backdrop-filter: blur(18px);
    border-radius: 16px; padding: 12px 16px; margin-bottom: 16px;
  }
  audio { height: 32px; max-width: 280px; }
  .tr-details summary {
    cursor: pointer; color: var(--accent); font-size: 13px; font-weight: 600;
  }
  .tr-preview {
    color: var(--subtext); font-size: 13px; max-width: 260px;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .tr-full {
    margin-top: 6px; padding: 8px 10px; max-width: 360px; max-height: 220px;
    overflow-y: auto; background: var(--bg); border: 1px solid var(--border);
    border-radius: 8px; font-size: 13px; white-space: pre-wrap; line-height: 1.45;
  }
  .btn-active {
    background: var(--accent); color: var(--accent-fg); border-color: rgba(255, 255, 255, 0.35);
  }
  #bbmMain { transition: opacity 0.12s ease; }
  #bbmMain.loading { opacity: 0.65; }
"""


def _sanitize_css_url(raw: str) -> str:
    val = raw.strip()
    if not val:
        return ""
    if not (val.startswith("https://") or val.startswith("http://") or val.startswith("/")):
        return ""
    if any(ch in val for ch in ('"', "'", "(", ")", ";", "<", ">", "\\", "\n", "\r")):
        return ""
    return val


def _sanitize_font_family(raw: str) -> str:
    val = raw.strip()
    for ch in (";", "{", "}", "<", ">", "\n", "\r"):
        val = val.replace(ch, "")
    return val.strip()


def _base_html(
    title: str,
    body: str,
    *,
    bg_landscape: str = "",
    bg_portrait: str = "",
    font_css_url: str = "",
    font_family: str = "",
) -> str:
    bg_l = _sanitize_css_url(bg_landscape)
    bg_p = _sanitize_css_url(bg_portrait)
    f_url = _sanitize_css_url(font_css_url)
    f_fam = _sanitize_font_family(font_family)
    font_link = (
        f'<link id="bbmCustomFont" rel="stylesheet" href="{html.escape(f_url)}">'
        if f_url
        else '<meta id="bbmCustomFont" name="bbm-font" content="">'
    )
    css_rules: list[str] = []
    if f_fam:
        css_rules.append(f":root {{ --font-family: {f_fam}, -apple-system, BlinkMacSystemFont, system-ui, sans-serif; }}")
    if bg_l or bg_p:
        css_rules.append(":root { --bg-tint: rgba(239, 241, 245, 0.30); }")
        css_rules.append(
            "@media (prefers-color-scheme: dark) { :root:not([data-theme='latte']) { --bg-tint: rgba(24, 26, 38, 0.44); } }"
        )
        css_rules.append(":root[data-theme='macchiato'] { --bg-tint: rgba(24, 26, 38, 0.44); }")
    if bg_l:
        css_rules.append(f':root {{ --bg-image: url("{bg_l}"); }}')
    if bg_p:
        css_rules.append(f'@media (orientation: portrait) {{ :root {{ --bg-image: url("{bg_p}"); }} }}')
    custom_style = f'<style id="bbmCustomTheme">{" ".join(css_rules)}</style>'

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<link rel="stylesheet" href="/panel/style.css?v=7">
{font_link}
{custom_style}
<title>{html.escape(title)}</title>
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
  function bbmApplyHtml(text) {{
    const doc = new DOMParser().parseFromString(text, 'text/html');
    const newHeader = doc.getElementById('bbmHeader');
    const newMain = doc.getElementById('bbmMain');
    if (!newMain) return false;
    const curHeader = document.getElementById('bbmHeader');
    const curMain = document.getElementById('bbmMain');
    if (curHeader && newHeader) curHeader.replaceWith(newHeader);
    if (curMain) curMain.replaceWith(newMain);
    const curFont = document.getElementById('bbmCustomFont');
    const newFont = doc.getElementById('bbmCustomFont');
    if (curFont && newFont && curFont.outerHTML !== newFont.outerHTML) curFont.replaceWith(newFont);
    const curTheme = document.getElementById('bbmCustomTheme');
    const newTheme = doc.getElementById('bbmCustomTheme');
    if (curTheme && newTheme && curTheme.textContent !== newTheme.textContent) curTheme.replaceWith(newTheme);
    document.title = doc.title;
    return true;
  }}
  let bbmNavCtrl = null;
  const bbmPrefetchCache = new Map();
  async function bbmSwap(url, fetchOpts, pushUrl) {{
    if (bbmNavCtrl) bbmNavCtrl.abort();
    bbmNavCtrl = new AbortController();
    const isGet = !fetchOpts || !fetchOpts.method || fetchOpts.method === 'GET';
    const cached = isGet ? bbmPrefetchCache.get(url) : null;
    let renderedStale = false;
    if (cached && (Date.now() - cached.ts) < 60000) {{
      renderedStale = bbmApplyHtml(cached.text);
      if (pushUrl) history.pushState({{}}, '', cached.url);
      if ((Date.now() - cached.ts) < 3000) return;
    }}
    const mainEl = document.getElementById('bbmMain');
    if (mainEl && !renderedStale) mainEl.classList.add('loading');
    try {{
      const resp = await fetch(
        url,
        Object.assign({{ credentials: 'same-origin', signal: bbmNavCtrl.signal }}, fetchOpts || {{}})
      );
      if (!resp.ok) {{ if (!renderedStale) window.location.href = url; return; }}
      const text = await resp.text();
      const finalUrl = resp.url || url;
      if (isGet) bbmPrefetchCache.set(url, {{ text: text, url: finalUrl, ts: Date.now() }});
      else bbmPrefetchCache.clear();
      if (!bbmApplyHtml(text)) {{ window.location.href = finalUrl; return; }}
      if (pushUrl && !renderedStale) history.pushState({{}}, '', finalUrl);
    }} catch (err) {{
      if (err && err.name === 'AbortError') return;
      if (!renderedStale) window.location.href = url;
    }} finally {{
      const m = document.getElementById('bbmMain');
      if (m) m.classList.remove('loading');
    }}
  }}
  document.addEventListener('pointerenter', (e) => {{
    const a = e.target.closest && e.target.closest('a');
    if (!a || a.hasAttribute('download') || a.target === '_blank') return;
    const href = a.getAttribute('href');
    if (!href || !href.startsWith('/') || href.startsWith('/panel/recordings/')) return;
    const existing = bbmPrefetchCache.get(href);
    if (existing && (Date.now() - existing.ts) < 4000) return;
    fetch(href, {{ credentials: 'same-origin' }})
      .then((r) => r.ok ? r.text().then((t) => bbmPrefetchCache.set(href, {{ text: t, url: r.url || href, ts: Date.now() }})) : null)
      .catch(() => {{}});
  }}, true);
  document.addEventListener('click', (e) => {{
    const a = e.target.closest('a');
    if (!a || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    if (a.hasAttribute('download') || a.target === '_blank') return;
    const href = a.getAttribute('href');
    if (!href || !href.startsWith('/') || href.startsWith('/panel/recordings/')) return;
    e.preventDefault();
    bbmSwap(href, null, true);
  }});
  document.addEventListener('submit', (e) => {{
    const form = e.target;
    if (!(form instanceof HTMLFormElement)) return;
    const action = form.getAttribute('action') || window.location.pathname;
    if (action === '/login' || action === '/logout') return;
    e.preventDefault();
    const method = (form.method || 'GET').toUpperCase();
    const fd = new FormData(form);
    if (method === 'GET') {{
      const qs = new URLSearchParams(fd).toString();
      const target = qs ? action + '?' + qs : action;
      bbmSwap(target, null, true);
    }} else {{
      const body = new URLSearchParams(fd);
      bbmSwap(action, {{ method: 'POST', body: body }}, true);
    }}
  }});
  window.addEventListener('popstate', () => bbmSwap(window.location.href, null, false));
  setInterval(async () => {{
    const active = document.activeElement;
    if (active && (active.tagName === 'INPUT' || active.tagName === 'TEXTAREA')) return;
    if (Array.from(document.querySelectorAll('audio')).some((a) => !a.paused)) return;
    const path = window.location.pathname;
    if (path === '/panel/transcriber/logs') {{
      bbmSwap(window.location.href, null, false);
      return;
    }}
    if (path === '/' && (document.getElementById('trState') || document.getElementById('pairCard'))) {{
      try {{
        const r = await fetch('/panel/state', {{ credentials: 'same-origin' }});
        if (!r.ok) return;
        const s = await r.json();
        const badge = document.getElementById('trState');
        const q = document.getElementById('trQueue');
        if (q && s.transcriber) q.textContent = s.transcriber.queue_size;
        if (badge && s.transcriber && badge.textContent !== s.transcriber.state) {{
          bbmSwap(window.location.href, null, false);
        }}
        const pairCard = document.getElementById('pairCard');
        if (pairCard && pairCard.dataset.devices && Number(pairCard.dataset.devices) !== s.device_count) {{
          bbmSwap('/', null, true);
        }}
      }} catch (_) {{}}
    }}
  }}, 3500);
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
        self._session_secret = self._resolve_session_secret()

    def _render_html(self, title: str, body: str) -> str:
        return _base_html(
            title,
            body,
            bg_landscape=self.db.get_setting("ui_bg_landscape") or "",
            bg_portrait=self.db.get_setting("ui_bg_portrait") or "",
            font_css_url=self.db.get_setting("ui_font_css_url") or "",
            font_family=self.db.get_setting("ui_font_family") or "",
        )

    def _resolve_session_secret(self) -> str:
        if self.config.panel.session_secret:
            return self.config.panel.session_secret
        stored = self.db.get_setting("panel_session_secret")
        if stored:
            return stored
        generated = secrets.token_hex(32)
        self.db.set_setting("panel_session_secret", generated)
        return generated

    def _panel_header(self, active: str) -> str:
        def nav_cls(name: str) -> str:
            return "btn btn-sm" if active == name else "btn btn-secondary btn-sm"

        return f"""
        <header id="bbmHeader">
          <div>
            <h1><a href="/" style="color:inherit;text-decoration:none">BlackboxMic</a></h1>
            <div class="muted">Server v{html.escape(__version__)} ({html.escape(COMPAT_KEY)})</div>
          </div>
          <div class="row">
            <a class="{nav_cls('dashboard')}" href="/">Dashboard</a>
            <a class="{nav_cls('admin')}" href="/panel/admin">Admin</a>
            <a class="{nav_cls('logs')}" href="/panel/transcriber/logs">Logs</a>
            <a class="{nav_cls('about')}" href="/panel/about">About</a>
            <form method="post" action="/panel/pair">
              <button class="{nav_cls('pair')}" type="submit">Pair Device</button>
            </form>
            <button class="btn btn-secondary btn-sm" type="button" onclick="toggleTheme()">Theme</button>
            <form method="post" action="/logout">
              <button class="btn btn-secondary btn-sm" type="submit">Logout</button>
            </form>
          </div>
        </header>
        """

    def register_routes(self, app: web.Application) -> None:
        app.router.add_get("/favicon.svg", self.handle_favicon)
        app.router.add_get("/favicon.ico", self.handle_favicon)
        app.router.add_get("/panel/style.css", self.handle_style_css)
        app.router.add_get("/login", self.handle_login_page)
        app.router.add_post("/login", self.handle_login_post)
        app.router.add_post("/logout", self.handle_logout)
        app.router.add_get("/panel/pair", self.handle_create_pair)
        app.router.add_post("/panel/pair", self.handle_create_pair)
        app.router.add_get("/panel/state", self.handle_panel_state)
        app.router.add_get("/panel/admin", self.handle_admin_page)
        app.router.add_post("/panel/appearance", self.handle_panel_appearance)
        app.router.add_get("/panel/about", self.handle_about_page)
        app.router.add_post("/panel/transcription", self.handle_panel_transcription_settings)
        app.router.add_post("/panel/transcription/retranscribe-all", self.handle_panel_retranscribe_all)
        app.router.add_get("/panel/transcriber/logs", self.handle_transcriber_logs)
        app.router.add_post("/panel/devices/{device_id}/rename", self.handle_panel_rename)
        app.router.add_post("/panel/devices/{device_id}/reset", self.handle_panel_reset)
        app.router.add_post("/panel/devices/{device_id}/revoke", self.handle_panel_revoke)
        app.router.add_post("/panel/devices/{device_id}/delete", self.handle_panel_delete)
        app.router.add_post("/panel/sessions/{device_id}/pause", self.handle_session_pause)
        app.router.add_post("/panel/sessions/{device_id}/resume", self.handle_session_resume)
        app.router.add_post("/panel/sessions/{device_id}/force-stop", self.handle_session_force_stop)
        app.router.add_get("/panel/recording/{rel_path:.+}", self.handle_recording_detail)
        app.router.add_get("/panel/recordings/{rel_path:.+}", self.handle_get_recording)
        app.router.add_post("/panel/recordings/describe", self.handle_panel_describe_recording)
        app.router.add_post("/panel/recordings/delete", self.handle_panel_delete_recording)
        app.router.add_post("/panel/password", self.handle_panel_change_password)
        app.router.add_post("/api/pair", self.handle_api_pair)
        app.router.add_post("/api/device/rename", self.handle_api_device_rename)
        app.router.add_get("/api/device/recordings", self.handle_api_device_list_recordings)
        app.router.add_get("/api/device/recordings/{rel_path:.+}", self.handle_api_device_get_recording)
        app.router.add_post("/api/device/recordings/describe", self.handle_api_device_describe_recording)
        app.router.add_post("/api/device/recordings/delete", self.handle_api_device_delete_recording)
        app.router.add_get("/api/update/latest", self.handle_api_update_latest)
        app.router.add_get("/api/update/apk", self.handle_api_update_apk)

    def _current_user(self, request: web.Request) -> str | None:
        return _verify_session(
            request.cookies.get(_COOKIE_NAME),
            self._session_secret,
        )

    def _authenticate_device_headers(self, request: web.Request) -> str | None:
        raw_id = request.headers.get("X-Device-Id", "")
        auth = request.headers.get("Authorization", "")
        token = auth[7:].strip() if auth.startswith("Bearer ") else ""
        return self._verify_device_credentials(raw_id, token)

    def _verify_device_credentials(self, raw_device_id: str, api_key: str) -> str | None:
        try:
            device_id = sanitize_device_id(raw_device_id)
        except ValueError:
            return None
        if not api_key:
            return None
        if self.db.verify_device_key(device_id, api_key) is not None:
            return device_id
        static_tok = self.config.auth.devices.get(device_id)
        if static_tok and hmac.compare_digest(static_tok, api_key):
            return device_id
        return None

    def _verify_admin_password(self, password: str) -> bool:
        stored_hash = self.db.get_setting("admin_password_hash")
        if stored_hash:
            return verify_password_hash(password, stored_hash)
        expected_pw = self.config.panel.admin_password
        return bool(expected_pw) and hmac.compare_digest(password, expected_pw)

    async def handle_favicon(self, request: web.Request) -> web.Response:
        return web.Response(text=_FAVICON_SVG, content_type="image/svg+xml")

    async def handle_style_css(self, request: web.Request) -> web.Response:
        return web.Response(
            text=_PANEL_CSS,
            content_type="text/css",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    async def handle_login_page(self, request: web.Request) -> web.Response:
        if not self.config.panel.enabled:
            raise web.HTTPNotFound()
        err = request.query.get("err", "")
        err_html = f'<p style="color:var(--danger)">{html.escape(err)}</p>' if err else ""
        bg_landscape = self.db.get_setting("ui_bg_landscape") or ""
        bg_portrait = self.db.get_setting("ui_bg_portrait") or ""
        font_css_url = self.db.get_setting("ui_font_css_url") or ""
        font_family = self.db.get_setting("ui_font_family") or ""

        body = f"""
        <header>
          <div>
            <h1>BlackboxMic</h1>
            <div class="muted">Server v{html.escape(__version__)} ({html.escape(COMPAT_KEY)})</div>
          </div>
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
        </div>
        """
        return web.Response(text=self._render_html("BlackboxMic - Sign In", body), content_type="text/html")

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
                _sign_session(user, self._session_secret),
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
        active_nav: str = "dashboard",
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
            <div class="card" id="pairCard" data-devices="{len(devices)}">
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

        # Recent Recordings section with search, <audio> player, transcript, description, and delete
        search_q = request.query.get("q", "").strip()
        rec_items = self._recent_recordings(limit=100 if search_q else 20)
        if search_q:
            matched_paths = self.db.search_recording_paths(search_q)
            q_lower = search_q.lower()
            rec_items = [
                (rel, sz)
                for rel, sz in rec_items
                if rel in matched_paths or q_lower in rel.lower()
            ][:20]

        rel_list = [rel for rel, _ in rec_items]
        descriptions = self.db.get_recording_descriptions(rel_list)
        transcripts = self.db.get_transcripts(rel_list)
        rec_rows = []
        for rel, size in rec_items:
            url_path = "/panel/recordings/" + quote(rel, safe="/")
            detail_path = "/panel/recording/" + quote(rel, safe="/")
            desc = descriptions.get(rel, "")
            tr = transcripts.get(rel)
            if tr is None:
                tr_html = f'<a href="{html.escape(detail_path)}" class="muted">Not transcribed</a>'
            elif tr.status in ("queued", "running"):
                tr_html = f'<a href="{html.escape(detail_path)}" style="text-decoration:none"><span class="badge badge-warn">{html.escape(tr.status)}</span></a>'
            elif tr.status == "error":
                err_short = tr.error[:70].rstrip() + "…" if len(tr.error) > 70 else tr.error
                tr_html = (
                    f'<a href="{html.escape(detail_path)}" style="text-decoration:none;color:inherit" title="{html.escape(tr.error)}">'
                    f'<span class="badge badge-danger">error</span>'
                    f'<div class="tr-preview">{html.escape(err_short)}</div>'
                    f'</a>'
                )
            else:
                lang_badge = (
                    f'<span class="badge badge-ok">{html.escape(tr.language)}</span> '
                    if tr.language
                    else ""
                )
                snippet = tr.text or "(no speech detected)"
                preview = snippet[:80].rstrip() + "…" if len(snippet) > 80 else snippet
                tr_html = (
                    f'<a href="{html.escape(detail_path)}" style="text-decoration:none;color:inherit">'
                    f'{lang_badge}<div class="tr-preview">{html.escape(preview)}</div>'
                    f'</a>'
                )

            rec_rows.append(
                f"""
                <tr>
                  <td class="mono"><a href="{html.escape(detail_path)}" style="color:var(--accent);text-decoration:none">{html.escape(rel)}</a><br><span class="muted">{max(1, size // 1024)} KB</span></td>
                  <td>
                    <form method="post" action="/panel/recordings/describe" class="row">
                      <input type="hidden" name="rel_path" value="{html.escape(rel)}">
                      <input type="text" name="description" value="{html.escape(desc)}" placeholder="Add description..." style="width:140px">
                      <button class="btn btn-secondary btn-sm" type="submit">Save</button>
                    </form>
                  </td>
                  <td>{tr_html}</td>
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

        search_form = f"""
        <form method="get" action="/" class="row" style="margin-bottom:12px">
          <input type="text" name="q" value="{html.escape(search_q)}" placeholder="Search transcripts, descriptions, or paths..." style="flex:1;min-width:220px">
          <button class="btn btn-secondary" type="submit">Search</button>
          {('<a class="btn btn-secondary" href="/">Clear</a>' if search_q else '')}
        </form>
        """
        rec_html = search_form + (
            "<table><thead><tr><th>Recording</th><th>Description</th><th>Transcript</th><th>Listen</th><th>Actions</th></tr></thead><tbody>"
            + "".join(rec_rows)
            + "</tbody></table>"
            if rec_rows
            else '<p class="muted">No matching recordings.</p>'
        )

        # Transcription Worker status card
        tr_status = self.server.transcriber.get_status() if self.server else {"enabled": False, "state": "disabled"}
        tr_state = str(tr_status.get("state", "disabled"))
        tr_badge_cls = {
            "idle": "badge-ok",
            "transcribing": "badge-warn",
            "loading_model": "badge-warn",
            "rate_limited": "badge-warn",
        }.get(tr_state, "badge-danger")
        if tr_status.get("enabled"):
            cur_job = (
                f" | Current: <span class='mono'>{html.escape(str(tr_status['current_file']))}</span> "
                f"({html.escape(str(tr_status.get('current_language', 'auto')))}, {tr_status.get('elapsed_seconds', 0)}s)"
                if tr_status.get("current_file")
                else ""
            )
            last_done = (
                f"<div class='muted' style='margin-top:6px'>Last: <span class='mono'>{html.escape(str(tr_status['last_summary']))}</span></div>"
                if tr_status.get("last_summary")
                else ""
            )
            tr_card_html = f"""
            <div class="card" id="transcriberCard">
              <div class="row" style="justify-content:space-between">
                <h2 style="margin:0">Transcription Worker</h2>
                <div class="row">
                  <a class="btn btn-secondary btn-sm" href="/panel/transcriber/logs">View Logs</a>
                  <span class="badge {tr_badge_cls}" id="trState">{html.escape(tr_state)}</span>
                </div>
              </div>
              <div class="muted" style="margin-top:8px" id="trDetails">
                Model: <span class="mono">{html.escape(str(tr_status['model_size']))}</span>
                ({html.escape(str(tr_status['device']))} / {html.escape(str(tr_status['compute_type']))},
                loaded: {'yes' if tr_status.get('model_loaded') else 'no'})
                | Queued: <b id="trQueue">{tr_status.get('queue_size', 0)}</b>
                | Done: <b id="trDone">{tr_status.get('completed_count', 0)}</b>
                | Failed: <b id="trFail">{tr_status.get('failed_count', 0)}</b>{cur_job}
              </div>
              {last_done}
            </div>
            """
        else:
            tr_card_html = '<div class="card"><h2>Transcription Worker</h2><p class="muted">Disabled in config.toml.</p></div>'

        bg_landscape = self.db.get_setting("ui_bg_landscape") or ""
        bg_portrait = self.db.get_setting("ui_bg_portrait") or ""
        font_css_url = self.db.get_setting("ui_font_css_url") or ""
        font_family = self.db.get_setting("ui_font_family") or ""

        body = f"""
        {self._panel_header(active_nav)}
        <main id="bbmMain">
        {banner_html}
        {pair_html}
        <div class="card">
          <h2>Live Recordings</h2>
          {live_html}
        </div>
        {tr_card_html}
        <div class="card">
          <h2>Enrolled Devices</h2>
          {devices_table}
        </div>
        <div class="card">
          <h2>Recent Recordings</h2>
          {rec_html}
        </div>
        </main>
        """
        return web.Response(text=self._render_html("BlackboxMic Panel", body), content_type="text/html")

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
                "transcriber": self.server.transcriber.get_status() if self.server else None,
            }
        )

    async def handle_transcriber_logs(self, request: web.Request) -> web.Response:
        if self._current_user(request) is None:
            raise web.HTTPFound("/login")
        status = (
            self.server.transcriber.get_status()
            if self.server
            else {"enabled": False, "state": "disabled"}
        )
        lines = self.server.transcriber.get_logs() if self.server else []
        logs_text = "\n".join(lines) if lines else "(no transcription logs yet)"
        state = str(status.get("state", "disabled"))
        cur = (
            f" · Current: <span class='mono'>{html.escape(str(status['current_file']))}</span> ({status.get('elapsed_seconds', 0)}s)"
            if status.get("current_file")
            else ""
        )
        bg_landscape = self.db.get_setting("ui_bg_landscape") or ""
        bg_portrait = self.db.get_setting("ui_bg_portrait") or ""
        font_css_url = self.db.get_setting("ui_font_css_url") or ""
        font_family = self.db.get_setting("ui_font_family") or ""

        body = f"""
        {self._panel_header('logs')}
        <main id="bbmMain">
        <div class="card">
          <div class="row" style="justify-content:space-between;margin-bottom:10px">
            <h2 style="margin:0">Transcription Worker Logs</h2>
            <div class="muted">State: <b>{html.escape(state)}</b> · Queued: <b>{status.get('queue_size', 0)}</b>{cur}</div>
          </div>
          <pre class="mono" style="margin:0;white-space:pre-wrap;font-size:13px;line-height:1.45;max-height:68vh;overflow-y:auto">{html.escape(logs_text)}</pre>
        </div>
        </main>
        """
        return web.Response(
            text=self._render_html("BlackboxMic - Transcription Logs", body),
            content_type="text/html",
        )

    async def handle_create_pair(self, request: web.Request) -> web.Response:
        if self._current_user(request) is None:
            raise web.HTTPFound("/login")
        token = self.db.create_pairing_token(ttl_seconds=300)
        return await self.handle_dashboard(
            request,
            pair_code=token.code,
            pair_expires=token.expires_at,
            active_nav="pair",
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

    async def handle_recording_detail(self, request: web.Request) -> web.Response:
        if self._current_user(request) is None:
            raise web.HTTPFound("/login")
        rel_path = request.match_info["rel_path"]
        target = self._resolve_recording(rel_path)
        if target is None:
            raise web.HTTPNotFound()

        stat = target.stat()
        size_kb = max(1, stat.st_size // 1024)
        mtime = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        device_id = rel_path.split("/", 1)[0]
        dev_obj = self.db.get_device(device_id)
        dev_label = f"{dev_obj.custom_name} ({device_id})" if dev_obj else device_id

        desc = self.db.get_recording_descriptions([rel_path]).get(rel_path, "")
        tr = self.db.get_transcripts([rel_path]).get(rel_path)
        url_path = "/panel/recordings/" + quote(rel_path, safe="/")
        detail_path = "/panel/recording/" + quote(rel_path, safe="/")

        if tr is None:
            tr_status_html = '<span class="muted">Not transcribed yet.</span>'
            tr_body_html = ""
        elif tr.status in ("queued", "running"):
            tr_status_html = f'<span class="badge badge-warn">{html.escape(tr.status)}</span>'
            tr_body_html = '<p class="muted">Transcription in progress…</p>'
        elif tr.status == "error":
            tr_status_html = f'<span class="badge badge-danger">error</span> <span class="muted">{html.escape(tr.error)}</span>'
            tr_body_html = ""
        else:
            lang_badge = (
                f'<span class="badge badge-ok">{html.escape(tr.language)}</span>'
                if tr.language
                else ""
            )
            tr_status_html = f"{lang_badge} <span class='muted'>Updated {html.escape(tr.updated_at[:19])} UTC</span>"
            content = tr.text or "(no speech detected)"
            tr_body_html = (
                f'<div style="margin-top:12px;padding:14px;background:var(--bg);border:1px solid var(--border);'
                f'border-radius:10px;white-space:pre-wrap;line-height:1.6;font-size:15px">{html.escape(content)}</div>'
            )

        bg_landscape = self.db.get_setting("ui_bg_landscape") or ""
        bg_portrait = self.db.get_setting("ui_bg_portrait") or ""
        font_css_url = self.db.get_setting("ui_font_css_url") or ""
        font_family = self.db.get_setting("ui_font_family") or ""

        body = f"""
        {self._panel_header('recording')}
        <main id="bbmMain">
        <div class="card">
          <h2>Recording Details</h2>
          <div class="muted mono" style="margin-bottom:8px">{html.escape(rel_path)}</div>
          <p class="muted">Device: <b>{html.escape(dev_label)}</b> · Size: <span class="mono">{size_kb} KB</span> · Modified: <span class="mono">{html.escape(mtime)}</span></p>
          <div class="row" style="margin:12px 0">
            <audio controls src="{html.escape(url_path)}" style="max-width:420px;width:100%"></audio>
            <a class="btn btn-secondary btn-sm" href="{html.escape(url_path)}" download>Download</a>
            <form method="post" action="/panel/recordings/delete">
              <input type="hidden" name="rel_path" value="{html.escape(rel_path)}">
              <button class="btn btn-danger btn-sm" type="submit">Delete</button>
            </form>
          </div>
          <form method="post" action="/panel/recordings/describe" class="row" style="margin-top:12px">
            <input type="hidden" name="rel_path" value="{html.escape(rel_path)}">
            <input type="hidden" name="next" value="{html.escape(detail_path)}">
            <input type="text" name="description" value="{html.escape(desc)}" placeholder="Add description..." style="flex:1;min-width:220px">
            <button class="btn btn-sm" type="submit">Save Description</button>
          </form>
        </div>

        <div class="card">
          <h2 style="margin-bottom:8px">Transcript</h2>
          <div>{tr_status_html}</div>
          {tr_body_html}
        </div>
        </main>
        """
        return web.Response(text=self._render_html(f"Recording - {rel_path}", body), content_type="text/html")

    def _serve_recording_file(self, target: Path) -> web.StreamResponse:
        if is_encrypted_file(target):
            master_key = parse_master_key(self.config.storage.encryption_key)
            if master_key is None:
                raise web.HTTPInternalServerError(text="Encryption key not configured")
            plaintext = decrypt_recording_bytes(target, master_key)
            return web.Response(
                body=plaintext,
                content_type="audio/ogg",
                headers={"Accept-Ranges": "none"},
            )
        return web.FileResponse(target, headers={"Content-Type": "audio/ogg"})

    async def handle_get_recording(self, request: web.Request) -> web.StreamResponse:
        if self._current_user(request) is None:
            raise web.HTTPUnauthorized()
        target = self._resolve_recording(request.match_info["rel_path"])
        if target is None:
            raise web.HTTPNotFound()
        return self._serve_recording_file(target)

    async def handle_panel_describe_recording(self, request: web.Request) -> web.Response:
        if self._current_user(request) is None:
            raise web.HTTPFound("/login")
        form = await request.post()
        rel_path = str(form.get("rel_path", ""))
        description = str(form.get("description", ""))
        next_url = str(form.get("next", "/"))
        if not next_url.startswith("/"):
            next_url = "/"
        if self._resolve_recording(rel_path) is not None:
            self.db.set_recording_description(rel_path, description)
        raise web.HTTPFound(next_url)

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

    async def handle_admin_page(
        self,
        request: web.Request,
        *,
        banner_msg: str | None = None,
    ) -> web.Response:
        if self._current_user(request) is None:
            raise web.HTTPFound("/login")

        banner_html = f'<div class="banner">{banner_msg}</div>' if banner_msg else ""
        enabled_providers = set(
            self.server.transcriber.get_enabled_providers()
            if self.server
            else ["local"]
        )
        local_model = self.server.transcriber.get_local_model() if self.server else "medium"
        groq_model = self.server.transcriber.get_groq_model() if self.server else "whisper-large-v3-turbo"
        gemini_model = self.server.transcriber.get_gemini_model() if self.server else "gemini-3.5-transcribe"
        groq_set = bool(self.server.transcriber.get_groq_api_key()) if self.server else False
        gemini_set = bool(self.server.transcriber.get_gemini_api_key()) if self.server else False
        groq_badge = (
            '<span class="badge badge-ok">Groq: key set</span>'
            if groq_set
            else '<span class="badge badge-warn">Groq: no key</span>'
        )
        gemini_badge = (
            '<span class="badge badge-ok">Gemini: key set</span>'
            if gemini_set
            else '<span class="badge badge-warn">Gemini: no key</span>'
        )

        bg_landscape = self.db.get_setting("ui_bg_landscape") or ""
        bg_portrait = self.db.get_setting("ui_bg_portrait") or ""
        font_css_url = self.db.get_setting("ui_font_css_url") or ""
        font_family = self.db.get_setting("ui_font_family") or ""

        body = f"""
        {self._panel_header('admin')}
        <main id="bbmMain">
        {banner_html}
        <div class="card">
          <div class="row" style="justify-content:space-between">
            <h2 style="margin:0">Transcription Provider</h2>
            <div class="row">{groq_badge}{gemini_badge}</div>
          </div>
          <div class="muted" style="margin:10px 0 14px">
            <b>GroqCloud API:</b> Create a key at <a href="https://console.groq.com/keys" target="_blank" rel="noopener" style="color:var(--accent)">console.groq.com/keys</a> and enable <b>Data Controls -> Zero Data Retention (ZDR)</b>.<br>
            <b>Google AI Studio (Gemini):</b> Create a key at <a href="https://aistudio.google.com/apikey" target="_blank" rel="noopener" style="color:var(--accent)">aistudio.google.com/apikey</a> (free tier may log inputs unless on a paid billing tier).
          </div>
          <form method="post" action="/panel/transcription">
            <div class="row" style="margin-bottom:6px">
              <label><input type="checkbox" name="providers" value="groq" {'checked' if 'groq' in enabled_providers else ''}> GroqCloud API</label>
              <label><input type="checkbox" name="providers" value="gemini" {'checked' if 'gemini' in enabled_providers else ''}> Google AI Studio</label>
              <label><input type="checkbox" name="providers" value="local" {'checked' if 'local' in enabled_providers else ''}> Local (faster-whisper)</label>
            </div>
            <div class="muted" style="font-size:12px;margin-bottom:12px">
              Enabled providers run in priority order: GroqCloud &rarr; Google AI Studio &rarr; Local.
            </div>
            <div class="row" style="margin-bottom:10px">
              <label class="muted">Local model <input type="text" name="local_model" value="{html.escape(local_model)}" style="width:140px"></label>
              <label class="muted">Groq model <input type="text" name="groq_model" value="{html.escape(groq_model)}" style="width:200px"></label>
              <label class="muted">Gemini model <input type="text" name="gemini_model" value="{html.escape(gemini_model)}" style="width:200px"></label>
            </div>
            <div class="row" style="margin-bottom:10px">
              <input type="password" name="groq_api_key" placeholder="Groq API key (leave blank to keep current)" style="flex:1;min-width:260px">
              <label class="muted"><input type="checkbox" name="clear_groq_key" value="1"> Clear Groq key</label>
            </div>
            <div class="row" style="margin-bottom:12px">
              <input type="password" name="gemini_api_key" placeholder="Google AI Studio API key (leave blank to keep current)" style="flex:1;min-width:260px">
              <label class="muted"><input type="checkbox" name="clear_gemini_key" value="1"> Clear Gemini key</label>
            </div>
            <button class="btn" type="submit">Save Transcription Settings</button>
          </form>
          <form method="post" action="/panel/transcription/retranscribe-all" style="margin-top:12px">
            <button class="btn btn-secondary" type="submit">Re-transcribe All Recordings (keeps old text on failure)</button>
          </form>
        </div>

        <div class="card">
          <h2>Appearance (Background &amp; Font)</h2>
          <div class="muted" style="margin-bottom:12px">
            Leave fields blank to use the built-in Catppuccin mesh and system font.
          </div>
          <form method="post" action="/panel/appearance">
            <div class="row" style="margin-bottom:10px">
              <label class="muted" style="flex:1;min-width:260px">Landscape background URL
                <input type="text" name="ui_bg_landscape" value="{html.escape(bg_landscape)}" placeholder="https://.../landscape.jpg" style="width:100%;margin-top:4px">
              </label>
              <label class="muted" style="flex:1;min-width:260px">Portrait background URL
                <input type="text" name="ui_bg_portrait" value="{html.escape(bg_portrait)}" placeholder="https://.../portrait.jpg" style="width:100%;margin-top:4px">
              </label>
            </div>
            <div class="row" style="margin-bottom:12px">
              <label class="muted" style="flex:1;min-width:260px">Custom font stylesheet URL
                <input type="text" name="ui_font_css_url" value="{html.escape(font_css_url)}" placeholder="https://.../fonts.css" style="width:100%;margin-top:4px">
              </label>
              <label class="muted" style="flex:1;min-width:260px">Font family
                <input type="text" name="ui_font_family" value="{html.escape(font_family)}" placeholder="&quot;SF Pro&quot;, &quot;SF Pro Text&quot;" style="width:100%;margin-top:4px">
              </label>
            </div>
            <button class="btn" type="submit">Save Appearance</button>
          </form>
        </div>

        <div class="card">
          <h2>Admin Password</h2>
          <form method="post" action="/panel/password" class="row">
            <input type="password" name="old_password" placeholder="Current password" required>
            <input type="password" name="new_password" placeholder="New password (min 8 chars)" required minlength="8">
            <input type="password" name="confirm_password" placeholder="Confirm new password" required minlength="8">
            <button class="btn btn-secondary" type="submit">Change Password</button>
          </form>
        </div>
        </main>
        """
        return web.Response(text=self._render_html("BlackboxMic - Admin", body), content_type="text/html")

    async def handle_panel_appearance(self, request: web.Request) -> web.Response:
        if self._current_user(request) is None:
            raise web.HTTPFound("/login")
        form = await request.post()
        self.db.set_setting("ui_bg_landscape", _sanitize_css_url(str(form.get("ui_bg_landscape", ""))))
        self.db.set_setting("ui_bg_portrait", _sanitize_css_url(str(form.get("ui_bg_portrait", ""))))
        self.db.set_setting("ui_font_css_url", _sanitize_css_url(str(form.get("ui_font_css_url", ""))))
        self.db.set_setting("ui_font_family", _sanitize_font_family(str(form.get("ui_font_family", ""))))
        return await self.handle_admin_page(request, banner_msg="Appearance settings saved.")

    async def handle_about_page(self, request: web.Request) -> web.Response:
        if self._current_user(request) is None:
            raise web.HTTPFound("/login")

        def pkg_ver(name: str) -> str:
            try:
                return importlib.metadata.version(name)
            except importlib.metadata.PackageNotFoundError:
                return "not installed"

        ffmpeg_status = "installed" if shutil.which("ffmpeg") else "not found"
        backend_deps = [
            ("Python", platform.python_version(), "PSF", "Server runtime"),
            ("aiohttp", pkg_ver("aiohttp"), "Apache-2.0", "Async HTTP server, WebPanel routing, and static asset serving"),
            ("websockets", pkg_ver("websockets"), "BSD-3-Clause", "Real-time Opus audio streaming and live device control"),
            ("cryptography", pkg_ver("cryptography"), "Apache-2.0 / BSD-3-Clause", "AES-GCM encryption at rest and ECDSA P-256 device authentication"),
            ("qrcode", pkg_ver("qrcode"), "BSD-3-Clause", "SVG QR code generation for device pairing"),
            ("SQLite 3", sqlite3.sqlite_version, "Public Domain", "Device registry, settings, and FTS5 full-text transcript search"),
            ("faster-whisper", pkg_ver("faster-whisper"), "MIT (optional)", "Local Whisper speech-to-text transcription worker"),
        ]
        dep_rows = "".join(
            f"<tr><td><b>{html.escape(name)}</b></td>"
            f"<td><code>{html.escape(ver)}</code></td>"
            f"<td><span class='badge'>{html.escape(lic)}</span></td>"
            f"<td class='muted'>{html.escape(role)}</td></tr>"
            for name, ver, lic, role in backend_deps
        )

        bg_landscape = self.db.get_setting("ui_bg_landscape") or ""
        bg_portrait = self.db.get_setting("ui_bg_portrait") or ""
        font_css_url = self.db.get_setting("ui_font_css_url") or ""
        font_family = self.db.get_setting("ui_font_family") or ""

        body = f"""
        {self._panel_header('about')}
        <main id="bbmMain">
        <div class="card">
          <div class="row" style="justify-content:space-between">
            <div>
              <h2 style="margin-bottom:4px">BlackboxMic</h2>
              <div class="muted">Device-loss / destroy-proof continuous remote audio recording with encrypted-at-rest Ogg/Opus storage and automated transcription.</div>
            </div>
            <div class="row">
              <span class="badge badge-ok">v{html.escape(__version__)}</span>
              <span class="badge">{html.escape(COMPAT_KEY)}</span>
              <span class="badge">MIT License</span>
            </div>
          </div>
          <div class="row" style="margin-top:14px">
            <a class="btn btn-secondary btn-sm" href="https://github.com/SkyExploreWasTaken/blackboxmic" target="_blank" rel="noopener">GitHub Repository</a>
            <a class="btn btn-secondary btn-sm" href="/">Back to Dashboard</a>
          </div>
        </div>

        <div class="card">
          <h2>Web Panel &amp; UI Stack</h2>
          <table>
            <thead><tr><th>Component</th><th>Tech / Source</th><th>License</th><th>Purpose</th></tr></thead>
            <tbody>
              <tr>
                <td><b>Frontend Core</b></td>
                <td><code>HTML5 / CSS3 / Vanilla ES</code></td>
                <td><span class="badge">Zero frameworks</span></td>
                <td class="muted">Lightweight native <code>fetch</code>, <code>DOMParser</code>, <code>AbortController</code>, and 60 s stale-while-revalidate SPA tab navigation</td>
              </tr>
              <tr>
                <td><b>Liquid Glass Surface</b></td>
                <td><code>CSS backdrop-filter</code></td>
                <td><span class="badge">Native CSS</span></td>
                <td class="muted"><code>blur(20px) saturate(180%)</code> translucent surfaces, sticky floating header, and cached <code>/panel/style.css</code></td>
              </tr>
              <tr>
                <td><b>Color Palette</b></td>
                <td><a href="https://catppuccin.com" target="_blank" rel="noopener" style="color:var(--accent)">Catppuccin</a></td>
                <td><span class="badge">MIT</span></td>
                <td class="muted">Automatic &amp; toggleable Latte (light) and Macchiato (dark) themes with Lavender accent</td>
              </tr>
              <tr>
                <td><b>Background &amp; Fonts</b></td>
                <td><code>Admin-configured CSS URLs</code></td>
                <td><span class="badge">User-defined</span></td>
                <td class="muted">Orientation-aware landscape/portrait background URLs and optional custom font stylesheet &amp; family (Catppuccin mesh + system font by default)</td>
              </tr>
              <tr>
                <td><b>Icon &amp; Media</b></td>
                <td><code>Inline SVG + HTML5 &lt;audio&gt;</code></td>
                <td><span class="badge">Built-in</span></td>
                <td class="muted">Custom SVG microphone favicon (<code>/favicon.svg</code>) and HTTP <code>Range</code> audio streaming</td>
              </tr>
            </tbody>
          </table>
        </div>

        <div class="card">
          <h2>Server &amp; Backend Dependencies</h2>
          <table>
            <thead><tr><th>Package</th><th>Version</th><th>License</th><th>Purpose</th></tr></thead>
            <tbody>
              {dep_rows}
            </tbody>
          </table>
        </div>

        <div class="card">
          <h2>Optional Integrations &amp; Host Tools</h2>
          <table>
            <thead><tr><th>Service / Tool</th><th>Status</th><th>Purpose</th></tr></thead>
            <tbody>
              <tr><td><b>GroqCloud API</b></td><td><span class="badge">Optional cloud</span></td><td class="muted">Fast Whisper transcription backend (configurable in Admin)</td></tr>
              <tr><td><b>Google AI Studio (Gemini)</b></td><td><span class="badge">Optional cloud</span></td><td class="muted">Cloud transcription failover backend (configurable in Admin)</td></tr>
              <tr><td><b>FFmpeg</b></td><td><code>{html.escape(ffmpeg_status)}</code></td><td class="muted">Audio decoding / probing support on host</td></tr>
              <tr><td><b>Caddy</b></td><td><span class="badge">Reverse proxy</span></td><td class="muted">TLS termination and HTTP compression for <code>bbm.skyexplorewt.net</code></td></tr>
            </tbody>
          </table>
        </div>
        </main>
        """
        return web.Response(text=self._render_html("BlackboxMic - About", body), content_type="text/html")

    async def handle_panel_transcription_settings(self, request: web.Request) -> web.Response:
        if self._current_user(request) is None:
            raise web.HTTPFound("/login")
        form = await request.post()
        raw_providers = [
            str(p).strip().lower()
            for p in form.getall("providers", [])
            if str(p).strip().lower() in {"groq", "gemini", "local"}
        ]
        if not raw_providers:
            single = str(form.get("provider", "")).strip().lower()
            if single in {"groq", "gemini", "local"}:
                raw_providers = [single]
        ordered = [p for p in ("groq", "gemini", "local") if p in raw_providers] or ["local"]
        self.db.set_setting("transcription_providers", ",".join(ordered))
        self.db.set_setting("transcription_provider", ordered[0])

        clear_key = str(form.get("clear_groq_key", "")) == "1"
        new_key = str(form.get("groq_api_key", "")).strip()
        if clear_key:
            self.db.set_setting("groq_api_key", "")
        elif new_key:
            self.db.set_setting("groq_api_key", new_key)

        clear_gem = str(form.get("clear_gemini_key", "")) == "1"
        new_gem = str(form.get("gemini_api_key", "")).strip()
        if clear_gem:
            self.db.set_setting("gemini_api_key", "")
        elif new_gem:
            self.db.set_setting("gemini_api_key", new_gem)

        for field_name, setting_key in (
            ("local_model", "local_model"),
            ("groq_model", "groq_model"),
            ("gemini_model", "gemini_model"),
        ):
            val = str(form.get(field_name, "")).strip()
            if val:
                self.db.set_setting(setting_key, val)

        return await self.handle_admin_page(
            request,
            banner_msg=f"Transcription settings saved (providers: <b>{html.escape(', '.join(ordered))}</b>).",
        )

    async def handle_panel_retranscribe_all(self, request: web.Request) -> web.Response:
        if self._current_user(request) is None:
            raise web.HTTPFound("/login")
        if self.server is None or not self.server.transcriber.enabled:
            return await self.handle_admin_page(request, banner_msg="Transcription is disabled.")
        self.db.mark_all_transcripts_pending()
        count = self.server.transcriber.enqueue_missing()
        return await self.handle_admin_page(
            request,
            banner_msg=f"Queued <b>{count}</b> recording(s) for re-transcription.",
        )

    async def handle_panel_change_password(self, request: web.Request) -> web.Response:
        if self._current_user(request) is None:
            raise web.HTTPFound("/login")
        form = await request.post()
        old_pw = str(form.get("old_password", ""))
        new_pw = str(form.get("new_password", ""))
        confirm_pw = str(form.get("confirm_password", ""))

        if not self._verify_admin_password(old_pw):
            return await self.handle_admin_page(
                request,
                banner_msg='<span style="color:var(--danger)">Current password is incorrect.</span>',
            )
        if len(new_pw) < 8 or new_pw != confirm_pw:
            return await self.handle_admin_page(
                request,
                banner_msg='<span style="color:var(--danger)">New passwords must match and be at least 8 characters.</span>',
            )
        self.db.set_setting("admin_password_hash", hash_password(new_pw))
        return await self.handle_admin_page(request, banner_msg="Admin password updated.")

    async def handle_api_device_list_recordings(self, request: web.Request) -> web.Response:
        device_id = self._authenticate_device_headers(request)
        if device_id is None:
            return web.json_response({"error": "Unauthorized"}, status=401)
        items = self._recent_recordings(limit=100, device_id=device_id)
        descriptions = self.db.get_recording_descriptions([rel for rel, _ in items])
        root = self.config.storage.recordings_dir
        recordings = []
        for rel, size in items:
            mtime = datetime.fromtimestamp((root / rel).stat().st_mtime, tz=timezone.utc).isoformat()
            recordings.append(
                {
                    "rel_path": rel,
                    "size": size,
                    "description": descriptions.get(rel, ""),
                    "modified_at": mtime,
                }
            )
        return web.json_response({"device_id": device_id, "recordings": recordings})

    async def handle_api_device_get_recording(self, request: web.Request) -> web.StreamResponse:
        device_id = self._authenticate_device_headers(request)
        if device_id is None:
            raise web.HTTPUnauthorized()
        target = self._resolve_recording(request.match_info["rel_path"], device_id=device_id)
        if target is None:
            raise web.HTTPNotFound()
        return self._serve_recording_file(target)

    async def handle_api_device_describe_recording(self, request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)
        device_id = self._verify_device_credentials(
            str(data.get("device_id", "")),
            str(data.get("api_key", "")),
        )
        if device_id is None:
            return web.json_response({"error": "Unauthorized"}, status=401)
        rel_path = str(data.get("rel_path", ""))
        description = str(data.get("description", ""))
        if self._resolve_recording(rel_path, device_id=device_id) is None:
            return web.json_response({"error": "Recording not found"}, status=404)
        self.db.set_recording_description(rel_path, description)
        return web.json_response({"ok": True})

    async def handle_api_device_delete_recording(self, request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)
        device_id = self._verify_device_credentials(
            str(data.get("device_id", "")),
            str(data.get("api_key", "")),
        )
        if device_id is None:
            return web.json_response({"error": "Unauthorized"}, status=401)
        rel_path = str(data.get("rel_path", ""))
        target = self._resolve_recording(rel_path, device_id=device_id)
        if target is None:
            return web.json_response({"error": "Recording not found"}, status=404)
        target.unlink(missing_ok=True)
        self.db.delete_recording_meta(rel_path)
        return web.json_response({"ok": True})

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
        client_compat = str(data.get("compat_key", "")).strip()

        if client_compat != COMPAT_KEY:
            return web.json_response(
                {
                    "error": f"Version mismatch: server requires {COMPAT_KEY}, client sent {client_compat or 'none'}."
                },
                status=409,
            )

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
            {"device_id": device_id, "api_key": api_key, "compat_key": COMPAT_KEY},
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
