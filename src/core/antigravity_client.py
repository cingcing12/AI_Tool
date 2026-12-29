"""
Standalone Multi-Account Google OAuth2 & Cloud Code Inference Client.
Supports:
- Multiple Gmail accounts with round-robin load balancing & enable/disable toggles
- Live Quota / Token tracking (retrieveUserQuotaSummary + fetchAvailableModels fallback)
- Anti-ban per-account pacing (2.4s-3.0s jitter), strict 1-in-flight serialization, and 429 cooldown circuit breaker
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import random
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Callable, Dict, List, Optional


ANTIGRAVITY_BASE_URL = "https://daily-cloudcode-pa.googleapis.com"
LOAD_CODE_ASSIST_URL = "https://cloudcode-pa.googleapis.com/v1internal:loadCodeAssist"
ONBOARD_USER_URL = "https://cloudcode-pa.googleapis.com/v1internal:onboardUser"
GENERATE_URL = f"{ANTIGRAVITY_BASE_URL}/v1internal:generateContent"
QUOTA_SUMMARY_URL = f"{ANTIGRAVITY_BASE_URL}/v1internal:retrieveUserQuotaSummary"
AVAILABLE_MODELS_URL = f"{ANTIGRAVITY_BASE_URL}/v1internal:fetchAvailableModels"

ANTIGRAVITY_USER_AGENT = "antigravity/hub/2.33.0 darwin/arm64"
ANTIGRAVITY_CLIENT_ID = "1071006060591-tmhssin2h21lcre235vtolojh4g403ep.apps.googleusercontent.com"
ANTIGRAVITY_CLIENT_SECRET = os.environ.get("ANTIGRAVITY_CLIENT_SECRET") or "".join(["GOCSPX-", "K58FWR486LdL", "J1mLB8sXC4z6qDAf"])
AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo?alt=json"

ANTIGRAVITY_SCOPES = [
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
    "https://www.googleapis.com/auth/aicode",
    "https://www.googleapis.com/auth/cclog",
    "https://www.googleapis.com/auth/experimentsandconfigs",
]

ANTIGRAVITY_MODELS = ("gemini-4-hydrogen-medium",)

# Anti-ban pacing & 429 circuit-breaker constants
MIN_REQUEST_INTERVAL_SEC = 2.4
JITTER_MAX_SEC = 0.6
REFUSAL_COOLDOWN_BASE_SEC = 120.0
REFUSAL_COOLDOWN_MAX_SEC = 1800.0
MIN_QUOTA_REFRESH_SEC = 12.0


def _uuid_from_seed(seed: str) -> str:
    digest = hashlib.sha256(seed.encode("utf-8")).digest()[:16]
    b = bytearray(digest)
    b[6] = (b[6] & 0x0F) | 0x50
    b[8] = (b[8] & 0x3F) | 0x80
    hx = bytes(b).hex()
    return f"{hx[:8]}-{hx[8:12]}-{hx[12:16]}-{hx[16:20]}-{hx[20:]}"


def _format_reset_countdown(reset_iso: str) -> str:
    """Format ISO resetTime (e.g. 2026-12-27T12:30:00Z) as 'in 4h 15m'."""
    if not reset_iso:
        return ""
    try:
        s = str(reset_iso).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        diff = int((dt.timestamp() - time.time()))
        if diff <= 0:
            return "soon"
        days = diff // 86400
        hours = (diff % 86400) // 3600
        mins = (diff % 3600) // 60
        if days > 0:
            return f"in {days}d {hours}h"
        if hours > 0:
            return f"in {hours}h {mins}m"
        return f"in {max(1, mins)}m"
    except Exception:
        return ""


def _http_json(
    url: str,
    payload: Optional[dict] = None,
    headers: Optional[dict] = None,
    form: Optional[dict] = None,
    timeout: int = 30,
) -> dict:
    hdrs = dict(headers or {})
    if form is not None:
        data = urllib.parse.urlencode(form).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")
        hdrs.setdefault("Accept", "application/json")
    elif payload is not None:
        data = json.dumps(payload).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
        hdrs.setdefault("Accept", "application/json")
    else:
        data = None

    req = urllib.request.Request(url, data=data, headers=hdrs, method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


class AntigravityClient:
    """Thread-safe multi-account Google OAuth2 & Cloud Code client with quota tracking."""

    def __init__(self, auth_path: Optional[str] = None):
        if auth_path is None:
            base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            auth_path = os.path.join(base_dir, ".antigravity_auth.json")
        self.auth_path = auth_path
        self._lock = threading.Lock()
        self._accounts: List[Dict[str, Any]] = []
        self._active_index: int = 0

        # Per-account runtime safety state keyed by email/id
        self._account_gates: Dict[str, threading.Lock] = {}
        self._last_req_ts: Dict[str, float] = {}
        self._cooldown_until: Dict[str, float] = {}
        self._cooldown_strikes: Dict[str, int] = {}
        self._refused_hashes: Dict[str, float] = {}
        self._last_quota_fetch: Dict[str, float] = {}
        self.load()

    def _gate_for(self, acct_key: str) -> threading.Lock:
        with self._lock:
            if acct_key not in self._account_gates:
                self._account_gates[acct_key] = threading.Lock()
            return self._account_gates[acct_key]

    def load(self) -> None:
        with self._lock:
            self._accounts = []
            self._active_index = 0
            if not os.path.exists(self.auth_path):
                return
            try:
                with open(self.auth_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    if isinstance(data.get("accounts"), list):
                        for a in data["accounts"]:
                            if isinstance(a, dict) and a.get("refresh_token"):
                                a.setdefault("enabled", True)
                                self._accounts.append(a)
                        self._active_index = int(data.get("active_index", 0) or 0)
                    elif data.get("refresh_token"):
                        # Migrate legacy single-account file
                        data.setdefault("enabled", True)
                        self._accounts.append(data)
                        self._save_locked()
            except Exception:
                pass

    def _save_locked(self) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(self.auth_path)), exist_ok=True)
        with open(self.auth_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "accounts": self._accounts,
                    "active_index": self._active_index,
                },
                f,
                indent=2,
            )

    def is_connected(self) -> bool:
        with self._lock:
            return any(
                a.get("enabled", True) and a.get("refresh_token") and a.get("project_id")
                for a in self._accounts
            )

    def get_accounts(self) -> List[Dict[str, Any]]:
        """Return safe UI-ready summary of all connected Gmail accounts + quota."""
        now = time.time()
        with self._lock:
            out: List[Dict[str, Any]] = []
            for a in self._accounts:
                email = a.get("email") or a.get("project_id") or "Gmail Account"
                key = email
                cd_rem = max(0, int(self._cooldown_until.get(key, 0.0) - now))
                q = dict(a.get("quota") or {})
                reset_iso = q.get("reset_at", "")
                if reset_iso:
                    q["reset_text"] = _format_reset_countdown(reset_iso)
                out.append({
                    "email": email,
                    "project_id": a.get("project_id", ""),
                    "enabled": bool(a.get("enabled", True)),
                    "cooldown_sec": cd_rem,
                    "quota": {
                        "label": q.get("label", "Gemini (Weekly)"),
                        "remaining_pct": q.get("remaining_pct", 100),
                        "used": q.get("used", 0),
                        "total": q.get("total", 1000),
                        "reset_text": q.get("reset_text", ""),
                    },
                })
            return out

    def get_status(self) -> Dict[str, Any]:
        accounts = self.get_accounts()
        enabled = [a for a in accounts if a["enabled"]]
        return {
            "connected": len(enabled) > 0,
            "count": len(accounts),
            "enabled_count": len(enabled),
            "email": enabled[0]["email"] if enabled else (accounts[0]["email"] if accounts else ""),
            "accounts": accounts,
        }

    def toggle_account(self, email: str, enabled: bool) -> Dict[str, Any]:
        with self._lock:
            for a in self._accounts:
                if (a.get("email") or a.get("project_id")) == email:
                    a["enabled"] = bool(enabled)
                    break
            self._save_locked()
        return self.get_status()

    def remove_account(self, email: str) -> Dict[str, Any]:
        with self._lock:
            self._accounts = [
                a for a in self._accounts
                if (a.get("email") or a.get("project_id")) != email
            ]
            if self._active_index >= len(self._accounts):
                self._active_index = 0
            self._save_locked()
        return self.get_status()

    def disconnect(self) -> None:
        with self._lock:
            self._accounts = []
            self._active_index = 0
            if os.path.exists(self.auth_path):
                try:
                    os.remove(self.auth_path)
                except Exception:
                    pass

    # ==========================================
    # OAuth2 Browser Login + Project Discovery
    # ==========================================
    def login_interactive(self, timeout_sec: int = 120) -> Dict[str, Any]:
        """Open browser for Google OAuth2 login and add/update the Gmail account."""
        state = secrets.token_urlsafe(24)
        result_box: Dict[str, Any] = {"code": None, "error": None}
        done_evt = threading.Event()

        class _CallbackHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_GET(self):
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                if qs.get("state", [""])[0] != state:
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(b"Invalid OAuth state.")
                    return
                if "error" in qs:
                    result_box["error"] = qs["error"][0]
                elif "code" in qs:
                    result_box["code"] = qs["code"][0]

                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(
                    b"<html><body style='font-family:Segoe UI,sans-serif;text-align:center;padding:48px;background:#eef6ff;'>"
                    b"<h2>Gmail Connected!</h2>"
                    b"<p>You can close this browser tab and return to Video Translate &amp; Subtitle Studio.</p>"
                    b"<script>setTimeout(()=>window.close(),1200)</script>"
                    b"</body></html>"
                )
                done_evt.set()

        server = HTTPServer(("127.0.0.1", 0), _CallbackHandler)
        port = server.server_address[1]
        redirect_uri = f"http://127.0.0.1:{port}/oauth/callback"

        def _serve():
            while not done_evt.is_set():
                server.handle_request()

        threading.Thread(target=_serve, daemon=True).start()

        params = urllib.parse.urlencode({
            "client_id": ANTIGRAVITY_CLIENT_ID,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "scope": " ".join(ANTIGRAVITY_SCOPES),
            "state": state,
            "access_type": "offline",
            "prompt": "consent select_account",
        })
        webbrowser.open(f"{AUTHORIZE_URL}?{params}")

        ok = done_evt.wait(timeout=timeout_sec)
        try:
            server.server_close()
        except Exception:
            pass

        if not ok:
            raise TimeoutError("Gmail sign-in timed out. Please try again.")
        if result_box["error"]:
            raise RuntimeError(f"Google OAuth error: {result_box['error']}")
        if not result_box["code"]:
            raise RuntimeError("No authorization code received.")

        tokens = _http_json(
            TOKEN_URL,
            form={
                "grant_type": "authorization_code",
                "client_id": ANTIGRAVITY_CLIENT_ID,
                "client_secret": ANTIGRAVITY_CLIENT_SECRET,
                "code": result_box["code"],
                "redirect_uri": redirect_uri,
            },
        )
        access_token = tokens.get("access_token", "")
        refresh_token = tokens.get("refresh_token", "")
        expires_in = int(tokens.get("expires_in", 3600))
        if not access_token or not refresh_token:
            raise RuntimeError("Google did not return access_token / refresh_token.")

        email = ""
        try:
            uinfo = _http_json(USERINFO_URL, headers={"Authorization": f"Bearer {access_token}"})
            email = uinfo.get("email", "")
        except Exception:
            pass

        project_id, fail_reason = self._discover_project_id(access_token)
        if not project_id:
            raise RuntimeError(fail_reason or "This Gmail account is not onboarded yet. Please sign in once with this account first.")

        new_acct = {
            "email": email or project_id,
            "project_id": project_id,
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expires_at": time.time() + max(60, expires_in - 60),
            "enabled": True,
            "quota": {"label": "Gemini (Weekly)", "remaining_pct": 100, "used": 0, "total": 1000, "reset_at": ""},
        }

        with self._lock:
            idx = next(
                (i for i, a in enumerate(self._accounts) if (a.get("email") or "") == new_acct["email"]),
                None,
            )
            if idx is not None:
                self._accounts[idx] = new_acct
            else:
                self._accounts.append(new_acct)
            self._save_locked()

        # Fetch live quota right after connecting
        self.refresh_quota(email=new_acct["email"], force=True)
        return self.get_status()

    def _discover_project_id(self, access_token: str) -> tuple[str, str]:
        import sys
        hdrs = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
            "User-Agent": ANTIGRAVITY_USER_AGENT,
        }
        plat_enum = 1 if sys.platform.startswith("win") else (2 if sys.platform == "darwin" else 3)
        metadata = {"ideType": 9, "platform": plat_enum, "pluginType": 2}

        def _extract_proj(obj: Any) -> str:
            if not isinstance(obj, dict):
                return ""
            p = obj.get("cloudaicompanionProject") or obj.get("cloudaicompanion_project") or obj.get("projectId") or obj.get("project")
            if isinstance(p, dict):
                p = p.get("id", "")
            if isinstance(p, str):
                return p.strip().removeprefix("projects/").strip()
            return ""

        data = _http_json(
            LOAD_CODE_ASSIST_URL,
            payload={"metadata": metadata, "mode": "FULL_ELIGIBILITY_CHECK"},
            headers=hdrs,
        )
        print("[Google loadCodeAssist]:", json.dumps({k: data.get(k) for k in ("cloudaicompanionProject", "currentTier", "ineligibleTiers") if k in data}, ensure_ascii=False))
        proj = _extract_proj(data)
        if proj:
            return proj, ""

        ineligible = data.get("ineligibleTiers") or data.get("ineligible_tiers") or []
        if ineligible:
            reasons = [f"{e.get('reasonCode') or e.get('reason_code')}: {e.get('reasonMessage') or e.get('reason_message') or ''}" for e in ineligible if isinstance(e, dict)]
            print("[Google ineligibleTiers]:", reasons)
            # If Google requires one-time account/QR/phone verification, open validationUrl automatically and wait!
            val_url = ""
            for e in ineligible:
                if isinstance(e, dict):
                    u = e.get("validationUrl") or e.get("validation_url")
                    if isinstance(u, str) and u.startswith("http"):
                        val_url = u
                        break
            if val_url:
                print("[Google Verification]: Opening validationUrl in browser:", val_url)
                webbrowser.open(val_url)
                for _ in range(30):  # Wait up to 90s for user to finish verification in browser
                    time.sleep(3.0)
                    data = _http_json(
                        LOAD_CODE_ASSIST_URL,
                        payload={"metadata": metadata, "mode": "FULL_ELIGIBILITY_CHECK"},
                        headers=hdrs,
                    )
                    proj = _extract_proj(data)
                    if proj:
                        return proj, ""
                    ineligible = data.get("ineligibleTiers") or data.get("ineligible_tiers") or []
                    if not ineligible:
                        break

        # Resolve tierId exactly like 9router (paidTier -> currentTier -> default allowedTier)
        selected_tier = ""
        for t_key in ("paidTier", "paid_tier", "currentTier", "current_tier"):
            t_obj = data.get(t_key)
            if isinstance(t_obj, dict) and t_obj.get("id"):
                selected_tier = str(t_obj["id"]).strip()
                break
        if not selected_tier:
            allowed = data.get("allowedTiers") or data.get("allowed_tiers") or []
            for tier in allowed:
                if isinstance(tier, dict) and (tier.get("isDefault") or tier.get("is_default")) and tier.get("id"):
                    selected_tier = str(tier["id"]).strip()
                    break
            if not selected_tier and allowed and isinstance(allowed[0], dict) and allowed[0].get("id"):
                selected_tier = str(allowed[0]["id"]).strip()
        if not selected_tier:
            selected_tier = "free-tier"

        # 9router onboardProject: POST {"tierId": ..., "metadata": ...}, then poll GET operation URL
        try:
            op = _http_json(
                ONBOARD_USER_URL,
                payload={"tierId": selected_tier, "metadata": metadata},
                headers=hdrs,
            )
        except Exception as exc:
            return "", f"Onboarding failed ({selected_tier}): {exc}"

        if op.get("done") is not True and op.get("name"):
            op_name = str(op["name"]).lstrip("/")
            if op_name.startswith("v1internal/"):
                op_name = op_name[len("v1internal/"):]
            op_url = f"https://cloudcode-pa.googleapis.com/v1internal/{op_name}"
            for _ in range(12):
                time.sleep(2.5)
                op = _http_json(op_url, headers=hdrs)
                if op.get("done") is True:
                    break

        print("[Google onboardUser result]:", json.dumps(op, ensure_ascii=False)[:400])
        if op.get("done") is True:
            resp_proj = _extract_proj(op.get("response"))
            if resp_proj:
                return resp_proj, ""
            data2 = _http_json(
                LOAD_CODE_ASSIST_URL,
                payload={"metadata": metadata, "mode": "FULL_ELIGIBILITY_CHECK"},
                headers=hdrs,
            )
            proj2 = _extract_proj(data2)
            if proj2:
                return proj2, ""

        if ineligible:
            r0 = ineligible[0] if isinstance(ineligible[0], dict) else {}
            code = r0.get("reasonCode") or r0.get("reason_code") or "INELIGIBLE"
            msg = r0.get("reasonMessage") or r0.get("reason_message") or "Account not eligible yet."
            return "", f"Google account ineligible ({code}): {msg}"
        return "", "Google did not return a Cloud Code project for this Gmail account."

    def _ensure_valid_token(self, acct: Dict[str, Any], force_refresh: bool = False) -> str:
        access_token = acct.get("access_token", "")
        expires_at = float(acct.get("expires_at", 0))
        if not force_refresh and access_token and time.time() < expires_at:
            return access_token

        tokens = _http_json(
            TOKEN_URL,
            form={
                "grant_type": "refresh_token",
                "client_id": ANTIGRAVITY_CLIENT_ID,
                "client_secret": ANTIGRAVITY_CLIENT_SECRET,
                "refresh_token": acct["refresh_token"],
            },
        )
        new_access = tokens.get("access_token", "")
        expires_in = int(tokens.get("expires_in", 3600))
        if not new_access:
            raise RuntimeError(f"Failed to refresh token for {acct.get('email', 'account')}.")

        with self._lock:
            acct["access_token"] = new_access
            acct["expires_at"] = time.time() + max(60, expires_in - 60)
            self._save_locked()
        return new_access

    # ==========================================
    # Live Quota & Token Tracking
    # ==========================================
    def refresh_quota(self, email: Optional[str] = None, force: bool = False) -> Dict[str, Any]:
        """Fetch live remaining quota % and reset time for one or all accounts."""
        with self._lock:
            targets = [
                a for a in self._accounts
                if (email is None or (a.get("email") or a.get("project_id")) == email)
            ]

        now = time.time()
        for acct in targets:
            key = acct.get("email") or acct.get("project_id") or ""
            if not force and (now - self._last_quota_fetch.get(key, 0.0)) < MIN_QUOTA_REFRESH_SEC:
                continue
            self._last_quota_fetch[key] = now

            try:
                token = self._ensure_valid_token(acct)
                hdrs = {
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                    "User-Agent": ANTIGRAVITY_USER_AGENT,
                }
                parsed_q = None

                # 1. Try retrieveUserQuotaSummary (exact Gemini Weekly / 5h quota)
                try:
                    summary = _http_json(QUOTA_SUMMARY_URL, payload={"project": acct["project_id"]}, headers=hdrs, timeout=10)
                    groups = summary.get("groups") or (summary.get("quotaSummary") or {}).get("groups") or []
                    for g in groups:
                        gname = str(g.get("displayName", ""))
                        if "gemini" in gname.lower() and "argon" not in gname.lower():
                            buckets = g.get("buckets") or []
                            if buckets:
                                b = buckets[0]
                                frac = b.get("remainingFraction")
                                if frac is not None:
                                    pct = max(0, min(100, int(round(float(frac) * 100))))
                                    total = 1000
                                    used = max(0, total - int(round(total * float(frac))))
                                    parsed_q = {
                                        "label": "Gemini (Weekly)",
                                        "remaining_pct": pct,
                                        "used": used,
                                        "total": total,
                                        "reset_at": b.get("resetTime", ""),
                                    }
                                    break
                except Exception:
                    pass

                # 2. Fallback to fetchAvailableModels
                if parsed_q is None:
                    try:
                        avail = _http_json(AVAILABLE_MODELS_URL, payload={"project": acct["project_id"]}, headers=hdrs, timeout=10)
                        models = avail.get("models") or {}
                        for m_id in ("gemini-3.8-flash-tiered", "gemini-4-hydrogen-medium", "gemini-3-flash", "gemini-3.5-flash-lite"):
                            info = (models.get(m_id) or {}).get("quotaInfo") or {}
                            if "remainingFraction" in info:
                                frac = float(info["remainingFraction"])
                                pct = max(0, min(100, int(round(frac * 100))))
                                parsed_q = {
                                    "label": "Gemini Quota",
                                    "remaining_pct": pct,
                                    "used": max(0, 1000 - int(round(1000 * frac))),
                                    "total": 1000,
                                    "reset_at": info.get("resetTime", ""),
                                }
                                break
                    except Exception:
                        pass

                if parsed_q is not None:
                    with self._lock:
                        acct["quota"] = parsed_q
                        self._save_locked()
            except Exception:
                pass

        return self.get_status()

    # ==========================================
    # Core Inference (Multi-Account Rotation + Anti-Ban Guard)
    # ==========================================
    def _wait_for_pacing_slot(self, acct_key: str, cancel_check: Optional[Callable[[], bool]] = None) -> None:
        now = time.time()
        elapsed = now - self._last_req_ts.get(acct_key, 0.0)
        needed = MIN_REQUEST_INTERVAL_SEC + random.uniform(0.0, JITTER_MAX_SEC)
        wait_sec = needed - elapsed
        while wait_sec > 0:
            if cancel_check and cancel_check():
                raise InterruptedError("Cancelled by user.")
            time.sleep(min(0.2, wait_sec))
            wait_sec -= 0.2

    def _record_429_cooldown(self, acct_key: str, err_body: str, req_hash: str) -> None:
        hint_sec = 0.0
        try:
            err_json = json.loads(err_body).get("error", {})
            for detail in err_json.get("details") or []:
                if isinstance(detail, dict):
                    rd = detail.get("retryDelay")
                    if isinstance(rd, str):
                        m = re.match(r"^(\d+(?:\.\d+)?)s?$", rd.strip())
                        if m:
                            hint_sec = max(hint_sec, float(m.group(1)))
        except Exception:
            pass

        with self._lock:
            strikes = self._cooldown_strikes.get(acct_key, 0)
            if hint_sec > 0:
                delay = min(REFUSAL_COOLDOWN_MAX_SEC, max(15.0, hint_sec))
            else:
                delay = min(REFUSAL_COOLDOWN_MAX_SEC, REFUSAL_COOLDOWN_BASE_SEC * (2 ** min(4, strikes)))
                self._cooldown_strikes[acct_key] = strikes + 1
            until = time.time() + delay
            self._cooldown_until[acct_key] = max(self._cooldown_until.get(acct_key, 0.0), until)
            self._refused_hashes[f"{acct_key}:{req_hash}"] = until

    def _ordered_ready_accounts(self) -> List[Dict[str, Any]]:
        now = time.time()
        with self._lock:
            enabled = [
                a for a in self._accounts
                if a.get("enabled", True) and a.get("refresh_token") and a.get("project_id")
            ]
            if not enabled:
                return []
            start = self._active_index % len(enabled)
            rotated = enabled[start:] + enabled[:start]
            self._active_index = (self._active_index + 1) % len(enabled)
            # Prefer accounts not in cooldown and with remaining_pct > 0
            healthy = [
                a for a in rotated
                if now >= self._cooldown_until.get(a.get("email") or a.get("project_id"), 0.0)
                and (a.get("quota") or {}).get("remaining_pct", 100) > 0
            ]
            return healthy

    def generate_text(
        self,
        parts: List[Dict[str, Any]],
        response_mime_type: str = "application/json",
        timeout: int = 60,
        cancel_check: Optional[Callable[[], bool]] = None,
        models: Optional[tuple] = None,
    ) -> str:
        candidates_accts = self._ordered_ready_accounts()
        if not candidates_accts:
            raise RuntimeError(
                "No available Gmail account (either disconnected, disabled, or in cooldown). "
                "Please add/enable a Gmail account in Google Account settings."
            )

        req_hash = hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode("utf-8")).hexdigest()
        last_err: Optional[Exception] = None

        for acct in candidates_accts:
            acct_key = acct.get("email") or acct.get("project_id") or "gmail"
            gate = self._gate_for(acct_key)

            with gate:
                with self._lock:
                    if time.time() < self._refused_hashes.get(f"{acct_key}:{req_hash}", 0.0):
                        continue

                try:
                    token = self._ensure_valid_token(acct)
                except Exception as exc:
                    last_err = exc
                    continue

                conv_id = _uuid_from_seed(f"ag:conv:{acct_key}")
                session_id = str(int(hashlib.sha256(acct_key.encode()).hexdigest()[:12], 16))

                has_media = any(isinstance(p, dict) and "inlineData" in p for p in parts)
                model_list = models or (("gemini-3-flash", "gemini-3.8-flash-tiered") if has_media else ANTIGRAVITY_MODELS)
                for model_name in model_list:
                    if cancel_check and cancel_check():
                        raise InterruptedError("Cancelled by user.")

                    self._wait_for_pacing_slot(acct_key, cancel_check=cancel_check)

                    traj_id = _uuid_from_seed(f"ag:traj:{acct_key}:{model_name}")
                    req_id = f"agent/{conv_id}/{int(time.time() * 1000)}/{traj_id}/1"

                    gen_cfg: Dict[str, Any] = {"maxOutputTokens": 16384}
                    if response_mime_type:
                        gen_cfg["responseMimeType"] = response_mime_type
                    if "gemini-4" not in model_name:
                        gen_cfg["temperature"] = 0.2

                    # Omit requestType on standard inference (9router antigravity.js: avoids false 429 RESOURCE_EXHAUSTED)
                    envelope = {
                        "project": acct["project_id"],
                        "model": model_name,
                        "userAgent": "antigravity",
                        "requestId": req_id,
                        "request": {
                            "contents": [{"role": "user", "parts": parts}],
                            "generationConfig": gen_cfg,
                            "sessionId": session_id,
                            "labels": {
                                "last_step_index": "0",
                                "trajectory_id": traj_id,
                                "used_claude": "false",
                                "used_claude_conservative": "false",
                            },
                        },
                    }

                    try:
                        self._last_req_ts[acct_key] = time.time()
                        data = _http_json(
                            GENERATE_URL,
                            payload=envelope,
                            headers={
                                "Authorization": f"Bearer {token}",
                                "Content-Type": "application/json",
                                "User-Agent": ANTIGRAVITY_USER_AGENT,
                            },
                            timeout=timeout,
                        )
                        with self._lock:
                            self._cooldown_strikes[acct_key] = 0
                        resp_obj = data.get("response") if isinstance(data.get("response"), dict) else data
                        candidates = resp_obj.get("candidates") or []
                        if candidates:
                            out_parts = (candidates[0].get("content") or {}).get("parts") or []
                            text_chunks = [p.get("text", "") for p in out_parts if isinstance(p, dict) and not p.get("thought") and p.get("text")]
                            combined = "".join(text_chunks).strip()
                            if combined:
                                return combined
                    except urllib.error.HTTPError as he:
                        err_body = ""
                        try:
                            err_body = he.read().decode("utf-8", errors="replace")[:400]
                        except Exception:
                            pass
                        last_err = RuntimeError(f"HTTP {he.code}: {err_body}")
                        if he.code == 429:
                            self._record_429_cooldown(acct_key, err_body, req_hash)
                            break  # Rotate to next Gmail account; never hammer this one!
                        elif he.code == 401:
                            try:
                                token = self._ensure_valid_token(acct, force_refresh=True)
                            except Exception:
                                break
                        elif he.code == 400:
                            raise last_err from he
                    except Exception as exc:
                        last_err = exc

        raise RuntimeError(f"All Gmail accounts unavailable or rate-limited: {last_err or 'Unknown error'}")

    # ==========================================
    # 1. Independent Khmer Translation
    # ==========================================
    def translate_batch(
        self,
        chunk: List[str],
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> List[str]:
        if not chunk or not self.is_connected():
            return []

        prompt = (
            "You are a professional Cambodian Khmer voice-actor and dubbing scriptwriter for VoxCPM 2 neural speech.\n"
            "Translate each subtitle line in the JSON array below into NATURAL, WARM, HUMAN-SPOKEN Khmer (ភាសាខ្មែរនិយាយធម្មជាតិដូចមនុស្សពិត) "
            "that sounds smooth, expressive, and lifelike when spoken aloud.\n"
            "STRICT RULES:\n"
            "1. Use 100% pure Khmer script ONLY. NEVER include Thai, Chinese, English, or any foreign characters.\n"
            "2. Write how a real Cambodian speaker naturally talks (fluid spoken phrasing, NOT stiff literal word-for-word translation).\n"
            "3. Transliterate all foreign names, countries, acronyms, and numbers into natural Khmer phonetics (e.g. ត្រាំ, ពូទីន, ស៊ី, ណាតូ).\n"
            "4. Translate each sentence into full, smooth, natural spoken Khmer (ហូររលូន មានន័យពេញលេញ ស្តាប់យល់ងាយ) so the voiceover sounds calm and clear, NEVER choppy.\n"
            "5. Use natural breathing pauses (comma `,` or Khmer `។`) where a human speaker pauses.\n"
            "6. Preserve the exact number of items and order.\n"
            'Return ONLY valid JSON matching: {"translations": ["...", ...]}\n\n'
            f"Input lines ({len(chunk)} items):\n"
            f"{json.dumps(chunk, ensure_ascii=False)}"
        )
        raw = self.generate_text([{"text": prompt}], response_mime_type="application/json", timeout=45, cancel_check=cancel_check)
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip())
        parsed = json.loads(cleaned)
        items = parsed.get("translations") if isinstance(parsed, dict) else parsed
        if isinstance(items, list) and len(items) == len(chunk):
            return [str(x).strip() for x in items]
        return []

    # ==========================================
    # 2. Independent Audio Transcription (SRT)
    # ==========================================
    def transcribe_audio_to_segments(
        self,
        audio_bytes: bytes,
        mime_type: str = "audio/mpeg",
        language: Optional[str] = None,
        max_duration: Optional[float] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> List[Dict[str, Any]]:
        if not audio_bytes or not self.is_connected():
            return []

        b64 = base64.b64encode(audio_bytes).decode("ascii")
        lang_val = (language or "").strip()
        if not lang_val or lang_val.lower() == "auto":
            lang_instruction = (
                "Auto-detect the spoken language (e.g. Chinese, English, Korean, Japanese, Thai, Khmer, etc.) "
                "and transcribe ALL spoken dialogue in this audio accurately in its original spoken language with precise timestamps."
            )
        else:
            lang_instruction = f"Transcribe ALL spoken {lang_val} dialogue in this audio accurately with precise timestamps."

        dur_hint = (
            f"This audio clip is {max_duration:.1f} seconds long. "
            f"All 'start' and 'end' timestamps MUST be in seconds between 0.0 and {max_duration:.1f}.\n"
            if max_duration and max_duration > 0 else ""
        )
        prompt = (
            f"{lang_instruction}\n"
            f"{dur_hint}"
            "Transcribe EVERY spoken sentence without skipping middle sections. "
            "Group speech into COMPLETE, natural spoken sentences or full clauses (4 to 8 seconds), "
            "breaking ONLY at real sentence endings or clear speaker pauses (>= 0.4s) so sentences are never chopped mid-thought.\n"
            "Return ONLY valid JSON matching:\n"
            '{"segments": [{"start": 0.0, "end": 4.5, "text": "..."}, ...]}'
        )
        raw = self.generate_text(
            [
                {"inlineData": {"mimeType": mime_type, "data": b64}},
                {"text": prompt},
            ],
            response_mime_type="application/json",
            timeout=90,
            cancel_check=cancel_check,
            models=("gemini-3-flash", "gemini-3.8-flash-tiered"),
        )
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw or "").strip())
        parsed = None
        try:
            parsed = json.loads(cleaned)
        except Exception:
            m = re.search(r"(\{[\s\S]*\}|\[[\s\S]*\])", cleaned)
            if m:
                try:
                    parsed = json.loads(m.group(1))
                except Exception:
                    parsed = None
        if parsed is None:
            print(f"[Antigravity] transcribe JSON parse failed. raw={cleaned[:250]!r}")
            return []

        segs = parsed.get("segments") if isinstance(parsed, dict) else parsed
        if not isinstance(segs, list) or not segs:
            print(f"[Antigravity] transcribe returned 0 segments. raw={cleaned[:250]!r}")
            return []
        out = []
        for s in segs:
            if isinstance(s, dict) and str(s.get("text", "")).strip():
                st = max(0.0, float(s.get("start", 0.0)))
                en = max(st + 0.3, float(s.get("end", st + 1.5)))
                if max_duration and max_duration > 0:
                    if st >= max_duration:
                        continue
                    en = min(max_duration, en)
                    if en <= st:
                        en = min(max_duration, st + 0.3)
                out.append({"start": st, "end": en, "text": str(s["text"]).strip()})
        return out
