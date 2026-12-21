"""
Seed the Backtesting Best Performers leaderboard with REAL backtests.

Runs every built-in preset across a few NSE baskets with the live engine,
keeps the best 3 distinct strategies (MIN_TRADES respected) and assigns each
to a WelthWest Research house account so they appear on the homepage.
Numbers are whatever the engine produces; nothing is invented.

    python scripts/seed_leaderboard.py            # dry run: print results only
    python scripts/seed_leaderboard.py --apply    # also tag the top 3 as ranked

Uses the Mongo configured in the server's environment (.env).
"""

import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.backtest_india import run_backtest                     # noqa: E402
from services.backtest_india.presets import PRESETS, get_preset      # noqa: E402
from services.backtest_india.registry import annotate_run            # noqa: E402

START = "2021-01-01"
END = date.today().isoformat()

BASKETS = {
    "Nifty heavyweights": ["RELIANCE", "HDFCBANK", "ICICIBANK", "INFY", "TCS"],
    "Banks & finance": ["HDFCBANK", "ICICIBANK", "KOTAKBANK", "AXISBANK", "BAJFINANCE"],
    "Momentum leaders": ["TRENT", "BHARTIARTL", "M&M", "SUNPHARMA", "LT"],
}

HOUSE = [
    ("welthwest-research-1", "WelthWest Research"),
    ("welthwest-research-2", "WelthWest Quant Desk"),
    ("welthwest-research-3", "WelthWest Labs"),
]


def main(apply: bool) -> None:
    results = []
    for key in PRESETS:
        preset = get_preset(key)
        for basket, symbols in BASKETS.items():
            cfg = {
                "symbols": symbols, "start": START, "end": END, "timeframe": "1d",
                "strategy": preset["strategy"],
                "strategy_name": f"{preset['name']} — {basket}",
                "sizing": preset.get("sizing") or {"model": "percent_equity", "weight": 0.10},
                "risk": preset.get("risk") or {},
            }
            try:
                rep = run_backtest(cfg)
            except Exception as exc:
                print(f"  ! {key} / {basket}: {exc}")
                continue
            h = rep.get("headline", {})
            row = {"run_id": rep["run"]["run_id"], "preset": key, "basket": basket,
                   "name": cfg["strategy_name"], "ret": h.get("net_total_return"),
                   "cagr": h.get("net_cagr"), "dd": h.get("max_drawdown"),
                   "trades": h.get("total_trades") or 0}
            results.append(row)
            print(f"  {key:22s} {basket:20s} ret={row['ret']} cagr={row['cagr']} "
                  f"dd={row['dd']} trades={row['trades']}")

    ok = [r for r in results if r["trades"] >= 3 and isinstance(r["ret"], (int, float))]
    ok.sort(key=lambda r: r["ret"], reverse=True)
    top, used = [], set()
    for r in ok:                      # one card per preset, so the top 3 differ
        if r["preset"] in used:
            continue
        top.append(r)
        used.add(r["preset"])
        if len(top) == 3:
            break

    print("\nTop 3:")
    for (uid, owner), r in zip(HOUSE, top):
        print(f"  {owner:22s} {r['name']}  ret={r['ret']}  trades={r['trades']}")
        if apply:
            annotate_run(r["run_id"], {"user_id": uid, "owner_name": owner})
    print("\nApplied." if apply else "\nDry run. Re-run with --apply to rank these.")


if __name__ == "__main__":
    main("--apply" in sys.argv)
