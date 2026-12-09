"""HTTP client for the factory simulator with timeouts and retries (idempotent GETs and dry runs only are retried)."""
import time

import httpx

from .config import settings


class SimError(Exception):
    pass


class SimClient:
    def __init__(self, base=None):
        self.base = (base or settings.SIM_URL).rstrip("/")
        self.http = httpx.Client(timeout=settings.SIM_TIMEOUT_S)

    def _call(self, method, path, body=None, retry=True):
        tries = settings.SIM_RETRIES if retry else 1
        last = None
        for i in range(tries):
            try:
                r = self.http.request(method, self.base + path, json=body)
                if r.status_code >= 500:
                    raise SimError(f"{r.status_code} {r.text[:200]}")
                data = r.json()
                if r.status_code >= 400:
                    raise SimError(data.get("error") if isinstance(data, dict) else r.text[:200])
                return data
            except (httpx.TransportError, SimError) as e:
                last = e
                if isinstance(e, SimError) and "50" not in str(e)[:3]:
                    raise
                time.sleep(0.3 * (2 ** i))
        raise SimError(f"simulator unreachable: {last}")

    def master(self): return self._call("GET", "/master")
    def briefing(self): return self._call("GET", "/briefing")
    def report(self): return self._call("GET", "/report")
    def clock(self): return self._call("GET", "/clock")
    def dry_run(self, plan): return self._call("POST", "/plan?dry_run=1", plan)
    def commit(self, plan): return self._call("POST", "/plan", plan, retry=False)   # never retried: not idempotent
    def reset(self, scenario): return self._call("POST", "/reset", {"scenario": scenario}, retry=False)
    def inject(self, event): return self._call("POST", "/inject", event, retry=False)
    def set_clock(self, body): return self._call("POST", "/clock", body, retry=False)
    def skip(self): return self._call("POST", "/clock/skip", {}, retry=False)
