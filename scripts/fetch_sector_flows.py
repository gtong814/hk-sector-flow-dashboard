import json
from datetime import datetime, timezone, timedelta
from pathlib import Path
import pandas as pd
import akshare as ak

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


def pick_col(df: pd.DataFrame, candidates: list[str]) -> str | None:
    for c in candidates:
        if c in df.columns:
            return c
    return None


def main() -> None:
    sectors_cfg: dict[str, list[str]] = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    now_hkt = datetime.now(HKT).strftime("%Y-%m-%d %H:%M:%S HKT")

    try:
        spot = ak.stock_hk_spot_em()
    except Exception as exc:
        prev = load_previous()
        if prev:
            prev["status"] = f"stale (fallback: {type(exc).__name__})"
            prev["last_attempt_at"] = now_hkt
            save_payload(prev)
            print(f"[WARN] Fetch failed ({exc}), kept previous snapshot.")
            return
        save_payload({
            "updated_at": now_hkt,
            "source": "akshare_stock_hk_spot_em",
            "status": f"error:{type(exc).__name__}",
            "sectors": [],
        })
        print(f"[ERROR] Fetch failed ({exc}) and no cache found.")
        return

    if spot is None or spot.empty:
        prev = load_previous()
        if prev:
            prev["status"] = "stale (empty response)"
            prev["last_attempt_at"] = now_hkt
            save_payload(prev)
            return

    code_col = pick_col(spot, ["代码", "代碼", "code"])
    name_col = pick_col(spot, ["名称", "名稱", "name"])
    price_col = pick_col(spot, ["最新价", "最新價", "price"])
    amt_col = pick_col(spot, ["成交额", "成交額", "amount"])
    chg_col = pick_col(spot, ["涨跌幅", "漲跌幅", "pct_chg"])

    if not code_col:
        raise ValueError(f"Unexpected columns from akshare: {list(spot.columns)}")

    spot = spot.copy()
    spot[code_col] = spot[code_col].astype(str).str.replace(".HK", "", regex=False).str.zfill(5)
    indexed = spot.set_index(code_col)

    results = []
    for sector_name, codes in sectors_cfg.items():
        norm_codes = [c.replace(".HK", "").zfill(5) for c in codes]
        rows = []
        net_est = 0.0
        turnover_sum = 0.0
        chg_list = []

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

            # 以漲跌方向加權成交額估算資金流代理值（正向為流入傾向、負向為流出傾向）
            est_flow = amt * (1 if chg > 0 else (-1 if chg < 0 else 0))

            turnover_sum += amt
            net_est += est_flow
            chg_list.append(chg)
            rows.append({
                "code": code,
                "name": name,
                "price": round(price, 3),
                "chg_pct": round(chg, 2),
                "turnover_hkd": round(amt, 0),
                "est_flow_hkd": round(est_flow, 0),
            })

        rows.sort(key=lambda x: x["est_flow_hkd"], reverse=True)
        avg_chg = sum(chg_list) / len(chg_list) if chg_list else 0.0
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

    results.sort(key=lambda x: x["est_net_flow_hkd"], reverse=True)
    save_payload({
        "updated_at": now_hkt,
        "source": "akshare_stock_hk_spot_em (directional turnover proxy)",
        "status": "ok",
        "sectors": results,
    })
    print(f"[OK] Saved {len(results)} sectors to {OUT_PATH}")


if __name__ == "__main__":
    main()
