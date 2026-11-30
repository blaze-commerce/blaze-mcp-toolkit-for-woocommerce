"""OAuth 2.1 sign-in for the recommended MCP route (Enable Abilities for MCP), without a browser.

The smoke user signs in the way a person would: WordPress login with its own password, the site's
authorization endpoint, the consent screen ("Allow"), then the code exchange with PKCE. The
redirect URI is a loopback address the store's callback allowlist admits; the redirect itself is
never followed, the code is read from its Location header. Endpoints come from the MCP resource's
own discovery documents (RFC 9728 / RFC 8414 path-inserted metadata first), so a second
authorization server on the same site (for example Easy MCP AI's) is never picked by accident.

Nothing here prints or logs a credential, a code or a token.
"""

from __future__ import annotations

import base64
import hashlib
import html
import re
import secrets
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import parse_qs, urljoin, urlparse

import httpx

from redact import REDACTOR, ex


class OAuthError(RuntimeError):
    """Sign-in failed; the message never holds a secret."""


@dataclass
class Endpoints:
    resource: str
    issuer: str
    authorize: str
    token: str
    revoke: str | None
    source: str  # which discovery document named them


@dataclass
class Session:
    access_token: str
    refresh_token: str | None
    expires_in: int
    endpoints: Endpoints


def _well_known(base: str, name: str, path: str) -> str:
    """RFC 8414 / RFC 9728 path insertion: https://host/.well-known/<name><path>."""
    u = urlparse(base)
    return f"{u.scheme}://{u.netloc}/.well-known/{name}{path}"


def discover(mcp_url: str, client: httpx.Client) -> Endpoints:
    """Find the authorization server that protects this MCP resource."""
    path = urlparse(mcp_url).path.rstrip("/")
    prm_url = _well_known(mcp_url, "oauth-protected-resource", path)
    r = client.get(prm_url)
    if r.status_code != 200:
        # Fall back to the resource's own 401 challenge.
        ch = client.post(mcp_url, json={}, headers={"Accept": "application/json, text/event-stream"})
        m = re.search(r'resource_metadata="([^"]+)"', ch.headers.get("www-authenticate", ""))
        if not m:
            raise OAuthError(f"no protected-resource metadata for {path} (HTTP {r.status_code})")
        prm_url = m.group(1)
        r = client.get(prm_url)
    prm = r.json()
    if prm.get("resource", "").rstrip("/") != mcp_url.rstrip("/"):
        raise OAuthError(f"protected-resource metadata at {prm_url} describes {prm.get('resource')}, not this MCP route")
    issuer = (prm.get("authorization_servers") or [""])[0]
    if not issuer:
        raise OAuthError("protected-resource metadata names no authorization server")
    # Resource-scoped authorization-server metadata first (the library serves it for its own route),
    # then the issuer's own (RFC 8414 path insertion of the issuer path).
    candidates = [
        _well_known(issuer, "oauth-authorization-server", path),
        _well_known(issuer, "oauth-authorization-server", urlparse(issuer).path.rstrip("/")),
    ]
    for url in candidates:
        a = client.get(url)
        if a.status_code == 200 and "authorization_endpoint" in a.text:
            meta = a.json()
            return Endpoints(
                resource=prm["resource"],
                issuer=issuer,
                authorize=meta["authorization_endpoint"],
                token=meta["token_endpoint"],
                revoke=meta.get("revocation_endpoint"),
                source=url,
            )
    raise OAuthError("no authorization-server metadata found for the resource")


