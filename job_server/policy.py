"""The server's usage policy for AI agents, and who has confirmed reading it.

An administrator may name a policy page (``policy_url``). The server fetches it,
keeps the last copy it got, and asks every job submitted through Job Manager's
Local API (the ``X-Job-Origin: local-api`` header) for a confirmation of that
copy no older than ``policy_ack_hours``. A client confirms by reading
``GET /policy`` and sending back the copy's SHA-256 to ``POST /policy/ack``.

This is a reminder for honest clients, not a security boundary: the server
cannot tell an agent from a person, nor whether the page was actually read.
"""

import hashlib
import html.parser
import time
import urllib.request

from .errors import reject

#: How long a fetched copy is used before the next submission or read tries
#: to fetch the page again. A failed fetch keeps the last copy.
REFRESH_SECONDS = 3600
MAX_BYTES = 2 * 1024 * 1024
TIMEOUT_SECONDS = 10
LOCAL_API_ORIGIN = "local-api"


class _Text(html.parser.HTMLParser):
    """Visible text of an HTML page, one block per line."""

    BLOCKS = {"p", "div", "li", "dt", "dd", "tr", "h1", "h2", "h3", "h4", "br", "article", "section"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip += 1
        elif tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.skip = max(0, self.skip - 1)
        elif tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)

    def text(self):
        lines = (" ".join(line.split()) for line in "".join(self.parts).splitlines())
        return "\n".join(line for line in lines if line)


def page_text(content, content_type):
    text = content.decode("utf-8", errors="replace")
    if "html" not in content_type.lower():
        return text
    parser = _Text()
    parser.feed(text)
    parser.close()
    return parser.text()


def fetch(url):
    """(content, content type) of the policy page."""
    request = urllib.request.Request(url, headers={"User-Agent": "moleditpy-job-server"})
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:  # noqa: S310 (http/https checked in settings)
        content = response.read(MAX_BYTES + 1)
        if len(content) > MAX_BYTES:
            raise ValueError("Policy page is larger than 2 MiB")
        return content, response.headers.get("Content-Type", "")


class Policy:
    def __init__(self, db, settings, fetcher=fetch):
        self.db, self.settings, self.fetcher = db, settings, fetcher

    def _meta(self, key):
        row = self.db.one("SELECT value FROM metadata WHERE key=?", (key,))
        return row["value"] if row else None

    @property
    def enabled(self):
        return bool(self.settings.policy_url)

    def current(self, refresh=True):
        """The copy in use: {url, sha256, fetched_at, text}, or None if never fetched."""
        if not self.enabled:
            return None
        fetched_at = float(self._meta("policy_fetched_at") or 0)
        same_url = self._meta("policy_url") == self.settings.policy_url
        if refresh and (not same_url or time.time() - fetched_at >= REFRESH_SECONDS):
            self.refresh()
        if self._meta("policy_url") != self.settings.policy_url:
            return None
        return {
            "url": self.settings.policy_url,
            "sha256": self._meta("policy_sha256"),
            "fetched_at": float(self._meta("policy_fetched_at")),
            "ack_hours": self.settings.policy_ack_hours,
            "text": self._meta("policy_text"),
        }

    def refresh(self):
        """Fetch the page outside any database lock; keep the last copy on failure."""
        try:
            content, content_type = self.fetcher(self.settings.policy_url)
            text = page_text(content, content_type)
        except Exception as exc:  # network, HTTP or decoding: the old copy stays in use
            with self.db.transaction() as c:
                self.db.event(c, "policy_fetch_failed", url=self.settings.policy_url,
                              error=type(exc).__name__)
            return False
        digest = hashlib.sha256(content).hexdigest()
        with self.db.transaction() as c:
            changed = self._meta("policy_sha256") != digest
            for key, value in (
                ("policy_url", self.settings.policy_url),
                ("policy_sha256", digest),
                ("policy_text", text),
                ("policy_fetched_at", str(time.time())),
            ):
                c.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES (?,?)", (key, value))
            if changed:
                self.db.event(c, "policy_changed", url=self.settings.policy_url, sha256=digest)
        return True

    def acknowledge(self, principal, digest):
        policy = self.current()
        if policy is None:
            reject(503, "policy_unavailable", "The server could not fetch its policy page yet")
        if digest != policy["sha256"]:
            reject(409, "policy_changed",
                   f"The policy changed; read GET /api/v1/policy again ({policy['url']})")
        with self.db.transaction() as c:
            c.execute(
                "INSERT OR REPLACE INTO policy_acks(user_id,device_id,sha256,acked_at) VALUES (?,?,?,?)",
                (principal["user_id"], principal["device_id"] or "", digest, time.time()),
            )
            self.db.event(c, "policy_acknowledged", principal["user_id"],
                          device_id=principal["device_id"], sha256=digest)
        return {"sha256": digest, "valid_hours": self.settings.policy_ack_hours}

    def require(self, principal):
        """Refuse a Local API submission without a recent confirmation of the current copy."""
        if not self.enabled:
            return
        policy = self.current()
        if policy is None:
            reject(503, "policy_unavailable",
                   f"The server could not fetch its policy page ({self.settings.policy_url}); "
                   "Local API submissions wait until it can")
        row = self.db.one(
            "SELECT sha256,acked_at FROM policy_acks WHERE user_id=? AND device_id=?",
            (principal["user_id"], principal["device_id"] or ""),
        )
        fresh = time.time() - self.settings.policy_ack_hours * 3600
        if not row or row["sha256"] != policy["sha256"] or row["acked_at"] < fresh:
            reject(
                428, "policy_ack_required",
                f"Read this server's policy ({policy['url']}, GET /api/v1/policy) and confirm it "
                f"with POST /api/v1/policy/ack before submitting through the Local API. "
                f"A confirmation lasts {self.settings.policy_ack_hours} hours and ends when the "
                "policy changes.",
            )
