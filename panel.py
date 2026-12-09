"""Marzban API client (sudo admin)."""
import logging
import time
from urllib.parse import quote, urlparse

import httpc

GB = 1024 ** 3


class PanelError(Exception):
    pass


class Panel:
    def __init__(self, url, username, password):
        self.url = url.rstrip("/")
        self.host = urlparse(self.url).hostname or ""
        self.username, self.password = username, password
        self._token, self._token_at = None, 0
        self._inbounds, self._inbounds_at = None, 0

    async def _login(self):
        try:
            code, js = await httpc.json_request("POST", self.url + "/api/admin/token",
                                                form={"username": self.username, "password": self.password})
        except OSError as e:
            raise PanelError(f"panel unreachable: {e}")
        if code != 200 or not isinstance(js, dict) or "access_token" not in js:
            raise PanelError(f"login failed ({code}): {str(js)[:200]}")
        self._token, self._token_at = js["access_token"], time.time()

    async def api(self, method, path, payload=None, ok=(200,)):
        """Returns parsed JSON; None for 404 when 404 is in ok."""
        for attempt in range(2):
            if not self._token or time.time() - self._token_at > 3000:
                await self._login()
            try:
                code, js = await httpc.json_request(method, self.url + path, payload,
                                                    headers={"Authorization": "Bearer " + self._token})
            except OSError as e:
                raise PanelError(f"panel unreachable: {e}")
            if code == 401 and attempt == 0:
                self._token = None
                continue
            if code in ok:
                return None if code == 404 else js
            detail = js.get("detail") if isinstance(js, dict) else js
            raise PanelError(f"{method} {path} ({code}): {str(detail)[:300]}")
        raise PanelError("unauthorized")

    # ---------- admins ----------
    async def admin_exists(self, name):
        js = await self.api("GET", "/api/admins?username=" + quote(name))
        items = js if isinstance(js, list) else (js or {}).get("admins", [])
        return any((a.get("username") or "").lower() == name.lower() for a in items)

    async def create_admin(self, name, password):
        return await self.api("POST", "/api/admin", {"username": name, "password": password, "is_sudo": False})

    # ---------- hosts (Host Settings: the address/SNI each inbound is shown with) ----------
    async def get_hosts(self):
        """{inbound tag: [host, …]} exactly as the panel keeps it."""
        js = await self.api("GET", "/api/hosts")
        return js if isinstance(js, dict) else {}

    async def set_hosts(self, hosts):
        """Replaces ALL hosts: always send back the full dict from get_hosts() with only your changes in it."""
        return await self.api("PUT", "/api/hosts", hosts)

    # ---------- users ----------
    async def inbounds(self):
        if not self._inbounds or time.time() - self._inbounds_at > 600:
            js = await self.api("GET", "/api/inbounds")
            self._inbounds = {proto: [i["tag"] for i in lst] for proto, lst in (js or {}).items() if lst}
            self._inbounds_at = time.time()
        return self._inbounds

    async def list_users(self, admin=None, page=500, max_users=50000):
        """Every user (only `admin`'s when the panel supports the filter). Returns a list of dicts."""
        out, offset = [], 0
        while offset < max_users:
            q = f"/api/users?offset={offset}&limit={page}" + (f"&admin={quote(admin)}" if admin else "")
            js = await self.api("GET", q)
            items = (js or {}).get("users", []) if isinstance(js, dict) else (js or [])
            out += items
            if len(items) < page:
                break
            offset += page
        return out

    async def get_user(self, username):
        return await self.api("GET", "/api/user/" + quote(username), ok=(200, 404))

    async def create_owned_user(self, admin, username, data_limit, note="", reset="day", expire=0):
        inb = await self.inbounds()
        if not inb:
            raise PanelError("panel has no inbounds")
        body = {"username": username, "proxies": {p: {} for p in inb}, "inbounds": inb, "data_limit": int(data_limit),
                "data_limit_reset_strategy": reset, "expire": int(expire or 0), "status": "active", "note": note}
        user = await self.api("POST", "/api/user", body)
        try:
            await self.api("PUT", f"/api/user/{quote(username)}/set-owner?admin_username={quote(admin)}")
        except PanelError as e:
            if "(404)" in str(e) and "admin" in str(e).lower():
                raise PanelError("admin not found")
            logging.warning("set-owner %s: %s", username, e)
        return await self.get_user(username) or user

    async def modify_user(self, username, **changes):
        return await self.api("PUT", "/api/user/" + quote(username), changes)

    async def delete_user(self, username):
        return await self.api("DELETE", "/api/user/" + quote(username))

    async def fetch_sub(self, path, user_agent=""):
        """GET the user's real subscription from the panel. Returns (code, headers, body)."""
        if not path.startswith("/"):
            path = "/" + path
        try:
            return await httpc.request("GET", self.url + path, headers={"User-Agent": user_agent or "v2rayNG/1.9.0"}, timeout=20)
        except OSError as e:
            raise PanelError(f"sub unreachable: {e}")
