"""One redaction boundary for everything the smoke writes or prints.

Every credential the run uses is registered here in memory (provider keys and store credentials from
the environment, plus what the run mints: OAuth tokens, the WordPress session cookie). Transcripts,
results, the receipt, console lines and exception text all pass through `scrub` / `text` before they
leave the process. Credential-bearing fields are dropped by name whatever their value.
"""

from __future__ import annotations

import os
import re

# Field names whose values are always replaced, whatever they hold.
CRED_KEYS = {
    "authorization", "authorization_token", "headers", "cookie", "set-cookie", "password", "pwd",
    "access_token", "refresh_token", "api_key", "x-api-key", "client_secret", "code_verifier", "secret",
}
# Environment variables whose values are credentials.
ENV_SECRET = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASS|COOKIE)$", re.I)
JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
MARK = "[redacted]"


class Redactor:
    def __init__(self) -> None:
        self._secrets: set[str] = set()

    def register(self, value: str | None) -> None:
        """Register a credential value (ignored when short enough to collide with ordinary text)."""
        if value and len(value) >= 8:
            self._secrets.add(value)
            # A secret can also travel percent-encoded (a cookie's "|" separators).
            self._secrets.add(value.replace("|", "%7C"))

    def register_env(self, environ=None) -> None:
        for k, v in (environ or os.environ).items():
            if ENV_SECRET.search(k):
                self.register(v)

    @property
    def values(self) -> list[str]:
        return sorted(self._secrets, key=len, reverse=True)

    def text(self, s: str) -> str:
        if not isinstance(s, str):
            return s
        for v in self.values:
            if v in s:
                s = s.replace(v, MARK)
        return JWT.sub(MARK, s)

    def scrub(self, obj):
        if isinstance(obj, dict):
            return {k: (MARK if str(k).lower() in CRED_KEYS else self.scrub(v)) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [self.scrub(v) for v in obj]
        if isinstance(obj, str):
            return self.text(obj)
        return obj

    def count_in(self, text: str) -> int:
        """How many registered values (or JWT-shaped strings) a written file still holds."""
        return sum(text.count(v) for v in self.values) + len(JWT.findall(text))


REDACTOR = Redactor()


def ex(text, n: int, tail: bool = False) -> str:
    """An excerpt of untrusted text: the whole text is redacted first, then cut (never the other way round)."""
    t = REDACTOR.text(str(text or ""))
    return t[-n:] if tail else t[:n]


def say(msg: str) -> None:
    """The only way the smoke prints: through the redactor."""
    print(REDACTOR.text(msg), flush=True)
