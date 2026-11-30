"""Walk-Forward Win-Probability ML Model & Online Brier Calibration Engine (NumPy).

Features:
- L2-regularized Logistic Regression (pure NumPy, zero external ML dependencies).
- Bootstraps on 60 days of real NSE 5-minute S7 (Long ORB) & S8 (Short ORB) setups
  labeled by ACTUAL NET P&L after exact Groww MIS charges.
- Performs chronological walk-forward validation (70% train / 30% out-of-sample test)
  reporting Out-of-Sample Brier Score, Accuracy, and Filtered vs Unfiltered Net P&L.
- Predicts calibrated `win_prob` (0.0 - 1.0) before EVERY live paper trade (Equity & Options).
- After EVERY trade exit, records `(predicted_win_prob, actual_win, brier_error)` and runs
  an immediate online gradient + calibration update BEFORE the next trade is taken.
"""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import json
import math
import sys
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
MODEL_PATH = DATA_DIR / "ml_winprob_model.json"
CALIB_LOG_PATH = DATA_DIR / "ml_calibration_log.json"

FEATURE_NAMES = [
    "is_short",          # 1.0 for MIS Short Breakdown (S8), 0.0 for Long (S7)
    "rvol_log",          # log1p(rvol)
    "or_width_pct",      # (ORH - ORL) / ORL * 100
    "vwap_dist_pct",     # directional distance from VWAP (%)
    "mom_15m_dir_pct",   # directional 15m momentum (%)
    "nifty_dir_pct",     # NIFTY intraday move aligned with trade direction (%)
    "time_progress",     # (minutes since 09:15) / 360.0
    "rsi_centered",      # (rsi14 - 50.0) / 25.0 * direction
    "day_chg_dir_pct",   # stock day % change aligned with direction
    "charge_ratio",      # est_charges / est_target_gross
]


def _sigmoid(z: np.ndarray) -> np.ndarray:
    z = np.clip(z, -20.0, 20.0)
    return 1.0 / (1.0 + np.exp(-z))


def _default_model() -> Dict[str, Any]:
    return {
        "version": 2,
        "trained_at_ist": dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d %H:%M:%S IST"),
        "feature_names": FEATURE_NAMES,
        "mean": [0.0] * len(FEATURE_NAMES),
        "std": [1.0] * len(FEATURE_NAMES),
        "weights": [0.25, 0.20, 0.15, 0.10, 0.18, 0.25, -0.10, 0.05, 0.08, -0.20],
        "bias": 0.0,
        "platt_a": 1.0,
        "platt_b": 0.0,
        "bootstrap_samples": 0,
        "live_updates": 0,
        "oos_metrics": {},
        "live_calibration": {"count": 0, "brier_sum": 0.0, "avg_brier": None, "avg_pred_prob": None, "actual_win_rate": None, "wins": 0},
    }


