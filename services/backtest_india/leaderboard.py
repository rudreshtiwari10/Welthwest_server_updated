"""
Backtesting leaderboard: the top public strategies on the homepage.

What is public about a ranked run
---------------------------------
Name, symbols, owner's display name, the backtested net return, and how the
same strategy has done in the live market since the backtest's end date.
The strategy graph, risk, sizing and execution settings never leave the
server: visitors can re-run a ranked strategy (see `replay`) but the report
they get back is redacted.

Live tracking
-------------
"Live since backtest" re-runs the stored config with the end date moved to
today, then reads the equity change from the original end date to the last
bar. Each card refreshes at most once an hour, and only while NSE is open
(09:15–15:30 IST, Mon–Fri) plus one settle-up after the close — about 6-7
refreshes per card per trading day. Refreshes run in a background thread so
the homepage request never waits on market data.
"""

from __future__ import annotations

import copy
import logging
import threading
from datetime import datetime, time as dtime, timedelta, timezone

logger = logging.getLogger(__name__)

TOP_N = 3
MIN_TRADES = 3
REFRESH_SECONDS = 60 * 60

IST = timezone(timedelta(hours=5, minutes=30))
MARKET_OPEN = dtime(9, 15)
MARKET_CLOSE = dtime(15, 30)

_live_memory: dict = {}
_refreshing: set = set()
_lock = threading.Lock()


# ── Market clock ────────────────────────────────────────────────────────────

def _now_ist() -> datetime:
    return datetime.now(IST)


def market_open(now: datetime = None) -> bool:
    now = now or _now_ist()
    return now.weekday() < 5 and MARKET_OPEN <= now.time() <= MARKET_CLOSE


def _last_close(now: datetime) -> datetime:
    """The most recent 15:30 IST weekday close at or before `now`."""
    day = now
    while True:
        close = day.replace(hour=15, minute=30, second=0, microsecond=0)
        if day.weekday() < 5 and close <= now:
            return close
        day = (day - timedelta(days=1)).replace(hour=23, minute=59)


def _needs_refresh(entry: dict, now: datetime = None) -> bool:
    if not entry or not entry.get("refreshed_at"):
        return True
    now = now or _now_ist()
    last = datetime.fromisoformat(entry["refreshed_at"])
    if market_open(now):
        return (now - last).total_seconds() >= REFRESH_SECONDS
    # closed: one settle-up after the latest close, then nothing until open
    return last < _last_close(now)


# ── Live cache storage ──────────────────────────────────────────────────────

def _live_collection():
    try:
        from database import db
        return db.backtest_leaderboard_live
    except Exception:
        return None


def _load_live(run_id: str) -> dict:
    col = _live_collection()
    if col is not None:
        try:
            row = col.find_one({"run_id": run_id}, {"_id": 0})
            if row:
                return row
        except Exception:
            pass
    with _lock:
        return dict(_live_memory.get(run_id) or {})


def _save_live(entry: dict) -> None:
    with _lock:
        _live_memory[entry["run_id"]] = entry
    col = _live_collection()
    if col is None:
        return
    try:
        col.update_one({"run_id": entry["run_id"]}, {"$set": entry}, upsert=True)
    except Exception as exc:
        logger.debug("leaderboard: live persist skipped (%s)", exc)


# ── Live computation ────────────────────────────────────────────────────────

def _today() -> str:
    return _now_ist().strftime("%Y-%m-%d")


def compute_live(run: dict) -> dict:
    """Forward return of the stored strategy from its backtest end to today."""
    from services.backtest_india.contracts import RunConfig
    from services.backtest_india.engine import run_single_pass

    cfg_dict = copy.deepcopy(run.get("config") or {})
    original_end = str(cfg_dict.get("end") or run.get("end") or "")[:10]
    today = _today()
    entry = {"run_id": run["run_id"], "since": original_end,
             "refreshed_at": _now_ist().isoformat(timespec="seconds")}

    if not cfg_dict or not original_end or original_end >= today:
        entry.update(live_return=None, status="pending",
                     note="Backtest ends today; live tracking starts next session.")
        return entry

    cfg_dict["end"] = today
    cfg = RunConfig.from_dict(cfg_dict)
    result = run_single_pass(cfg)
    curve = result.portfolio.equity_curve
    if not curve:
        entry.update(live_return=None, status="no_data", note="No market data yet.")
        return entry

    end_ts = datetime.fromisoformat(original_end)
    anchor = None
    for p in curve:
        if p.timestamp.replace(tzinfo=None) <= end_ts + timedelta(hours=23, minutes=59):
            anchor = p
        else:
            break
    last = curve[-1]
    if anchor is None or not anchor.equity:
        entry.update(live_return=None, status="no_data", note="No bars at the backtest end.")
        return entry

    entry.update(
        live_return=round(last.equity / anchor.equity - 1.0, 6),
        live_as_of=last.timestamp.isoformat(),
        open_positions=int(getattr(last, "open_positions", 0) or 0),
        status="ok",
    )
    return entry


