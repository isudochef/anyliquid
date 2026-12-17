"""Trade / close / withdraw jobs.

A trade is: [onboard] -> [fund] -> [onboard] -> order, where each bracketed
step only appears when needed and onboarding goes before funding only for
venues that require it (Aster: the agent must exist to read the balance).

    1. lock     per-user funding lock; re-quote inside it, so the plan uses the
                balances previous jobs left behind (no double spend)
    2. reserve  earmark `send` from cash before anything is signed
    3. fund     venue driver moves the money (Relay intent / bridge / intent
                address); the reservation turns into an in-transit move the
                moment the transaction is sent; returns once credited
    4. onboard  one-time: user's wallet delegates a trade-only key
    5. order    venue driver places the order with that key; fill is recorded

When a step needs the user's wallet (EIP-712, personal_sign, Solana message or
transaction, Arbitrum transactions) the job parks in `action_required`; the
browser's job driver performs it with the embedded wallet and posts results.
Paper mode runs the same pipeline against the paper broker and still collects
real signatures for onboarding consent.
"""

import asyncio
import json
import logging
import secrets
import time
import traceback

from eth_account import Account
from eth_account.messages import encode_defunct

from . import cash, history, maintenance, minimums, rails, router, tpsl
from .accounts import Accounts
from .auth import encrypt, new_agent_key
from .config import settings
from .db import db
from .venues.driver import DepositFailed, FundCtx, new_exit_group
from .venues.registry import VENUES

log = logging.getLogger("jobs")


def _plain(e: Exception) -> str:
    """TP/SL failure for the progress screen: our own messages as they are,
    an exchange's reply shortened."""
    if isinstance(e, JobFailed):
        return str(e)
    return f"Couldn't set take profit / stop loss: {str(e)[:140]}"
ACTION_TIMEOUT_S = 600


class Paused(Exception):
    """New jobs refused while a deploy is pending (maintenance.py)."""


class JobFailed(Exception):
    pass


class Job:
    def __init__(self, user: dict, kind: str, params: dict):
        self.id = secrets.token_hex(8)
        self.user, self.kind, self.params = user, kind, params
        self.status = "running"
        self.steps: list[dict] = []
        self.action: dict | None = None
        self.result: dict | None = None
        self.error: str | None = None
        self._action_future: asyncio.Future | None = None
        self.created_at = time.time()

    def to_dict(self) -> dict:
        return {"id": self.id, "kind": self.kind, "status": self.status, "params": self.params,
                "steps": self.steps, "action": self.action, "result": self.result,
                "error": self.error, "created_at": self.created_at}

    def save(self) -> None:
        db.x("INSERT OR REPLACE INTO jobs(id, user_id, kind, status, data, created_at, updated_at) "
             "VALUES (?,?,?,?,?,?,?)", (self.id, self.user["id"], self.kind, self.status,
                                        json.dumps(self.to_dict(), default=str),
                                        self.created_at, time.time()))

    def step(self, sid: str, label: str, eta_s: float | None = None) -> dict:
        s = {"id": sid, "label": label, "status": "pending", "detail": None, "eta_s": eta_s,
             "started_at": None, "done_at": None}
        self.steps.append(s)
        return s

    def start(self, s: dict, detail: str | None = None):
        s.update(status="running", started_at=time.time(), detail=detail)
        self.save()

    def done(self, s: dict, detail: str | None = None):
        s.update(status="done", done_at=time.time(), detail=detail or s["detail"])
        self.save()

    async def ask(self, action: dict) -> dict:
        """Park until the browser performs a wallet action and posts results.
        Steps running side by side take turns: one prompt at a time."""
        if not hasattr(self, "_ask_lock"):
            self._ask_lock = asyncio.Lock()
        async with self._ask_lock:
            return await self._ask(action)

    async def _ask(self, action: dict) -> dict:
        self._action_future = asyncio.get_running_loop().create_future()
        self.action, self.status = action, "action_required"
        self.save()
        try:
            res = await asyncio.wait_for(self._action_future, ACTION_TIMEOUT_S)
        except asyncio.TimeoutError:
            raise JobFailed("timed out waiting for wallet")
        finally:
            self.action, self.status = None, "running"
            self.save()
        if res.get("error"):
            raise JobFailed(f"wallet: {res['error']}")
        return res.get("results") or {}

    def resolve(self, payload: dict) -> None:
        if not self._action_future or self._action_future.done():
            raise ValueError("job is not waiting for an action")
        self._action_future.set_result(payload)


