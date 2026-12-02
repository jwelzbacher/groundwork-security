"""Small Zoho Invoice v3 API client. Standard library only.

Credentials come from the environment (Cursor secrets in a cloud agent):

  ZOHO_CLIENT_ID, ZOHO_CLIENT_SECRET, ZOHO_REFRESH_TOKEN   required
  ZOHO_ORG_ID      optional when the account has a single organization
  ZOHO_DC          data center suffix, default "com" (eu, in, com.au, jp, ca)
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

ACCOUNTS_HOSTS = {"ca": "https://accounts.zohocloud.ca"}
TIMEOUT_SECONDS = 60


class ZohoError(RuntimeError):
    def __init__(self, message: str, code=None, status=None):
        super().__init__(message)
        self.code = code
        self.status = status


class ConfigError(ZohoError):
    pass


def _clean(value):
    """Zoho pads empty fields with a single space."""
    return value.strip() if isinstance(value, str) else value


class Zoho:
    def __init__(self, env=None):
        env = os.environ if env is None else env
        missing = [
            name
            for name in ("ZOHO_CLIENT_ID", "ZOHO_CLIENT_SECRET", "ZOHO_REFRESH_TOKEN")
            if not env.get(name)
        ]
        if missing:
            raise ConfigError(
                "Missing Zoho credentials: "
                + ", ".join(missing)
                + ". Add them as Cursor secrets (see billing/README.md, 'Connect Zoho')."
            )
        self.client_id = env["ZOHO_CLIENT_ID"]
        self.client_secret = env["ZOHO_CLIENT_SECRET"]
        self.refresh_token = env["ZOHO_REFRESH_TOKEN"]
        dc = env.get("ZOHO_DC", "com").strip().lstrip(".")
        self.accounts_base = env.get("ZOHO_ACCOUNTS_BASE") or ACCOUNTS_HOSTS.get(
            dc, f"https://accounts.zoho.{dc}"
        )
        self.api_base = env.get("ZOHO_API_BASE") or f"https://www.zohoapis.{dc}/invoice/v3"
        self.org_id = (env.get("ZOHO_ORG_ID") or "").strip() or None
        cache_root = pathlib.Path(
            env.get("GW_BILLING_CACHE")
            or pathlib.Path(env.get("XDG_CACHE_HOME") or pathlib.Path.home() / ".cache")
            / "groundwork-billing"
        )
        digest = hashlib.sha256(
            f"{self.accounts_base}|{self.client_id}|{self.refresh_token}".encode()
        ).hexdigest()[:16]
        self._token_file = cache_root / f"token-{digest}.json"
        self._token = None

    # -- auth ---------------------------------------------------------------

    def _load_cached_token(self):
        try:
            cached = json.loads(self._token_file.read_text())
        except (OSError, ValueError):
            return None
        if cached.get("expires_at", 0) - 120 > time.time():
            return cached.get("access_token")
        return None

    def _refresh(self) -> str:
        body = urllib.parse.urlencode(
            {
                "refresh_token": self.refresh_token,
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "grant_type": "refresh_token",
            }
        ).encode()
        request = urllib.request.Request(f"{self.accounts_base}/oauth/v2/token", data=body, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            raise ZohoError(f"Zoho token refresh failed with HTTP {error.code}.", status=error.code)
        except (urllib.error.URLError, ValueError) as error:
            raise ZohoError(f"Zoho token refresh failed: {error}")
        token = payload.get("access_token")
        if not token:
            raise ZohoError(
                f"Zoho rejected the refresh token ({payload.get('error', 'no access_token returned')}). "
                "Check ZOHO_CLIENT_ID, ZOHO_CLIENT_SECRET, ZOHO_REFRESH_TOKEN and ZOHO_DC."
            )
        # Zoho allows about ten new access tokens per ten minutes, so keep this one.
        try:
            self._token_file.parent.mkdir(parents=True, exist_ok=True)
            self._token_file.touch(mode=0o600, exist_ok=True)
            self._token_file.chmod(0o600)
            self._token_file.write_text(
                json.dumps(
                    {
                        "access_token": token,
                        "expires_at": time.time() + int(payload.get("expires_in", 3600)),
                    }
                )
            )
        except OSError:
            pass
        return token

    def _access_token(self, force=False) -> str:
        if force:
            self._token = None
            try:
                self._token_file.unlink()
            except OSError:
                pass
        if not self._token:
            self._token = self._load_cached_token() or self._refresh()
        return self._token

    # -- requests -----------------------------------------------------------

    def organization_id(self) -> str:
        if not self.org_id:
            orgs = self.request("GET", "/organizations", _with_org=False).get("organizations", [])
            if len(orgs) != 1:
                listing = ", ".join(f"{o.get('name')} ({o.get('organization_id')})" for o in orgs)
                raise ConfigError(
                    "Set ZOHO_ORG_ID: this Zoho account has "
                    f"{len(orgs)} organizations{': ' + listing if listing else ''}."
                )
            self.org_id = str(orgs[0]["organization_id"])
        return self.org_id

    def request(self, method, path, params=None, body=None, upload=None, _with_org=True, _retry=True):
        """Call the API and return the decoded JSON body.

        upload is (field_name, file_name, bytes, content_type) for multipart posts.
        """
        query = {k: v for k, v in (params or {}).items() if v is not None}
        headers = {}
        if _with_org:
            org_id = self.organization_id()
            headers["X-com-zoho-invoice-organizationid"] = org_id
            query.setdefault("organization_id", org_id)
        headers["Authorization"] = f"Zoho-oauthtoken {self._access_token()}"
        url = self.api_base + path
        if query:
            url += "?" + urllib.parse.urlencode(
                {k: (str(v).lower() if isinstance(v, bool) else v) for k, v in query.items()}
            )
        data = None
        if upload is not None:
            field, file_name, content, content_type = upload
            boundary = uuid.uuid4().hex
            data = (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{field}"; filename="{file_name}"\r\n'
                f"Content-Type: {content_type}\r\n\r\n"
            ).encode() + content + f"\r\n--{boundary}--\r\n".encode()
            headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        elif body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                status, raw = response.status, response.read()
        except urllib.error.HTTPError as error:
            status, raw = error.code, error.read()
        except urllib.error.URLError as error:
            raise ZohoError(f"Could not reach Zoho ({method} {path}): {error.reason}")
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            payload = {}
        if status == 401 and _retry:
            self._access_token(force=True)
            return self.request(method, path, params, body, upload, _with_org, _retry=False)
        code = payload.get("code", 0 if 200 <= status < 300 else None)
        if status >= 400 or code != 0:
            message = payload.get("message") or f"HTTP {status}"
            if status == 429:
                message += " (Zoho rate limit: 100 requests a minute, 1,000 a day on the free plan.)"
            raise ZohoError(f"Zoho {method} {path} failed: {message}", code=code, status=status)
        return payload

    def list_all(self, path, key, params=None):
        rows, page = [], 1
        while True:
            payload = self.request("GET", path, {**(params or {}), "page": page, "per_page": 200})
            rows.extend(payload.get(key, []))
            if not (payload.get("page_context") or {}).get("has_more_page"):
                return rows
            page += 1


def clean(record):
    """Recursively strip Zoho's single-space placeholders."""
    if isinstance(record, dict):
        return {k: clean(v) for k, v in record.items()}
    if isinstance(record, list):
        return [clean(v) for v in record]
    return _clean(record)