def _refresh_async(run: dict) -> None:
    run_id = run["run_id"]
    with _lock:
        if run_id in _refreshing:
            return
        _refreshing.add(run_id)

    def work():
        try:
            _save_live(compute_live(run))
        except Exception as exc:
            logger.warning("leaderboard: live refresh failed for %s: %s", run_id, exc)
            prev = _load_live(run_id)
            prev.update(run_id=run_id, status=prev.get("status") or "error",
                        refreshed_at=_now_ist().isoformat(timespec="seconds"))
            _save_live(prev)
        finally:
            with _lock:
                _refreshing.discard(run_id)

    threading.Thread(target=work, name=f"leaderboard-{run_id}", daemon=True).start()


# ── Ranking ─────────────────────────────────────────────────────────────────

def _score(run: dict):
    v = run.get("net_total_return")
    if v is None:
        v = run.get("net_cagr")
    return v if isinstance(v, (int, float)) else float("-inf")


def _public_name(name: str) -> str:
    """'Rahul Sharma' -> 'Rahul S.' — enough to be recognised, not a full name."""
    parts = (name or "").split()
    if not parts:
        return "WelthWest trader"
    if len(parts) == 1:
        return parts[0]
    return f"{parts[0]} {parts[-1][0]}."


def top_runs(n: int = TOP_N) -> list:
    from services.backtest_india.registry import owned_runs

    best_per_user: dict = {}
    for r in owned_runs():
        if (r.get("total_trades") or 0) < MIN_TRADES or not r.get("config"):
            continue
        uid = r["user_id"]
        if uid not in best_per_user or _score(r) > _score(best_per_user[uid]):
            best_per_user[uid] = r
    return sorted(best_per_user.values(), key=_score, reverse=True)[:n]


def leaderboard() -> dict:
    now = _now_ist()
    cards = []
    for rank, run in enumerate(top_runs(), start=1):
        live = _load_live(run["run_id"])
        if _needs_refresh(live, now):
            _refresh_async(run)
        cards.append({
            "rank": rank,
            "id": run["run_id"],
            "strategy_name": run.get("strategy_name") or "Untitled strategy",
            "symbols": run.get("symbols") or [],
            "owner": (run.get("owner_name") if str(run.get("user_id", "")).startswith("welthwest-research")
                      else _public_name(run.get("owner_name"))),
            "backtest": {
                "net_total_return": run.get("net_total_return"),
                "net_cagr": run.get("net_cagr"),
                "max_drawdown": run.get("max_drawdown"),
                "total_trades": run.get("total_trades"),
                "start": run.get("start"),
                "end": run.get("end"),
            },
            "live": {
                "since": live.get("since") or run.get("end"),
                "return": live.get("live_return"),
                "as_of": live.get("live_as_of"),
                "refreshed_at": live.get("refreshed_at"),
                "status": live.get("status") or "updating",
            },
        })
    return {"cards": cards, "market_open": market_open(now),
            "refresh_minutes": REFRESH_SECONDS // 60}


# ── Run-only replay ─────────────────────────────────────────────────────────

_HIDDEN = "Hidden: this is a leaderboard strategy. You can run it, not view its settings."
_SECRET_KEYS = {"config", "params", "parameters", "best_params", "chosen_params",
                "strategy", "graph", "rule", "rules", "signal", "reason",
                "entry_reason", "exit_reason", "variant", "variants"}


def _scrub(obj):
    if isinstance(obj, dict):
        return {k: _scrub(v) for k, v in obj.items() if k not in _SECRET_KEYS}
    if isinstance(obj, list):
        return [_scrub(v) for v in obj]
    return obj


def redact(report: dict, public_id: str, benchmark=None) -> dict:
    out = dict(report)
    run = dict(out.get("run") or {})
    run.pop("config", None)
    run.pop("strategy_hash", None)
    run["run_id"] = public_id
    run["config"] = {"benchmark": benchmark}
    run["leaderboard"] = True
    out["run"] = run
    out["risk_rules"] = {"settings": _HIDDEN}
    out["execution_model"] = {"realism_note": _HIDDEN}
    out["robustness"] = {"available": False, "reason": _HIDDEN}
    for key in ("walk_forward", "stress_matrix", "trades", "orders", "ledger",
                "bias_audit", "chart_data", "diagnostics", "regimes"):
        if key in out:
            out[key] = _scrub(out[key])
    return out


def replay(run_id: str) -> dict:
    """Re-run a ranked strategy up to today and return a redacted report."""
    from services.backtest_india import run_backtest
    from services.backtest_india.registry import annotate_run, get_run

    ranked = {r["run_id"] for r in top_runs()}
    if run_id not in ranked:
        raise LookupError("That strategy is not on the leaderboard any more.")
    stored = get_run(run_id)
    cfg = copy.deepcopy(stored.get("config") or {})
    if not cfg:
        raise LookupError("That strategy is no longer available.")
    cfg["end"] = _today()

    report = run_backtest(cfg)
    # the replay is stored like any run; flag it so its config is never served
    annotate_run((report.get("run") or {}).get("run_id"), {"hidden_config": True},
                 only_if_unowned=True)
    return redact(report, run_id, cfg.get("benchmark"))


def is_protected(row: dict) -> bool:
    """True when a stored run's config must not be shown to a non-owner."""
    return bool(row.get("hidden_config") or row.get("user_id"))
