import json
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import akshare as ak
import pandas as pd
import yfinance as yf

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config" / "sectors.json"
NAMES_PATH = ROOT / "config" / "names.json"
OUT_PATH = ROOT / "docs" / "sector_flows.json"
CCASS_LATEST_URL = "https://gtong814.github.io/hk-ccass-dashboard2/data/latest.json"
HKT = timezone(timedelta(hours=8))


def norm_code(code: str) -> str:
    return str(code).upper().replace(".HK", "").strip().zfill(5)


def clean_zero(val: float) -> float:
    v = round(float(val or 0.0), 0)
    return 0.0 if v == 0 else v


def load_previous() -> dict | None:
    if not OUT_PATH.exists():
        return None
    try:
        return json.loads(OUT_PATH.read_text(encoding="utf-8"))
    except Exception:
        return None


def save_payload(payload: dict) -> None:
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def load_stock_names() -> dict[str, str]:
    names: dict[str, str] = {}

    if NAMES_PATH.exists():
        try:
            raw = json.loads(NAMES_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if k and v:
                        names[norm_code(k)] = str(v).strip()
        except Exception:
            pass

    try:
        req = urllib.request.Request(
            CCASS_LATEST_URL,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            payload = json.loads(resp.read().decode("utf-8"))

        rows = (
            payload.get("rows")
            or payload.get("stocks")
            or payload.get("items")
            or payload.get("data")
            or []
        )
        if isinstance(rows, dict):
            rows = list(rows.values())

        for item in rows:
            if not isinstance(item, dict):
                continue
            code_raw = item.get("code") or item.get("symbol") or item.get("ticker")
            name_raw = (
                item.get("name")
                or item.get("name_tc")
                or item.get("stock_name")
                or item.get("chi_name")
            )
            if code_raw and name_raw:
                names.setdefault(norm_code(code_raw), str(name_raw).strip())
    except Exception:
        pass

    return names


def pick_col(df: pd.DataFrame, candidates: list[str]) -> str | None:
    for col in candidates:
        if col in df.columns:
            return col
    return None


def build_sectors_payload(
    sectors_cfg: dict[str, list[str]],
    quote_map: dict[str, dict],
    now_hkt: str,
    source: str,
    status: str = "ok",
) -> dict:
    results = []
    for sector_name, codes in sectors_cfg.items():
        norm_codes = [norm_code(c) for c in codes]
        rows = [dict(quote_map[c]) for c in norm_codes if c in quote_map]
        if not rows:
            continue

        rows.sort(key=lambda x: x["est_flow_hkd"], reverse=True)
        turnover_sum = sum(r["turnover_hkd"] for r in rows)
        net_est = sum(r["est_flow_hkd"] for r in rows)
        avg_chg = sum(r["chg_pct"] for r in rows) / len(rows)

        results.append(
            {
                "sector": sector_name,
                "matched_count": len(rows),
                "total_configured": len(norm_codes),
                "avg_chg_pct": round(avg_chg, 2),
                "turnover_sum_hkd": clean_zero(turnover_sum),
                "est_net_flow_hkd": clean_zero(net_est),
                "leaders": rows[:3],
                "stocks": rows,
            }
        )

    results.sort(key=lambda x: x["est_net_flow_hkd"], reverse=True)
    return {
        "updated_at": now_hkt,
        "source": source,
        "status": status,
        "sectors": results,
    }


def fetch_from_akshare(
    sectors_cfg: dict[str, list[str]],
    names: dict[str, str],
    now_hkt: str,
) -> dict | None:
    try:
        spot = ak.stock_hk_spot_em()
    except Exception as exc:
        print(f"[WARN] akshare failed: {type(exc).__name__}: {exc}")
        return None

    if spot is None or spot.empty:
        print("[WARN] akshare returned empty DataFrame")
        return None

    code_col = pick_col(spot, ["代码", "代碼", "code"])
    name_col = pick_col(spot, ["名称", "名稱", "name"])
    price_col = pick_col(spot, ["最新价", "最新價", "price"])
    amt_col = pick_col(spot, ["成交额", "成交額", "amount"])
    chg_col = pick_col(spot, ["涨跌幅", "漲跌幅", "pct_chg"])
    if not code_col:
        return None

    df = spot.copy()
    df[code_col] = df[code_col].map(norm_code)
    indexed = df.set_index(code_col)

    all_codes = sorted({norm_code(c) for codes in sectors_cfg.values() for c in codes})
    quote_map: dict[str, dict] = {}

    for code in all_codes:
        if code not in indexed.index:
            continue
        row = indexed.loc[code]
        if isinstance(row, pd.DataFrame):
            row = row.iloc[0]

        price = float(pd.to_numeric(row.get(price_col, 0), errors="coerce") or 0.0) if price_col else 0.0
        chg = float(pd.to_numeric(row.get(chg_col, 0), errors="coerce") or 0.0) if chg_col else 0.0
        amt = float(pd.to_numeric(row.get(amt_col, 0), errors="coerce") or 0.0) if amt_col else 0.0
        em_name = str(row.get(name_col, "")).strip() if name_col else ""
        label = names.get(code) or em_name or f"{int(code):04d}.HK"

        direction = 1 if chg > 0 else (-1 if chg < 0 else 0)
        quote_map[code] = {
            "code": code,
            "name": label,
            "price": round(price, 3),
            "chg_pct": round(chg, 2),
            "turnover_hkd": clean_zero(amt),
            "est_flow_hkd": clean_zero(amt * direction),
        }

    if not quote_map:
        return None

    return build_sectors_payload(
        sectors_cfg=sectors_cfg,
        quote_map=quote_map,
        now_hkt=now_hkt,
        source="akshare_stock_hk_spot_em",
        status="ok",
    )


def extract_ticker_df(df: pd.DataFrame, ticker: str) -> pd.DataFrame | None:
    if df is None or df.empty:
        return None
    if isinstance(df.columns, pd.MultiIndex):
        lvl0 = set(df.columns.get_level_values(0))
        lvl1 = set(df.columns.get_level_values(1))
        if ticker in lvl0:
            return df[ticker]
        if ticker in lvl1:
            return df.xs(ticker, axis=1, level=1)
        return None
    return df


def fetch_from_yfinance(
    sectors_cfg: dict[str, list[str]],
    names: dict[str, str],
    now_hkt: str,
) -> dict | None:
    all_codes = sorted({norm_code(c) for codes in sectors_cfg.values() for c in codes})
    tickers = [f"{int(c):04d}.HK" for c in all_codes]
    if not tickers:
        return None

    try:
        df = yf.download(
            tickers=tickers,
            period="10d",
            interval="1d",
            group_by="ticker",
            auto_adjust=False,
            progress=False,
            threads=True,
        )
    except Exception as exc:
        print(f"[WARN] yfinance failed: {type(exc).__name__}: {exc}")
        return None

    if df is None or df.empty:
        return None

    quote_map: dict[str, dict] = {}
    for code, ticker in zip(all_codes, tickers):
        sub = extract_ticker_df(df, ticker)
        if sub is None or sub.empty or "Close" not in sub.columns:
            continue

        sub = sub.copy()
        sub["Close"] = pd.to_numeric(sub["Close"], errors="coerce")
        sub = sub.dropna(subset=["Close"])
        if sub.empty:
            continue

        vol_series = (
            pd.to_numeric(sub["Volume"], errors="coerce").fillna(0.0)
            if "Volume" in sub.columns
            else pd.Series(0.0, index=sub.index)
        )
        valid_vol = sub[vol_series > 0]
        use_df = valid_vol if not valid_vol.empty else sub

        last = use_df.iloc[-1]
        close = float(last["Close"])
        vol = float(pd.to_numeric(last.get("Volume", 0.0), errors="coerce") or 0.0)

        prior = sub.loc[: last.name].iloc[:-1]
        prev_close = float(prior.iloc[-1]["Close"]) if not prior.empty else close
        chg_pct = ((close - prev_close) / prev_close * 100.0) if prev_close else 0.0

        turnover = close * vol
        direction = 1 if chg_pct > 0 else (-1 if chg_pct < 0 else 0)
        label = names.get(code) or ticker

        quote_map[code] = {
            "code": code,
            "name": label,
            "price": round(close, 3),
            "chg_pct": round(chg_pct, 2),
            "turnover_hkd": clean_zero(turnover),
            "est_flow_hkd": clean_zero(turnover * direction),
        }

    if not quote_map:
        return None

    return build_sectors_payload(
        sectors_cfg=sectors_cfg,
        quote_map=quote_map,
        now_hkt=now_hkt,
        source="yfinance_fallback (close*volume proxy)",
        status="ok",
    )


def main() -> None:
    sectors_cfg: dict[str, list[str]] = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    now_hkt = datetime.now(HKT).strftime("%Y-%m-%d %H:%M:%S HKT")
    names = load_stock_names()
    prev = load_previous()

    payload = fetch_from_akshare(sectors_cfg, names, now_hkt)
    if payload and payload.get("sectors"):
        save_payload(payload)
        print(f"[OK] akshare updated {len(payload['sectors'])} sectors.")
        return

    payload = fetch_from_yfinance(sectors_cfg, names, now_hkt)
    if payload and payload.get("sectors"):
        save_payload(payload)
        print(f"[OK] yfinance updated {len(payload['sectors'])} sectors.")
        return

    if prev and prev.get("sectors"):
        prev["status"] = "stale (fallback kept)"
        prev["last_attempt_at"] = now_hkt
        save_payload(prev)
        print("[WARN] Both sources failed; preserved previous sectors snapshot.")
        return

    save_payload(
        {
            "updated_at": now_hkt,
            "source": "none",
            "status": "error:no_data",
            "sectors": [],
        }
    )
    print("[ERROR] Both sources failed and no previous cache exists.")


if __name__ == "__main__":
    main()