class _ConsentForm(HTMLParser):
    """Collects the consent form (the one carrying mcp_consent_nonce) and its fields."""

    def __init__(self) -> None:
        super().__init__()
        self.forms: list[dict] = []
        self._cur: dict | None = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self._cur = {"action": a.get("action", ""), "fields": {}, "buttons": []}
        elif self._cur is not None and tag in ("input", "button"):
            name = a.get("name")
            if not name:
                return
            if tag == "button" or a.get("type") == "submit":
                self._cur["buttons"].append((name, a.get("value", "")))
            else:
                self._cur["fields"][name] = a.get("value", "")

    def handle_endtag(self, tag):
        if tag == "form" and self._cur is not None:
            self.forms.append(self._cur)
            self._cur = None


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def sign_in(
    mcp_url: str,
    client_id: str,
    redirect_uri: str,
    *,
    login: str | None = None,
    password: str | None = None,
    session_cookie: tuple[str, str] | None = None,
    timeout: float = 60,
) -> Session:
    """Run the authorization-code + PKCE flow as the smoke user and return a token pair.

    The user is signed in either with a WordPress session cookie minted on the store for this run
    (`session_cookie`, used when the login form sits behind a bot challenge) or through the login
    form with `login` / `password`.
    """
    site = f"{urlparse(mcp_url).scheme}://{urlparse(mcp_url).netloc}"
    with httpx.Client(follow_redirects=False, timeout=timeout, headers={"User-Agent": "blzmcp-api-smoke/1.0"}) as c:
        ep = discover(mcp_url, c)

        # 1. A signed-in WordPress session.
        if session_cookie is not None:
            c.cookies.set(session_cookie[0], session_cookie[1], domain=urlparse(site).hostname, path="/")
        else:
            if not (login and password):
                raise OAuthError("no session cookie and no login/password for the smoke user")
            c.get(f"{site}/wp-login.php")
            c.cookies.set("wordpress_test_cookie", "WP Cookie check", domain=urlparse(site).hostname)
            r = c.post(
                f"{site}/wp-login.php",
                data={"log": login, "pwd": password, "wp-submit": "Log In", "testcookie": "1", "redirect_to": f"{site}/wp-admin/"},
            )
            if r.status_code not in (302, 303) or not any(k.startswith("wordpress_logged_in") for k in c.cookies.keys()):
                raise OAuthError(f"WordPress login failed for the smoke user (HTTP {r.status_code})")

        # 2. Authorization request; follow same-site redirects until the consent screen.
        verifier, challenge = _pkce()
        REDACTOR.register(verifier)
        state = secrets.token_urlsafe(24)
        params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
            "scope": "mcp",
            "resource": ep.resource,
        }
        r = c.get(ep.authorize, params=params)
        page_url = str(r.url)
        for _ in range(6):
            if r.status_code in (301, 302, 303, 307, 308):
                loc = urljoin(page_url, r.headers.get("location", ""))
                if loc.startswith(redirect_uri):
                    raise OAuthError(f"authorization returned to the client without consent: {_redirect_error(loc)}")
                if urlparse(loc).netloc != urlparse(site).netloc:
                    raise OAuthError("authorization redirected off-site")
                page_url = loc
                r = c.get(loc)
                continue
            break
        if r.status_code != 200:
            raise OAuthError(f"authorization screen answered HTTP {r.status_code}: {_text_excerpt(r.text)}")
        parser = _ConsentForm()
        parser.feed(r.text)
        form = next((f for f in parser.forms if "mcp_consent_nonce" in f["fields"]), None)
        if form is None:
            raise OAuthError(f"no consent form on the authorization screen: {_text_excerpt(r.text)}")

        # 3. Consent: Allow.
        data = dict(form["fields"])
        data["mcp_action"] = "allow"
        action = urljoin(page_url, html.unescape(form["action"])) if form["action"] else page_url
        r = c.post(action, data=data, headers={"Referer": page_url})
        loc = r.headers.get("location", "")
        if r.status_code not in (302, 303) or not loc.startswith(redirect_uri):
            raise OAuthError(f"consent did not return a code (HTTP {r.status_code}): {_text_excerpt(r.text)}")
        q = parse_qs(urlparse(loc).query)
        if q.get("state", [""])[0] != state:
            raise OAuthError("state mismatch on the authorization response")
        if "code" not in q:
            raise OAuthError(f"authorization denied: {_redirect_error(loc)}")
        REDACTOR.register(q["code"][0])

        # 4. Code exchange with the PKCE verifier (public client).
        t = c.post(
            ep.token,
            data={
                "grant_type": "authorization_code",
                "code": q["code"][0],
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "code_verifier": verifier,
                "resource": ep.resource,
            },
        )
        if t.status_code != 200:
            raise OAuthError(f"token endpoint answered HTTP {t.status_code}: {_json_error(t)}")
        tok = t.json()
        REDACTOR.register(tok.get("access_token"))
        REDACTOR.register(tok.get("refresh_token"))
        if tok.get("token_type", "").lower() != "bearer" or not tok.get("access_token"):
            raise OAuthError("token endpoint returned no bearer access token")
        return Session(tok["access_token"], tok.get("refresh_token"), int(tok.get("expires_in", 0)), ep)


def revoke(session: Session, client_id: str, timeout: float = 30) -> int | None:
    """Revoke the refresh token (ends the MCP session on the site). Returns the HTTP status."""
    if not session.endpoints.revoke or not session.refresh_token:
        return None
    r = httpx.post(
        session.endpoints.revoke,
        data={"token": session.refresh_token, "token_type_hint": "refresh_token", "client_id": client_id},
        timeout=timeout,
    )
    return r.status_code


def _redirect_error(loc: str) -> str:
    q = parse_qs(urlparse(loc).query)
    return ex(f"{q.get('error', ['?'])[0]} {q.get('error_description', [''])[0]}".strip(), 120)


def _json_error(r: httpx.Response) -> str:
    try:
        d = r.json()
        return ex(f"{d.get('error')} {d.get('error_description', '')}".strip(), 120)
    except ValueError:
        return _text_excerpt(r.text)


def _text_excerpt(text: str, n: int = 80) -> str:
    """Tags stripped, the whole text redacted, then cut."""
    t = re.sub(r"<[^>]+>", " ", text or "")
    return ex(re.sub(r"\s+", " ", html.unescape(t)).strip(), n)
