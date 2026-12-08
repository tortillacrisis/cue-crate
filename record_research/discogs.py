"""A budgeted GET-only Discogs boundary. No provider writes are implemented."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .core import identifier


class ResearchError(ValueError):
    pass


class BudgetReached(ResearchError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward a credential to an unexpected redirect target.
        return None


def read_token(token_file=None, cue_crate_owner=None):
    """Explicit file, environment, then local stores. Never accepts token text as a CLI argument."""
    if token_file:
        token = Path(token_file).expanduser().read_text(encoding="utf-8").strip()
        if not token:
            raise ResearchError("The supplied token file is empty")
        return token
    if os.getenv("DISCOGS_TOKEN"):
        return os.environ["DISCOGS_TOKEN"].strip()
    base = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
    paths = [base / "record-research" / "discogs-token"]
    services = ["record-research.discogs-token"]
    if cue_crate_owner:
        identifier(cue_crate_owner)
        paths = [base / "cue-crate" / ("discogs-token-" + cue_crate_owner),
                 base / "cue-crate" / "discogs-token", *paths]
        services = ["cue-crate.discogs-token." + cue_crate_owner, "cue-crate.discogs-token", *services]
    for path in paths:
        if path.is_file() and (token := path.read_text(encoding="utf-8").strip()):
            return token
    if sys.platform == "darwin":
        for service in services:
            result = subprocess.run(["security", "find-generic-password", "-s", service, "-w"],
                                    capture_output=True, text=True, check=False)
            if result.returncode == 0 and result.stdout.strip():
                return result.stdout.strip()
    raise ResearchError("No Discogs token found. See record_research/README.md; never paste credentials into a brief or chat.")


class DiscogsClient:
    def __init__(self, token, max_requests=60, interval=1.3, opener=None):
        self._token = token
        self.max_requests = max_requests
        self.calls = 0
        self.interval = max(1.3, interval)
        self._last = 0.0
        self._open = opener or build_opener(NoRedirect()).open

    def get(self, path, parameters=None):
        if not re.fullmatch(r"/(?:users/[A-Za-z0-9_.-]+/inventory|releases/[1-9][0-9]*|marketplace/listings/[1-9][0-9]*)", path):
            raise ResearchError("This research client permits only inventory, release and listing GET endpoints")
        if self.calls >= self.max_requests:
            raise BudgetReached("Per-run request budget reached; checkpoint saved. Resume explicitly to spend another run's budget.")
        delay = self.interval - (time.monotonic() - self._last)
        if delay > 0:
            time.sleep(delay)
        self._last = time.monotonic()
        self.calls += 1
        url = "https://api.discogs.com" + path
        if parameters:
            url += "?" + urlencode(parameters)
        request = Request(url, method="GET", headers={"Authorization": "Discogs token=" + self._token,
                          "User-Agent": "CueCrate-RecordResearch/0.1 (read-only local record research)",
                          "Accept": "application/json"})
        try:
            with self._open(request, timeout=30) as response:
                data = json.loads(response.read().decode("utf-8"))
            if not isinstance(data, dict):
                raise ResearchError("Discogs returned an unexpected response shape")
            return data
        except HTTPError as exc:
            # Do not log request headers, response bodies, or third-party HTML.
            code = exc.code
            exc.close()
            if code == 429:
                raise BudgetReached("Discogs rate limited the request; checkpoint saved. Wait before resuming.") from None
            raise ResearchError(f"Discogs GET failed with HTTP {code}; response body withheld") from None
        except (URLError, TimeoutError, OSError):
            raise ResearchError("Discogs network request failed; connection details withheld") from None
        except (ValueError, UnicodeError):
            raise ResearchError("Discogs returned invalid JSON; response body withheld") from None
