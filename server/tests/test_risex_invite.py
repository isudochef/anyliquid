"""RISEx onboarding: our referral code unlocks a new wallet without asking for one."""

import asyncio
import dataclasses
import os
import tempfile
from types import SimpleNamespace as NS

os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "t.db"))

from app.venues import risex_api as R, risex_live  # noqa: E402

USER = {"id": 7, "address": "0xAbC0000000000000000000000000000000000001"}


def _driver(monkeypatch, house, verify_answers):
    """Driver with a fake RISEx: access turns on once a verify call succeeds."""
    d = risex_live.RisexDriver.__new__(risex_live.RisexDriver)
    d.access, state, posts, asks = {}, {"ok": False}, [], []
    monkeypatch.setattr(risex_live, "settings", dataclasses.replace(risex_live.settings, risex_invite_code=house))

    async def get(http, path, params=None):
        return {"has_access": state["ok"]}
    monkeypatch.setattr(R, "get", get)

    class Http:
        async def post(self, url, headers=None, json=None):
            posts.append(json)
            status, body = verify_answers[min(len(posts) - 1, len(verify_answers) - 1)]
            if status < 400:
                state["ok"] = True
            return NS(status_code=status, text=str(body), json=lambda: body)
    d.http = Http()

    class Job:
        async def ask(self, req):
            asks.append(req)
            return {"invite_code": "typedcode"} if req["kind"] == "input" else {"risex_invite": "0xsig"}
    return d, Job(), posts, asks


def test_house_code_unlocks_without_asking(monkeypatch):
    d, job, posts, asks = _driver(monkeypatch, "vtx6j3nx", [(200, {})])
    asyncio.run(d._ensure_access(job, USER))
    assert [a["kind"] for a in asks] == ["sign"]                       # no code prompt
    assert asks[0]["requests"][0]["message"] == R.INVITE_MESSAGE.format(code="vtx6j3nx")
    assert posts == [{"slug": "vtx6j3nx", "address": USER["address"].lower(), "signature": "0xsig"}]


def test_refused_house_code_falls_back_to_asking(monkeypatch):
    d, job, posts, asks = _driver(monkeypatch, "vtx6j3nx",
                                  [(400, {"error": {"code": "InvalidArgument"}}), (200, {})])
    asyncio.run(d._ensure_access(job, USER))
    assert [a["kind"] for a in asks] == ["sign", "input", "sign"]
    assert asks[1].get("error") is None                                # our failure isn't shown as theirs
    assert [p["slug"] for p in posts] == ["vtx6j3nx", "typedcode"]


def test_no_house_code_asks_as_before(monkeypatch):
    d, job, posts, asks = _driver(monkeypatch, "", [(200, {})])
    asyncio.run(d._ensure_access(job, USER))
    assert [a["kind"] for a in asks] == ["input", "sign"] and posts[0]["slug"] == "typedcode"


def test_wallet_with_access_is_left_alone(monkeypatch):
    d, job, posts, asks = _driver(monkeypatch, "vtx6j3nx", [(200, {})])

    async def get(http, path, params=None):
        return {"has_access": True}
    monkeypatch.setattr(R, "get", get)
    asyncio.run(d._ensure_access(job, USER))
    assert posts == [] and asks == []
