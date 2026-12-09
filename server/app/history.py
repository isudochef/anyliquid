"""Trade history and closed positions, rebuilt from the orders table.

Every fill the app placed is replayed per (venue, asset): fills on the
position's side add to it at a size-weighted entry, opposite fills close part
or all of it and realize (exit - entry) x size. A position that reaches zero
becomes one closed-position row (a flip closes it and opens the remainder).
Fees are what the venue charged plus our app fee, split pro rata on a flip.

Closes the app didn't place (TP/SL firing on the exchange, liquidations,
closing on the exchange's site) are added to the orders table by outside.py.
A position opened elsewhere has no fills here, so a close without a known open
realizes nothing. Funding is not in the orders table and is not included.
"""

EPS = 1e-9


def _how(o: dict) -> str:
    """What closed it: app | tp | sl | liq | venue (outside.py / paper TP/SL)."""
    j = str(o.get("job_id") or "")
    return j.split(":", 1)[1] if j.startswith(("outside:", "tpsl:")) else "app"


def _new(o: dict, side: str) -> dict:
    return {"venue": o["venue"], "asset": o["asset"], "side": side, "qty": 0.0, "entry": 0.0,
            "max_size": 0.0, "opened_at": o["created_at"], "pnl": 0.0, "fees": 0.0,
            "exit_qty": 0.0, "exit_val": 0.0, "fills": 0, "leverage": o.get("leverage")}


def build(orders: list[dict]) -> tuple[list[dict], dict[int, float], list[dict]]:
    """(closed positions oldest-first, {order id: realized pnl net of its fee},
    still-open lots: venue, asset, side, entry, opened_at, fees so far)."""
    book: dict[tuple, dict] = {}
    closed: list[dict] = []
    realized: dict[int, float] = {}
    for o in sorted(orders, key=lambda o: (o["created_at"], o["id"])):
        if o.get("status") != "filled" or not o.get("size") or not o.get("avg_px"):
            continue
        key = (o["venue"], o["asset"])
        q = abs(o["size"]) * (1 if o["side"] == "buy" else -1)
        px, fee = float(o["avg_px"]), float(o.get("fee") or 0) + float(o.get("builder_fee") or 0)
        p = book.get(key)
        tol = EPS * max(1.0, abs(q))
        if p is None or abs(p["qty"]) <= tol:
            if o.get("reduce_only"):          # closing something opened outside the app
                continue
            p = book[key] = _new(o, "long" if q > 0 else "short")
        if abs(p["qty"]) <= tol or (p["qty"] > 0) == (q > 0):          # open or add
            new = p["qty"] + q
            p["entry"] = (p["entry"] * abs(p["qty"]) + px * abs(q)) / abs(new)
            p["qty"], p["fees"], p["fills"] = new, p["fees"] + fee, p["fills"] + 1
            p["max_size"] = max(p["max_size"], abs(new))
            p["leverage"] = o.get("leverage") or p["leverage"]
            continue
        d = 1 if p["qty"] > 0 else -1
        close = min(abs(q), abs(p["qty"]))
        close_fee = fee * close / abs(q)
        gross = close * (px - p["entry"]) * d
        realized[o["id"]] = gross - close_fee
        p["pnl"] += gross
        p["fees"] += close_fee
        p["exit_qty"] += close
        p["exit_val"] += close * px
        p["fills"] += 1
        p["qty"] -= d * close
        if abs(p["qty"]) <= EPS * max(1.0, p["max_size"]):
            closed.append({"venue": p["venue"], "asset": p["asset"], "side": p["side"],
                           "size": p["max_size"], "entry": p["entry"],
                           "exit": p["exit_val"] / p["exit_qty"],
                           "pnl": p["pnl"] - p["fees"], "gross_pnl": p["pnl"], "fees": p["fees"],
                           "entry_value": p["max_size"] * p["entry"],
                           "opened_at": p["opened_at"], "closed_at": o["created_at"],
                           "fills": p["fills"], "leverage": p["leverage"] or o.get("leverage"),
                           "how": _how(o), "estimated": o.get("venue_ref") == "estimate"})
            book[key] = None
            rest = abs(q) - close
            if rest > tol and not o.get("reduce_only"):     # flip: remainder opens the other side
                n = book[key] = _new(o, "long" if q > 0 else "short")
                n["qty"], n["entry"], n["max_size"] = rest * (1 if q > 0 else -1), px, rest
                n["fees"], n["fills"] = fee - close_fee, 1
    lots = [{"venue": p["venue"], "asset": p["asset"], "side": p["side"], "entry": p["entry"],
             "size": abs(p["qty"]), "opened_at": p["opened_at"], "fees": p["fees"],
             "leverage": p["leverage"]}
            for p in book.values() if p and abs(p["qty"]) > EPS * max(1.0, p["max_size"])]
    return closed, realized, lots
