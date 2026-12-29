"""Relay quote door: a throttled quote is asked again, never failed at once."""

import asyncio
import os
import tempfile

os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "t.db"))

from app import rails, relay  # noqa: E402
from app.venues import pacifica_live  # noqa: E402

THROTTLE = (429, {"message": "You reached the rate limit for quotes without an API key.",
                  "errorCode": "RATE_LIMITED"})
GOOD = (200, {"steps": [], "details": {"currencyOut": {"amountFormatted": "9.9", "amount": "9900000"},
                                       "timeEstimate": 3}, "fees": {}})


class _Resp:
    def __init__(self, status, body, headers=None):
        self.status_code, self._body, self.headers, self.text = status, body, headers or {}, str(body)

    def json(self):
        if self._body is None:
            raise ValueError("not json")
        return self._body


def _wire(monkeypatch, answers):
    """Fake Relay: answers in order (the last one repeats). Returns (calls, sleeps)."""
    calls, sleeps = [], []

    class Client:
        def __init__(self, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False

        async def post(self, url, json=None, headers=None):
            calls.append((url, json, headers))
            a = answers[min(len(calls) - 1, len(answers) - 1)]
            return _Resp(*a)

    async def nap(s):
        sleeps.append(s)

    monkeypatch.setattr(relay.httpx, "AsyncClient", Client)
    monkeypatch.setattr(relay.asyncio, "sleep", nap)
    monkeypatch.setattr(relay, "_limited_at", 0.0)
    return calls, sleeps


def test_throttled_quote_is_asked_again(monkeypatch):
    calls, sleeps = _wire(monkeypatch, [THROTTLE, THROTTLE, GOOD])
    status, d = asyncio.run(relay.quote({"amount": "1"}))
    assert status == 200 and "steps" in d
    assert len(calls) == 3 and sleeps == [2, 4]


def test_throttle_that_never_lifts_ends_with_a_plain_message(monkeypatch):
    calls, sleeps = _wire(monkeypatch, [THROTTLE])
    status, d = asyncio.run(relay.quote({"amount": "1"}))
    assert status == 429 and d["message"] == relay.BUSY
    assert len(calls) == len(relay.RETRY_WAITS_S) + 1 and sleeps == list(relay.RETRY_WAITS_S)
    assert "API key" not in d["message"] and "POST /quote" not in d["message"]


def test_other_errors_are_not_retried(monkeypatch):
    calls, sleeps = _wire(monkeypatch, [(400, {"message": "amount too low", "errorCode": "AMOUNT_TOO_LOW"})])
    status, d = asyncio.run(relay.quote({"amount": "1"}))
    assert status == 400 and d["message"] == "amount too low"
    assert len(calls) == 1 and sleeps == []


def test_estimates_give_up_at_once_and_stay_away(monkeypatch):
    calls, sleeps = _wire(monkeypatch, [THROTTLE])
    status, _ = asyncio.run(relay.quote({"amount": "1"}, patient=False))
    assert status == 429 and len(calls) == 1 and sleeps == []
    status, _ = asyncio.run(relay.quote({"amount": "1"}, patient=False))     # inside the cooldown
    assert status == 429 and len(calls) == 1                                 # Relay was not asked
    # a real transfer still goes through the door during the cooldown
    calls2, _ = _wire(monkeypatch, [GOOD])
    monkeypatch.setattr(relay, "_limited_at", relay.time.time())
    status, _ = asyncio.run(relay.quote({"amount": "1"}))
    assert status == 200 and len(calls2) == 1


def test_retry_after_header_is_honoured(monkeypatch):
    calls, sleeps = _wire(monkeypatch, [(429, THROTTLE[1], {"retry-after": "7"}), GOOD])
    status, _ = asyncio.run(relay.quote({"amount": "1"}))
    assert status == 200 and sleeps == [7.0]


def test_non_json_answer_does_not_crash(monkeypatch):
    _wire(monkeypatch, [(502, None)])
    status, d = asyncio.run(relay.quote({"amount": "1"}))
    assert status == 502 and "message" in d


def test_api_key_is_sent_when_set(monkeypatch):
    calls, _ = _wire(monkeypatch, [GOOD])
    import dataclasses
    monkeypatch.setattr(relay, "settings", dataclasses.replace(relay.settings, relay_api_key="k123"))
    asyncio.run(relay.quote({"amount": "1"}))
    assert calls[0][2] == {"x-api-key": "k123"}


def test_pacifica_exit_quote_survives_a_throttle(monkeypatch):
    """The failure from 2026-12-29: money already in the Solana wallet, quote throttled."""
    calls, sleeps = _wire(monkeypatch, [THROTTLE, GOOD])
    d = asyncio.run(pacifica_live.relay_exit_quote("So1owner", "0x" + "1" * 40, 7_650_000))
    assert "steps" in d and len(calls) == 2 and sleeps == [2]


def test_fee_estimate_falls_back_when_throttled(monkeypatch):
    calls, sleeps = _wire(monkeypatch, [THROTTLE])
    rails._cache.clear()
    assert asyncio.run(rails._relay_cost("hyperliquid", 50)) is None      # caller uses its model fee
    assert len(calls) == 1 and sleeps == []
