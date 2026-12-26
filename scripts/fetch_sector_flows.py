import json
from datetime import datetime, timezone, timedelta
from pathlib import Path
import pandas as pd
import akshare as ak
import yfinance as yf

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config" / "sectors.json"
OUT_PATH = ROOT / "docs" / "sector_flows.json"
HKT = timezone(timedelta(hours=8))


def load_previous() -> dict | None:
    if not OUT_PATH.exists():
        return None
    try:
        return json.loads(OUT_PATH.read_text(encoding="utf-8"))
    except Exception:
        return None


def save_payload(payload: dict) -> None:
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def build_from_yfinance(sectors_cfg: dict[str, list[str]], now_hkt: str) -> dict | None:
    all_codes = sorted({c.replace(".HK", "").zfill(5) for codes in sectors_cfg.values() for c in codes})
    tickers = [f"{int(c):04d}.HK" for c in all_codes]
    if not tickers:
        return None

    df = yf.download(tickers, period="5d", interval="1d", group_by="ticker", auto_adjust=False, progress=False, threads=True)
    if df is None or df.empty:
        return None

    quote_map = {}
    for code, tk in zip(all_codes, tickers):
        try:
            sub = df[tk] if isinstance(df.columns, pd.MultiIndex) else df
            sub = sub.dropna(how="all")
            if len(sub) < 1:
                continue
            last = sub.iloc[-1]
            prev_close = float(sub.iloc[-2]["Close"]) if len(sub) >= 2 else float(last["Close"])
            close = float(last["Close"])
            vol = float(last.get("Volume", 0) or 0.0)
            chg_pct = ((close - prev_close) / prev_close * 100.0) if prev_close else 0.0
            turnover = close * vol
            quote_map[code] = {
                "code": code,
                "name": tk,
                "price": round(close, 3),
                "chg_pct": round(chg_pct, 2),
                "turnover_hkd": round(turnover, 0),
                "est_flow_hkd": round(turnover * (1 if chg_pct > 0 else (-1 if chg_pct < 0 else 0)), 0),
            }
        except Exception:
            continue

    if not quote_map:
        return None

    results = []
    for sector_name, codes in sectors_cfg.items():
        norm_codes = [c.replace(".HK", "").zfill(5) for c in codes]
        rows = [quote_map[c] for c in norm_codes if c in quote_map]
        if not rows:
            continue
        rows.sort(key=lambda x: x["est_flow_hkd"], reverse=True)
        turnover_sum = sum(r["turnover_hkd"] for r in rows)
        net_est = sum(r["est_flow_hkd"] for r in rows)
        avg_chg = sum(r["chg_pct"] for r in rows) / len(rows)
        results.append({
            "sector": sector_name,
            "matched_count": len(rows),
            "total_configured": len(norm_codes),
            "avg_chg_pct": round(avg_chg, 2),
            "turnover_sum_hkd": round(turnover_sum, 0),
            "est_net_flow_hkd": round(net_est, 0),
            "leaders": rows[:3],
            "stocks": rows,
        })

    if not results:
        return None

    results.sort(key=lambda x: x["est_net_flow_hkd"], reverse=True)
    return {
        "updated_at": now_hkt,
        "source": "yfinance_fallback (close*volume proxy)",
        "status": "ok",
        "sectors": results,
    }


def main() -> None:
    sectors_cfg: dict[str, list[str]] = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    now_hkt = datetime.now(HKT).strftime("%Y-%m-%d %H:%M:%S HKT")
    prev = load_previous()

    # 1) 先嘗試 akshare（若被 Push2RateLimitError 擋掉，不直接寫空）
    try:
        spot = ak.stock_hk_spot_em()
        if spot is not None and not spot.empty:
            code_col = next((c for c in ["代码", "代碼", "code"] if c in spot.columns), None)
            name_col = next((c for c in ["名称", "名稱", "name"] if c in spot.columns), None)
            price_col = next((c for c in ["最新价", "最新價", "price"] if c in spot.columns), None)
            amt_col = next((c for c in ["成交额", "成交額", "amount"] if c in spot.columns), None)
            chg_col = next((c for c in ["涨跌幅", "漲跌幅", "pct_chg"] if c in spot.columns), None)
            if code_col:
                spot = spot.copy()
                spot[code_col] = spot[code_col].astype(str).str.replace(".HK", "", regex=False).str.zfill(5)
                indexed = spot.set_index(code_col)
                results = []
                for sector_name, codes in sectors_cfg.items():
                    norm_codes = [c.replace(".HK", "").zfill(5) for c in codes]
                    rows = []
                    for code in norm_codes:
                        if code not in indexed.index:
                            continue
                        r = indexed.loc[code]
                        if isinstance(r, pd.DataFrame):
                            r = r.iloc[0]
                        amt = float(pd.to_numeric(r.get(amt_col, 0), errors="coerce") or 0.0) if amt_col else 0.0
                        chg = float(pd.to_numeric(r.get(chg_col, 0), errors="coerce") or 0.0) if chg_col else 0.0
                        price = float(pd.to_numeric(r.get(price_col, 0), errors="coerce") or 0.0) if price_col else 0.0
                        name = str(r.get(name_col, code)) if name_col else code
                        rows.append({
                            "code": code,
                            "name": name,
                            "price": round(price, 3),
                            "chg_pct": round(chg, 2),
                            "turnover_hkd": round(amt, 0),
                            "est_flow_hkd": round(amt * (1 if chg > 0 else (-1 if chg < 0 else 0)), 0),
                        })
                    if rows:
                        rows.sort(key=lambda x: x["est_flow_hkd"], reverse=True)
                        results.append({
                            "sector": sector_name,
                            "matched_count": len(rows),
                            "total_configured": len(norm_codes),
                            "avg_chg_pct": round(sum(x["chg_pct"] for x in rows) / len(rows), 2),
                            "turnover_sum_hkd": round(sum(x["turnover_hkd"] for x in rows), 0),
                            "est_net_flow_hkd": round(sum(x["est_flow_hkd"] for x in rows), 0),
                            "leaders": rows[:3],
                            "stocks": rows,
                        })
                if results:
                    results.sort(key=lambda x: x["est_net_flow_hkd"], reverse=True)
                    save_payload({
                        "updated_at": now_hkt,
                        "source": "akshare_stock_hk_spot_em",
                        "status": "ok",
                        "sectors": results,
                    })
                    return
    except Exception as exc:
        print(f"[WARN] akshare failed: {type(exc).__name__}: {exc}")

    # 2) 改用 yfinance 備援
    yf_payload = build_from_yfinance(sectors_cfg, now_hkt)
    if yf_payload:
        save_payload(yf_payload)
        return

    # 3) 兩者皆失敗時，保留既有有效 sectors，只更新狀態提示
    if prev and prev.get("sectors"):
        prev["status"] = "stale (rate-limited)"
        prev["last_attempt_at"] = now_hkt
        save_payload(prev)
        print("[WARN] Kept previous non-empty sectors snapshot.")
    else:
        print("[ERROR] Both sources failed and no valid cache exists.")


if __name__ == "__main__":
    main()