class JobRunner:
    def __init__(self, acc: Accounts):
        self.acc = acc
        self.jobs: dict[str, Job] = {}

    def active_ids(self) -> set[str]:
        return {j.id for j in self.jobs.values() if j.status in ("running", "action_required")}

    def get(self, job_id: str, user: dict) -> Job:
        j = self.jobs.get(job_id)
        if not j or j.user["id"] != user["id"]:
            raise KeyError(job_id)
        return j

    def lookup(self, job_id: str, user: dict) -> dict:
        """A live job, or the saved copy of one from before a restart. A saved
        job still marked running was cut off by the restart: report it failed."""
        try:
            return self.get(job_id, user).to_dict()
        except KeyError:
            pass
        row = db.one("SELECT data FROM jobs WHERE id=? AND user_id=?", (job_id, user["id"]))
        if not row:
            raise KeyError(job_id)
        d = json.loads(row["data"])
        if d.get("status") in ("running", "action_required"):
            d["status"], d["action"] = "failed", None
            d["error"] = ("Interrupted by a server restart. Any money already moved is safe "
                          "and shows in your portfolio.")
            for st in d.get("steps") or []:
                if st.get("status") in ("running", "pending"):
                    st["status"] = "failed"
            db.x("UPDATE jobs SET status='failed', data=?, updated_at=? WHERE id=?",
                 (json.dumps(d, default=str), time.time(), job_id))
        return d

    def submit(self, user: dict, kind: str, params: dict) -> Job:
        if maintenance.paused():
            raise Paused(maintenance.MESSAGE)
        j = Job(user, kind, params)
        self.jobs[j.id] = j
        j.save()
        asyncio.create_task(self._run(j))
        return j

    async def _run(self, j: Job) -> None:
        try:
            fn = {"trade": self._trade, "close": self._close, "withdraw": self._withdraw,
                  "tpsl": self._tpsl_job}[j.kind]
            try:
                j.result = await fn(j)
            finally:
                if j.params.get("venue"):
                    cash.release_venue(j.user["id"], j.params["venue"], j.id)
            j.status = "done"
        except (JobFailed, DepositFailed) as e:
            j.status, j.error = "failed", str(e)
        except Exception as e:
            log.error("job %s crashed: %s", j.id, traceback.format_exc())
            j.status, j.error = "failed", f"{type(e).__name__}: {e}"
        self.acc.forget(j.user["id"])        # balances changed: next preview reads fresh
        for s in j.steps:
            if s["status"] in ("running", "pending"):
                s["status"] = "failed" if j.status == "failed" else "done"
        j.save()

    # ==== trade ==========================================================
    async def _trade(self, j: Job) -> dict:
        """Trade on the chosen (or cheapest) exchange. If the exchange says the
        order is too small, remember its minimum (minimums.py) and, unless the
        user picked that exchange, retry once on the next cheapest one."""
        p = j.params
        picked = p.get("venue")
        if p.get("tp") or p.get("sl"):           # bad levels fail here, before money moves
            a = self.acc.hub.asset(p["asset"])
            mark = (self.acc.hub.mark(p["asset"], picked) if picked else None) or \
                next((vm.mark for vm in (a.markets.values() if a else []) if vm.mark), None)
            if mark:
                bad = tpsl.validate("long" if p["side"] == "buy" else "short", mark, p.get("tp"), p.get("sl"))
                if bad:
                    raise JobFailed(bad)
        for attempt in (1, 2):
            out = await self._trade_once(j, picked, "" if attempt == 1 else "_2")
            if "error" not in out:
                return out
            venue, err, s_ord = out["venue"], out["error"], out["step"]
            if not minimums.is_too_small(err):
                raise JobFailed(f"order rejected: {err}")
            minimums.learn(venue, p["asset"], err, out["notional"])
            if picked or attempt == 2:
                raise JobFailed(f"order rejected: {err}")
            # money already moved there stays as free balance; the next quote
            # skips this exchange for this size and can pull from it if needed
            s_ord["status"], s_ord["detail"] = "failed", f"Too small for {VENUES[venue].name}: trying the next cheapest"
            cash.release_venue(j.user["id"], venue, j.id)
            j.params["venue"] = None
            j.save()
        raise JobFailed("order rejected")       # unreachable

    async def _trade_once(self, j: Job, picked: str | None, tag: str) -> dict:
        p, user = j.params, j.user
        async with cash.funding_lock(user["id"]):
            q = await router.quote(self.acc, user, p["asset"], p["side"], p["margin"], p["leverage"],
                                   need_tpsl=bool(p.get("tp") or p.get("sl")))
            venue = picked or q["best"]
            if not venue:
                raise JobFailed(next((f"{x['venue_name']}: {x['reason']}" for x in q["routes"] if x.get("reason")),
                                     f"no exchange can take this {p['asset']} order"))
            r = next((x for x in q["routes"] if x["venue"] == venue), None)
            if not r:
                raise JobFailed(f"{p['asset']} has no route on {venue}")
            if not r["feasible"]:
                raise JobFailed(f"{VENUES[venue].name}: {r['reason']}")
            j.params["venue"] = venue
            cash.hold_venue(user["id"], venue, j.id, r["margin_needed"])   # until the order is out
            name = VENUES[venue].name
            early = settings.live and r["needs_onboarding"] and \
                self.acc.driver(venue).onboard_before_funding
            s_onb_early = j.step("onboard" + tag, f"Enabling trading on {name}") if early else None
            s_pulls = [(j.step(f"pull_{src['venue']}{tag}", f"Moving ${src['send']:,.2f} from "
                                                       f"{src['name']} to cash", src["eta_s"]), src)
                       for src in r.get("sources") or []] if r["shortfall"] > 0 else []
            s_fund = j.step("fund" + tag, f"Preparing your account on {name}",
                            r["rail"]["eta_s"] if r["rail"] else None) if r["shortfall"] > 0 else None
            s_onb = j.step("onboard" + tag, f"Enabling trading on {name}") \
                if r["needs_onboarding"] and not early else None
            s_ord = j.step("order" + tag, f"{'Long' if p['side'] == 'buy' else 'Short'} {p['asset']} "
                                    f"{p['leverage']:g}x on {name}")
            j.save()
            if s_onb_early:
                await self._onboard(j, s_onb_early, venue)
            for s_pull, src in s_pulls:
                await self._exit(j, s_pull, src["venue"], src["send"], src["fee_in"],
                                 src.get("fee_on_top", 0.0))
            if s_fund:
                await self._fund(j, s_fund, venue, r["rail"])
        if s_onb:
            await self._onboard(j, s_onb, venue)
        before = await self.acc.venue_state(user, venue)
        had_position = any(x.asset == p["asset"] for x in before.positions)
        if not had_position:
            # a TP/SL left from an earlier position on this market could close this one
            try:
                await self._tpsl_clear(user, venue, p["asset"])
            except Exception as e:
                log.warning("clear leftover TP/SL %s %s: %s", venue, p["asset"], e)
        j.start(s_ord, "Placing order")
        fill = await self._place(user, venue, p["asset"], p["side"], r["qty"], p["leverage"], False)
        self._record_order(user, j, venue, p["asset"], p["side"], fill, False, p["leverage"])
        if not fill.ok:
            return {"venue": venue, "error": fill.error or "", "step": s_ord, "notional": r["notional"]}
        j.done(s_ord, f"Filled {fill.size:.6g} @ {fill.avg_px:,.6g}")
        out = {"venue": venue, "size": fill.size, "avg_px": fill.avg_px,
               "fee": fill.fee + fill.builder_fee, "notional": fill.size * fill.avg_px}
        tp, sl = p.get("tp"), p.get("sl")
        old = tpsl.get(user["id"], venue, p["asset"]) if had_position else None
        if not (tp or sl) and old and venue in tpsl.REAPPLY_ON_ADD:
            tp, sl = old["tp"], old["sl"]       # fixed-size / per-trade TP/SL: cover the new size
        if tp or sl:
            s_t = j.step("tpsl" + tag, "Setting take profit / stop loss")
            j.start(s_t)
            try:
                j.done(s_t, await self._tpsl_place(user, venue, p["asset"], tp, sl, j))
            except Exception as e:
                # the position is open either way: say so plainly, don't fail the trade
                s_t["status"], s_t["detail"] = "failed", _plain(e)
                out["tpsl_error"] = _plain(e)
        return out

    # ==== TP/SL (app/tpsl.py) ============================================
    async def _tpsl_job(self, j: Job) -> dict:
        """Set, change or remove TP/SL on an open position."""
        p, user = j.params, j.user
        venue, asset, tp, sl = p["venue"], p["asset"], p.get("tp"), p.get("sl")
        if not tpsl.supported(venue, settings.live):
            raise JobFailed(f"take profit / stop loss isn't available on {VENUES[venue].name} yet")
        s = j.step("tpsl", "Removing take profit / stop loss" if not (tp or sl)
                   else "Setting take profit / stop loss")
        j.start(s)
        if not (tp or sl):
            await self._tpsl_clear(user, venue, asset)
            j.done(s, "Removed")
        else:
            j.done(s, await self._tpsl_place(user, venue, asset, tp, sl, j))
        return {"venue": venue, "asset": asset, "tp": tp, "sl": sl}

    async def _tpsl_clear(self, user: dict, venue: str, asset: str) -> None:
        row = tpsl.get(user["id"], venue, asset)
        if settings.live and venue in tpsl.NATIVE:
            await self.acc.driver(venue).trader(user).clear_tpsl(asset, row["refs"] if row else None)
        tpsl.drop(user["id"], venue, asset)

    async def _tpsl_place(self, user: dict, venue: str, asset: str,
                          tp: float | None, sl: float | None, job: "Job | None" = None) -> str:
        """Replace this position's TP/SL with these levels; returns a step detail."""
        st = await self.acc.venue_state(user, venue)
        pos = next((x for x in st.positions if x.asset == asset), None)
        if not pos:
            raise JobFailed(f"no open {asset} position on {VENUES[venue].name}")
        side = "long" if pos.size > 0 else "short"
        bad = tpsl.validate(side, pos.mark or pos.entry, tp, sl, pos.liq_price)
        if bad:
            raise JobFailed(bad)
        refs: dict = {}
        if settings.live:
            drv = self.acc.driver(venue)
            if hasattr(drv, "ensure_tpsl_allowance"):          # RISEx: one wallet approval
                await drv.ensure_tpsl_allowance(job, user)
            t = drv.trader(user)
            row = tpsl.get(user["id"], venue, asset)
            if venue != "veranta":              # Veranta's update overwrites in place
                await t.clear_tpsl(asset, row["refs"] if row else None)
            tpsl.drop(user["id"], venue, asset)
            refs = await t.set_tpsl(asset, side == "long", abs(pos.size), tp, sl)
        tpsl.save(user["id"], venue, asset, side, tp, sl, refs)
        return " · ".join(x for x in (f"TP {tp:,.6g}" if tp else "", f"SL {sl:,.6g}" if sl else "") if x)

    async def refresh_tpsl(self) -> None:
        """Lighter / Arcus trigger orders expire after 28 days: re-place ours at 21."""
        cutoff = time.time() - tpsl.REFRESH_AFTER_S
        venues = sorted(tpsl.EXPIRING)
        for r in db.q(f"SELECT * FROM tpsl WHERE venue IN ({','.join('?' * len(venues))}) AND placed_at < ?",
                      (*venues, cutoff)):
            user = db.one("SELECT * FROM users WHERE id=?", (r["user_id"],))
            try:
                await self._tpsl_place(user, r["venue"], r["asset"], r["tp"], r["sl"])
                log.info("refreshed %s TP/SL user %s %s", r["venue"], r["user_id"], r["asset"])
            except Exception as e:
                log.warning("refresh %s TP/SL user %s %s: %s", r["venue"], r["user_id"], r["asset"], e)
                if "no open" in str(e):
                    tpsl.drop(r["user_id"], r["venue"], r["asset"])

    async def _place(self, user, venue, asset, side, qty, leverage, reduce_only):
        if not settings.live:
            return await self.acc.paper.place(user["id"], venue, asset, side, qty=qty,
                                              leverage=leverage, reduce_only=reduce_only)
        if settings.live and settings.max_trade_usd > 0 \
                and qty * (self.acc.hub.mark(asset, venue) or 0) > settings.max_trade_usd * 1.05 \
                and not reduce_only:
            raise JobFailed(f"live-mode cap ${settings.max_trade_usd:g} notional")
        return await self.acc.driver(venue).trader(user).place(asset, side, qty, leverage, reduce_only)

    def _record_order(self, user, j, venue, asset, side, fill, reduce_only, leverage=None):
        db.x("INSERT INTO orders(user_id, job_id, venue, asset, side, size, notional, avg_px, fee, "
             "builder_fee, reduce_only, status, venue_ref, error, created_at, leverage) "
             "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
             (user["id"], j.id, venue, asset, side, fill.size,
              fill.size * (fill.avg_px or 0), fill.avg_px, fill.fee, fill.builder_fee,
              int(reduce_only), "filled" if fill.ok else "rejected", fill.ref, fill.error,
              time.time(), leverage))

    # ---- funding ---------------------------------------------------------
    async def _fund(self, j: Job, s: dict, venue: str, q: dict) -> None:
        user = j.user
        spendable = await self.acc.spendable(user)
        if q["send"] > spendable + 1e-9:
            raise JobFailed(f"needs ${q['send']:,.2f} cash, ${spendable:,.2f} available")
        res_id = cash.reserve(user["id"], q["send"], j.id)
        before = await self.acc.venue_state(user, venue)
        move_id = cash.open_move(user["id"], "cash", venue, q["send"], q["fee"], q["rail"], j.id,
                                 receive=q["receive"], equity_before=before.equity)
        ctx = FundCtx(move_id, res_id, q["receive"], before.equity)
        j.start(s, f"Moving ${q['send']:,.2f} via {q['label']}" if q["send"] > 0 else
                f"Using ${q['receive']:,.2f} already in your wallet")
        try:
            if not settings.live:
                self.acc.paper.debit(user["id"], "cash", q["send"])
                ctx.sent()
                await self._sleep_progress(j, s, q["eta_s"] * settings.paper_time_scale)
                self.acc.paper.credit(user["id"], venue, q["receive"])
            else:
                await self.acc.driver(venue).deposit(j, user, q, ctx)
        except Exception:
            cash.release(ctx.reservation_id)            # never sent: give the cash back
            if ctx.reservation_id is not None:
                cash.update_move(move_id, "cancelled")
            raise
        cash.update_move(move_id, "done")
        if db.venue_account(user["id"], venue)["status"] == "none":
            db.update_venue_account(user["id"], venue, status="funded")
        j.done(s, f"${q['receive']:,.2f} available on {VENUES[venue].name}")

    async def _exit(self, j: Job, s: dict, venue: str, send: float, fee_in: float,
                    fee_on_top: float = 0.0, cash_before: float | None = None,
                    group: dict | None = None) -> float:
        """Free collateral on `venue` -> the user's Arbitrum cash. `send` leaves
        through the exit rail (fee_in comes out of it); fee_on_top is debited by
        the venue on top (Lighter's $1). Returns once the money is spendable, or
        raises DepositFailed with the move left in transit for the reconciler."""
        user, cfg = j.user, VENUES[venue]
        st = await self.acc.venue_state(user, venue)
        if st.free < send + fee_on_top - 0.005:
            raise JobFailed(f"only ${st.free:,.2f} free on {cfg.name} now")
        before_cash = cash_before if cash_before is not None else await self.acc.cash(user)
        receive = send - fee_in
        move_id = cash.open_move(user["id"], venue, "cash", send + fee_on_top, fee_in + fee_on_top,
                                 f"{venue}_exit", j.id, receive=receive, cash_before=before_cash)
        ctx = FundCtx(move_id, None, receive, st.equity, before_cash, group=group)
        j.start(s, f"Fee ${fee_in + fee_on_top:.2f}")
        try:
            if not settings.live:
                self.acc.paper.debit(user["id"], venue, send + fee_on_top)
                ctx.sent()
                await self._sleep_progress(j, s, cfg.withdraw_eta_s * settings.paper_time_scale)
                self.acc.paper.credit(user["id"], "cash", receive)
                cash.update_move(move_id, "done")
                detail = None
            else:
                detail = await self.acc.driver(venue).withdraw(j, user, send, ctx)
        except Exception as e:
            if cash.close_failed(move_id) == "parked" and isinstance(e, (DepositFailed, JobFailed)):
                # the exchange paid out and the second hop stopped: say where the money is
                raise DepositFailed(f"{e}. Your money is safe in your own {cfg.chain} wallet: "
                                    "Move to cash sends it on.") from e
            raise
        j.done(s, detail or f"${ctx.receive:,.2f} added to cash")
        return ctx.receive

    async def _sleep_progress(self, j, s, seconds):
        end = time.time() + seconds
        while (left := end - time.time()) > 0:
            s["detail"] = f"{s['detail'].split(' · ')[0]} · ~{int(left) + 1}s"
            j.save()
            await asyncio.sleep(min(1.0, left))

    # ---- onboarding -------------------------------------------------------
    async def _onboard(self, j: Job, s: dict, venue: str) -> None:
        j.start(s, "Confirm in your wallet (one time)")
        if settings.live:
            await self.acc.driver(venue).onboard(j, j.user)
        else:
            await self._paper_consent(j, venue)
        j.done(s, "Trading enabled")

    async def _paper_consent(self, j: Job, venue: str) -> None:
        """Paper venues: the venue registration is simulated, but the wallet
        still signs so the one-time consent UX is exercised end to end."""
        user = j.user
        agent_addr, agent_key = new_agent_key()
        msg = (f"Enable trading on {VENUES[venue].name}\n\n"
               f"Delegate a trade-only key: {agent_addr}\n"
               "This key can place and cancel orders. It cannot withdraw.")
        res = await j.ask({"kind": "sign", "requests": [{
            "id": "consent", "kind": "message", "message": msg,
            "label": f"Allow trading on {VENUES[venue].name}"}]})
        got = Account.recover_message(encode_defunct(text=msg), signature=res["consent"])
        if got.lower() != user["address"]:
            raise JobFailed("consent signed by a different wallet")
        db.update_venue_account(user["id"], venue, status="ready", agent_address=agent_addr,
                                agent_key_enc=encrypt(agent_key))

    # ==== close ==========================================================
    async def _close(self, j: Job) -> dict:
        p, user = j.params, j.user
        venue, asset = p["venue"], p["asset"]
        st = await self.acc.venue_state(user, venue)
        pos = next((x for x in st.positions if x.asset == asset), None)
        if not pos:
            raise JobFailed(f"no open {asset} position on {venue}")
        s = j.step("order", f"Close {asset} on {VENUES[venue].name}")
        j.start(s, "Placing reduce-only order")
        side = "sell" if pos.size > 0 else "buy"
        fill = await self._place(user, venue, asset, side, abs(pos.size), pos.leverage or 1, True)
        self._record_order(user, j, venue, asset, side, fill, True, pos.leverage)
        if not fill.ok:
            raise JobFailed(f"close rejected: {fill.error}")
        pnl = (fill.raw or {}).get("realized_pnl")
        if pnl is None:                     # venue didn't say: replay our fills (net of fees)
            closed, _, _ = history.build(db.q("SELECT * FROM orders WHERE user_id=? AND venue=? AND asset=?",
                                           (user["id"], venue, asset)))
            pnl = closed[-1]["pnl"] if closed else None
        j.done(s, f"Closed {fill.size:.6g} @ {fill.avg_px:,.6g}")
        try:                                    # its TP/SL must not outlive it
            await self._tpsl_clear(user, venue, asset)
        except Exception as e:
            log.warning("clear TP/SL after close %s %s: %s", venue, asset, e)
        return {"venue": venue, "size": fill.size, "avg_px": fill.avg_px, "realized_pnl": pnl,
                "notional": fill.size * fill.avg_px, "side": "long" if side == "sell" else "short"}

    # ==== withdraw (sweep free collateral back to cash) ===================
    async def _withdraw_parked(self, j: Job, v: str, moved: list, failed: list,
                               cash_before: float | None = None, group: dict | None = None) -> None:
        drv = self.acc.driver(v) if settings.live else None
        if not drv or not hasattr(drv, "withdraw_parked"):
            return
        parked = await drv.parked(j.user, max_age_s=0)
        if parked < 1:
            return
        user, cfg = j.user, VENUES[v]
        s = j.step(f"withdraw_{v}_wallet", f"Move ${parked:,.2f} from your {cfg.chain} wallet", 30)
        before_cash = cash_before if cash_before is not None else await self.acc.cash(user)
        fee = 0.05
        move_id = cash.open_move(user["id"], v, "cash", parked, fee, f"{v}_wallet_exit", j.id,
                                 receive=parked - fee, cash_before=before_cash)
        ctx = FundCtx(move_id, None, parked - fee, 0.0, before_cash, group=group)
        j.start(s, f"Fee ~${fee:.2f}")
        try:
            detail = await drv.withdraw_parked(j, user, ctx)
            j.done(s, detail)
            moved.append({"venue": v, "amount": parked, "fee": fee, "received": ctx.receive,
                          "parked": True})
        except (DepositFailed, JobFailed) as e:
            cash.close_failed(move_id)
            s["status"], s["detail"] = "failed", str(e)
            j.save()
            failed.append(v)
        except Exception:                # crashed: still settle the move before the caller logs it
            cash.close_failed(move_id)
            raise

    async def _withdraw_one(self, j: Job, s: dict, v: str, send: float, pq: dict,
                            moved: list, failed: list, base: float, group: dict) -> None:
        try:
            got = await self._exit(j, s, v, send, pq["fee_in"], pq["fee_on_top"], base, group)
            moved.append({"venue": v, "amount": send, "fee": pq["fee"], "received": got})
        except (DepositFailed, JobFailed) as e:
            s["status"], s["detail"] = "failed", str(e)
            j.save()
            failed.append(v)
        except Exception as e:           # one exchange crashing must not strand the others
            log.error("withdraw %s crashed: %s", v, traceback.format_exc())
            s["status"], s["detail"] = "failed", f"{type(e).__name__}: {e}"
            j.save()
            failed.append(v)

    async def _withdraw(self, j: Job) -> dict:
        user = j.user
        venues = [j.params["venue"]] if j.params.get("venue") else self.acc.venues()
        states, base = await asyncio.gather(self.acc.states(user), self.acc.cash(user))
        moved, failed = [], []
        group = new_exit_group()        # all exits share one cash baseline (see wait_cash)
        quotes = await asyncio.gather(*[rails.pull_quote(v, max(states[v].free, 1.0)) for v in venues])
        tasks = []
        for v, pq in zip(venues, quotes):
            st, cfg = states[v], VENUES[v]
            send = round(st.free - 0.01 - pq["fee_on_top"] - cash.venue_held(user["id"], v), 2)
            if send <= pq["fee_in"] + 0.5:
                # nothing on the venue, but money may be stuck one hop before it
                tasks.append(self._withdraw_parked(j, v, moved, failed, base, group))
                continue
            s = j.step(f"withdraw_{v}", f"Withdraw ${send:,.2f} from {cfg.name}", pq["eta_s"])
            tasks.append(self._withdraw_one(j, s, v, send, pq, moved, failed, base, group))
        j.save()
        # every exchange at once; wallet prompts take turns (Job.ask)
        for v, r in zip(venues, await asyncio.gather(*tasks, return_exceptions=True)):
            if isinstance(r, Exception):
                log.error("withdraw %s crashed: %s", v, r)
                failed.append(v)
        if not j.steps:
            raise JobFailed("nothing to withdraw: no free collateral above the exit fee")
        if failed and not moved:
            raise JobFailed("; ".join(st["detail"] for st in j.steps if st["status"] == "failed"))
        return {"moved": moved, "failed": failed}