def load_model() -> Dict[str, Any]:
    if MODEL_PATH.exists():
        try:
            return json.loads(MODEL_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    m = _default_model()
    save_model(m)
    return m


def save_model(m: Dict[str, Any]) -> None:
    MODEL_PATH.write_text(json.dumps(m, indent=2), encoding="utf-8")


def featurize(feat_dict: Dict[str, float]) -> np.ndarray:
    return np.array([float(feat_dict.get(k, 0.0)) for k in FEATURE_NAMES], dtype=np.float64)


def predict_win_prob(feat_dict: Dict[str, float], model: Optional[Dict[str, Any]] = None) -> float:
    m = model or load_model()
    x = featurize(feat_dict)
    mean = np.array(m["mean"], dtype=np.float64)
    std = np.where(np.array(m["std"], dtype=np.float64) < 1e-6, 1.0, np.array(m["std"], dtype=np.float64))
    xn = np.clip((x - mean) / std, -4.0, 4.0)
    w = np.array(m["weights"], dtype=np.float64)
    raw_logit = float(np.dot(xn, w) + float(m["bias"]))
    cal_logit = float(m.get("platt_a", 1.0)) * raw_logit + float(m.get("platt_b", 0.0))
    prob = float(_sigmoid(np.array([cal_logit]))[0])
    return round(max(0.05, min(0.95, prob)), 4)


def record_outcome_and_update(
    trade_id: str,
    symbol: str,
    asset_class: str,
    feat_dict: Dict[str, float],
    predicted_prob: float,
    net_pnl_inr: float,
) -> Dict[str, Any]:
    """Use the guessed win probability vs actual outcome as a live training datapoint (Brier + online SGD)."""
    m = load_model()
    y = 1.0 if net_pnl_inr > 0 else 0.0
    p = max(0.05, min(0.95, float(predicted_prob)))
    brier = round((p - y) ** 2, 4)
    err = y - p  # positive if we underestimated win prob, negative if we overestimated

    # Online regularized SGD update on feature weights + Platt bias calibration
    x = featurize(feat_dict)
    mean = np.array(m["mean"], dtype=np.float64)
    std = np.where(np.array(m["std"], dtype=np.float64) < 1e-6, 1.0, np.array(m["std"], dtype=np.float64))
    xn = np.clip((x - mean) / std, -4.0, 4.0)
    w = np.array(m["weights"], dtype=np.float64)

    lr = 0.06
    l2 = 0.01
    w_new = w + lr * (err * xn - l2 * w)
    m["weights"] = [round(float(v), 5) for v in np.clip(w_new, -3.0, 3.0)]
    m["bias"] = round(float(np.clip(float(m["bias"]) + lr * err, -2.0, 2.0)), 5)
    # Direct calibration bias nudge using our own guessed win_prob error!
    m["platt_b"] = round(float(np.clip(float(m.get("platt_b", 0.0)) + 0.08 * err, -1.2, 1.2)), 5)
    m["live_updates"] = int(m.get("live_updates", 0)) + 1
    m["trained_at_ist"] = dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d %H:%M:%S IST")

    lc = m.setdefault("live_calibration", {"count": 0, "brier_sum": 0.0, "wins": 0, "pred_sum": 0.0})
    lc["count"] = int(lc.get("count", 0)) + 1
    lc["brier_sum"] = round(float(lc.get("brier_sum", 0.0)) + brier, 4)
    lc["pred_sum"] = round(float(lc.get("pred_sum", 0.0)) + p, 4)
    lc["wins"] = int(lc.get("wins", 0)) + int(y)
    lc["avg_brier"] = round(lc["brier_sum"] / lc["count"], 4)
    lc["avg_pred_prob"] = round((lc["pred_sum"] / lc["count"]) * 100.0, 1)
    lc["actual_win_rate"] = round((lc["wins"] / lc["count"]) * 100.0, 1)

    save_model(m)

    # Append to calibration audit log
    log = json.loads(CALIB_LOG_PATH.read_text(encoding="utf-8")) if CALIB_LOG_PATH.exists() else []
    log.insert(0, {
        "at_ist": m["trained_at_ist"],
        "trade_id": trade_id,
        "symbol": symbol,
        "asset_class": asset_class,
        "predicted_win_prob": round(p * 100.0, 1),
        "actual_win": int(y),
        "net_pnl_inr": round(net_pnl_inr, 2),
        "brier_error": brier,
        "calibration_delta": round(err, 4),
    })
    CALIB_LOG_PATH.write_text(json.dumps(log[:200], indent=2), encoding="utf-8")
    return {"brier_error": brier, "calibration_delta": round(err, 4), "live_calibration": lc}


def fit_logistic_l2(X: np.ndarray, y: np.ndarray, l2: float = 1.5, lr: float = 0.05, epochs: int = 800) -> Tuple[np.ndarray, float, np.ndarray, np.ndarray]:
    mean = X.mean(axis=0)
    std = X.std(axis=0)
    std = np.where(std < 1e-6, 1.0, std)
    Xn = np.clip((X - mean) / std, -4.0, 4.0)

    n, d = Xn.shape
    w = np.zeros(d, dtype=np.float64)
    b = 0.0
    for _ in range(epochs):
        p = _sigmoid(Xn @ w + b)
        diff = p - y
        grad_w = (Xn.T @ diff) / n + (l2 / n) * w
        grad_b = float(diff.mean())
        w -= lr * grad_w
        b -= lr * grad_b
    return w, b, mean, std


def bootstrap_from_60d_history() -> Dict[str, Any]:
    """Train & walk-forward validate on 60 days of NSE S7 (Long) + S8 (Short) setups with +10% trailing floor."""
    sys.path.insert(0, str(ROOT))
    from backtest_strategies import TEST_UNIVERSE, add_indicators, fetch_5m_60d
    from paper_engine import compute_groww_mis_charges

    IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
    data_map: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
        futs = {ex.submit(fetch_5m_60d, sym): sym for sym, _ in TEST_UNIVERSE}
        for f in concurrent.futures.as_completed(futs):
            sym = futs[f]
            try:
                d = f.result()
                if d:
                    data_map[sym] = d
            except Exception:
                pass

    # NIFTY intraday regime map
    url = "https://query1.finance.yahoo.com/v8/finance/chart/%5ENSEI?interval=5m&range=60d&includePrePost=false"
    raw = json.loads(urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=15).read().decode())
    res = raw["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    nifty_day: Dict[str, Dict[str, Tuple[float, float]]] = {}
    nifty_open: Dict[str, float] = {}
    for ts, o, c in zip(res["timestamp"], q["open"], q["close"]):
        if o is None or c is None:
            continue
        t = dt.datetime.fromtimestamp(ts, tz=IST)
        dstr, hh = t.strftime("%Y-%m-%d"), t.strftime("%H:%M")
        if "09:15" <= hh <= "15:15":
            nifty_day.setdefault(dstr, {})[hh] = (float(o), float(c))
            if dstr not in nifty_open:
                nifty_open[dstr] = float(o)

    def sim_trailing(bars: List[Dict[str, Any]], idx: int, is_short: bool) -> Optional[float]:
        ep = bars[idx]["close"]
        qty = int(math.floor(25000.0 / ep))
        if qty <= 0 or idx >= len(bars) - 1:
            return None
        margin = (ep * qty) / 5.0
        est_chg = compute_groww_mis_charges(ep, ep, qty)["total_charges"]
        peak_roi = -5.0
        stop_px = ep * (1.010 if is_short else 0.990)  # -5% margin floor
        exit_px = bars[-1]["close"]

        for j in range(idx + 1, len(bars)):
            b = bars[j]
            # Check hard stop / trailing stop
            if (is_short and b["high"] >= stop_px) or ((not is_short) and b["low"] <= stop_px):
                exit_px = stop_px
                break
            cur_px = b["close"]
            gross_now = ((ep - cur_px) if is_short else (cur_px - ep)) * qty
            roi_now = ((gross_now - est_chg) / margin) * 100.0
            if roi_now > peak_roi:
                peak_roi = roi_now
            # +10% TRAILING PROFIT FLOOR (do NOT axe winners! Lock max(10%, peak - 2.5%))
            if peak_roi >= 10.0:
                floor_roi = max(10.0, peak_roi - 2.5)
                floor_pts = ((floor_roi / 100.0) * margin + est_chg) / qty
                new_stop = (ep - floor_pts) if is_short else (ep + floor_pts)
                stop_px = min(stop_px, new_stop) if is_short else max(stop_px, new_stop)
            elif peak_roi >= 5.0:
                be_pts = (est_chg / qty) + 0.05
                be_px = (ep - be_pts) if is_short else (ep + be_pts)
                stop_px = min(stop_px, be_px) if is_short else max(stop_px, be_px)
            # Optimal momentum exhaustion exit if profitable (>= 4% ROI) & 2 opposite bars past EMA9
            if roi_now >= 4.0 and j >= idx + 3:
                if (not is_short) and b["close"] < b["ema9"] and bars[j - 1]["close"] < bars[j - 1]["ema9"]:
                    exit_px = cur_px
                    break
                if is_short and b["close"] > b["ema9"] and bars[j - 1]["close"] > bars[j - 1]["ema9"]:
                    exit_px = cur_px
                    break

        chg = compute_groww_mis_charges(exit_px if is_short else ep, ep if is_short else exit_px, qty)["total_charges"]
        gross = ((ep - exit_px) if is_short else (exit_px - ep)) * qty
        return round(gross - chg, 2)

    samples = []
    for sym, by_day in data_map.items():
        dates = sorted(by_day.keys())
        for di, d in enumerate(dates):
            bars = by_day[d]
            if len(bars) < 20:
                continue
            add_indicators(bars)
            or15 = [b for b in bars if b["hhmm"] < "09:30"]
            if len(or15) < 2:
                continue
            orh, orl = max(b["high"] for b in or15), min(b["low"] for b in or15)
            or_pct = (orh - orl) / orl * 100.0
            prev_c = by_day[dates[di - 1]][-1]["close"] if di > 0 else bars[0]["open"]
            n_open = nifty_open.get(d, 1.0)
            nb = nifty_day.get(d, {})

            took_long = took_short = False
            for i in range(3, len(bars) - 2):
                b = bars[i]
                hh = b["hhmm"]
                if not ("09:30" <= hh <= "12:00"):
                    continue
                rvol = b["volume"] / max(b["avg_vol10"], 1.0)
                nc = nb.get(hh, (n_open, n_open))[1]
                n_chg = ((nc - n_open) / n_open) * 100.0 if n_open else 0.0
                h_m = (int(hh[:2]) * 60 + int(hh[3:5])) - (9 * 60 + 15)
                prev3 = bars[i - 3]["close"]
                mom15 = ((b["close"] - prev3) / prev3) * 100.0 if prev3 else 0.0
                day_chg = ((b["close"] - prev_c) / prev_c) * 100.0 if prev_c else 0.0
                vwap_dist = ((b["close"] - b["vwap"]) / b["vwap"]) * 100.0 if b["vwap"] else 0.0

                # Candidate Long (S7)
                if not took_long and b["close"] > orh and b["close"] > b["vwap"] and rvol >= 1.5 and n_chg >= 0.0:
                    net = sim_trailing(bars, i, is_short=False)
                    if net is not None:
                        samples.append((d, featurize({
                            "is_short": 0.0, "rvol_log": math.log1p(rvol), "or_width_pct": or_pct,
                            "vwap_dist_pct": vwap_dist, "mom_15m_dir_pct": mom15, "nifty_dir_pct": n_chg,
                            "time_progress": h_m / 360.0, "rsi_centered": (b["rsi14"] - 50.0) / 25.0,
                            "day_chg_dir_pct": day_chg, "charge_ratio": 37.0 / 500.0,
                        }), 1.0 if net > 0 else 0.0, net))
                        took_long = True

                # Candidate Short (S8)
                if not took_short and b["close"] < orl and b["close"] < b["vwap"] and rvol >= 1.5 and n_chg <= 0.0:
                    net = sim_trailing(bars, i, is_short=True)
                    if net is not None:
                        samples.append((d, featurize({
                            "is_short": 1.0, "rvol_log": math.log1p(rvol), "or_width_pct": or_pct,
                            "vwap_dist_pct": -vwap_dist, "mom_15m_dir_pct": -mom15, "nifty_dir_pct": -n_chg,
                            "time_progress": h_m / 360.0, "rsi_centered": -(b["rsi14"] - 50.0) / 25.0,
                            "day_chg_dir_pct": -day_chg, "charge_ratio": 37.0 / 500.0,
                        }), 1.0 if net > 0 else 0.0, net))
                        took_short = True

    samples.sort(key=lambda x: x[0])
    split = int(len(samples) * 0.70)
    train_s, test_s = samples[:split], samples[split:]

    X_tr = np.vstack([s[1] for s in train_s])
    y_tr = np.array([s[2] for s in train_s], dtype=np.float64)
    X_te = np.vstack([s[1] for s in test_s])
    y_te = np.array([s[2] for s in test_s], dtype=np.float64)
    net_te = np.array([s[3] for s in test_s], dtype=np.float64)

    w, b, mean, std = fit_logistic_l2(X_tr, y_tr, l2=5.0, lr=0.05, epochs=1000)
    Xn_te = np.clip((X_te - mean) / std, -4.0, 4.0)
    p_te = _sigmoid(Xn_te @ w + b)
    oos_brier = float(np.mean((p_te - y_te) ** 2))
    oos_acc = float(np.mean((p_te >= 0.5) == (y_te >= 0.5)))

    # Out-of-sample filtered performance (only take trades where model guesses win_prob >= 52%)
    mask = p_te >= 0.52
    filt_n = int(mask.sum())
    filt_net = float(net_te[mask].sum()) if filt_n else 0.0
    filt_wr = float(y_te[mask].mean() * 100.0) if filt_n else 0.0
    unfilt_net = float(net_te.sum())

    # Refit on 100% of historical samples for live deployment
    X_all = np.vstack([s[1] for s in samples])
    y_all = np.array([s[2] for s in samples], dtype=np.float64)
    w_all, b_all, mean_all, std_all = fit_logistic_l2(X_all, y_all, l2=5.0, lr=0.05, epochs=1000)

    model = load_model()
    model.update({
        "trained_at_ist": dt.datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
        "mean": [round(float(v), 5) for v in mean_all],
        "std": [round(float(v), 5) for v in std_all],
        "weights": [round(float(v), 5) for v in w_all],
        "bias": round(float(b_all), 5),
        "bootstrap_samples": len(samples),
        "oos_metrics": {
            "train_samples": len(train_s),
            "test_samples": len(test_s),
            "oos_brier_score": round(oos_brier, 4),
            "oos_accuracy_pct": round(oos_acc * 100.0, 1),
            "oos_unfiltered_net_inr": round(unfilt_net, 2),
            "oos_filtered_trades_p52": filt_n,
            "oos_filtered_win_rate_pct": round(filt_wr, 1),
            "oos_filtered_net_inr": round(filt_net, 2),
        },
    })
    save_model(model)
    return model


if __name__ == "__main__":
    m = bootstrap_from_60d_history()
    print(json.dumps({"bootstrap_samples": m["bootstrap_samples"], "oos_metrics": m["oos_metrics"], "weights": dict(zip(FEATURE_NAMES, m["weights"]))}, indent=2))
