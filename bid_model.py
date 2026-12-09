#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
競拍「最低得標價」預測模型（純標準函式庫，無需安裝套件）。

每次執行：
1. 從證交所競拍公告抓取已開標的股票競拍結果（略過可轉債），保留最近 HISTORY_SIZE 筆，
   並補上每檔「投標開始前」的興櫃均價與新聞篇數，存成 docs/auction_history.json。
2. 以歷史資料重新擬合：ln(最低得標價/底價) = a + b·ln(興櫃價/底價) + c·ln(競拍張數) + d·ln(1+新聞篇數)。
   變數組合用「逐檔往前推」回測挑選：只有加入後回測誤差確實下降的變數才會被採用。
3. 用擬合誤差的分位數換算 A/B/C 三張單的出價與得標機率。
4. 把每檔進行中標的的預測存進 docs/bid_predictions.json，開標後自動對帳。
"""

import datetime
import json
import math
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import scraper

DOCS_DIR = Path(__file__).resolve().parent / "docs"
HISTORY_PATH = DOCS_DIR / "auction_history.json"
PREDICTIONS_PATH = DOCS_DIR / "bid_predictions.json"

HISTORY_SIZE = 100  # 用來擬合的歷史競拍筆數
NEWS_WINDOW_DAYS = 30  # 新聞熱度：投標開始日前 N 天內的報導篇數
MIN_FIT_SAMPLES = 30  # 可用樣本少於此數就不啟用模型（退回原本的固定倍數規則）
A_MARKUP = 1.03  # A 單：預測最低得標價 +3%
B_QUANTILE = 0.75  # B 單：涵蓋 75% 歷史誤差
C_QUANTILE = 0.90  # C 單：涵蓋 90% 歷史誤差（確定得標）
RECENT_WINDOW = 20  # 近期市場冷熱校正：取最近 N 檔的誤差中位數

FEATURE_LABELS = {
    "em": "興櫃價相對底價的溢價",
    "lots": "競拍張數",
    "news": f"投標前 {NEWS_WINDOW_DAYS} 天新聞篇數",
}
# 候選變數組合：興櫃溢價為必要變數，其餘由回測決定是否採用
CANDIDATE_FEATURE_SETS = [["em"], ["em", "lots"], ["em", "news"], ["em", "lots", "news"]]


# --------------------------------------------------------------------------- #
# 資料蒐集
# --------------------------------------------------------------------------- #
def _tw_today() -> datetime.date:
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).date()


def fetch_emerging_ref_price(code: str, before: datetime.date) -> float:
    """取得 `before` 之前最後一個交易日的興櫃成交均價（櫃買中心興櫃個股歷史行情）；查無資料回傳 0。"""
    found: List[Tuple[datetime.date, float]] = []
    year, month = before.year, before.month
    for _ in range(2):  # 當月沒有符合的交易日時，再往前找一個月
        url = (
            "https://www.tpex.org.tw/www/zh-tw/emerging/historical"
            f"?type=Monthly&date={year}/{month:02d}/01&code={urllib.parse.quote(code)}&response=json"
        )
        try:
            payload = json.loads(scraper._http_get(url, timeout=20).decode("utf-8", "ignore"))
            for row in (payload.get("tables") or [{}])[0].get("data") or []:
                parts = str(row[0]).split("/")
                day = datetime.date(int(parts[0]) + 1911, int(parts[1]), int(parts[2]))
                avg_price = scraper.parse_float(str(row[5]))
                if day < before and avg_price > 0:
                    found.append((day, avg_price))
        except Exception as e:
            print(f"[WARN] 興櫃歷史行情 ({code} {year}/{month:02d}) 讀取失敗: {e}")
        if found:
            break
        month -= 1
        if month < 1:
            year, month = year - 1, 12
        time.sleep(0.3)
    return max(found)[1] if found else 0.0


def fetch_news_count(name: str, before: datetime.date) -> int:
    """`before` 之前 NEWS_WINDOW_DAYS 天內，Google 新聞上與該公司上市櫃/競拍相關的報導篇數（上限 100）；失敗回傳 -1。"""
    after = before - datetime.timedelta(days=NEWS_WINDOW_DAYS)
    query = f'"{name}" (競拍 OR 興櫃 OR 上市 OR 上櫃) after:{after.isoformat()} before:{before.isoformat()}'
    url = f"{scraper.GOOGLE_NEWS_RSS_URL}?q={urllib.parse.quote(query)}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"
    for attempt in range(3):
        try:
            return scraper._http_get(url, timeout=20).decode("utf-8", "ignore").count("<item>")
        except Exception as e:
            if attempt == 2:
                print(f"[WARN] 新聞篇數 ({name}) 讀取失敗: {e}")
            time.sleep(1.5)
    return -1


def _fetch_completed_stock_auctions() -> List[Dict[str, Any]]:
    """抓取今年與去年已開標、未取消的股票競拍結果（略過可轉債），依開標日由新到舊排序。"""
    today = _tw_today()
    rows: List[List[str]] = []
    for year in (today.year, today.year - 1):
        try:
            raw = scraper._http_get(f"{scraper.TWSE_AUCTION_API_URL}?date={year}0101&response=json")
            rows.extend(json.loads(raw.decode("utf-8")).get("data") or [])
        except Exception as e:
            print(f"[WARN] 無法取得 {year} 年競拍結果: {e}")

    records: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        if len(row) < 25:
            continue
        issue_type = str(row[5]).strip()
        cancelled = str(row[25]).strip() if len(row) > 25 else ""
        floor_price = scraper.parse_float(str(row[10]))
        lowest_win = scraper.parse_float(str(row[21]))
        open_date = scraper.parse_twse_date(str(row[1]))
        bid_start = scraper.parse_twse_date(str(row[7]))
        if "債" in issue_type or cancelled or floor_price <= 0 or lowest_win <= 0 or not open_date or not bid_start:
            continue
        code = str(row[3]).strip()
        key = f"{code}_{open_date.isoformat()}"
        records[key] = {
            "key": key,
            "code": code,
            "name": str(row[2]).strip(),
            "market": str(row[4]).strip(),
            "bid_start": bid_start.isoformat(),
            "open_date": open_date.isoformat(),
            "floor_price": floor_price,
            "auction_lots": scraper.parse_float(str(row[9])),
            "lowest_win": lowest_win,
            "highest_win": scraper.parse_float(str(row[22])),
            "avg_win": scraper.parse_float(str(row[23])),
            "underwriting_price": scraper.parse_float(str(row[24])),
            "qualified_bids": scraper.parse_float(str(row[19])),
            "qualified_lots": scraper.parse_float(str(row[20])),
        }
    return sorted(records.values(), key=lambda r: (r["open_date"], r["code"]), reverse=True)


def _load_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def update_history() -> List[Dict[str, Any]]:
    """更新歷史資料檔：只對新出現的開標結果補抓興櫃價與新聞篇數，已有的沿用。"""
    cached = {r.get("key"): r for r in _load_json(HISTORY_PATH, {}).get("records", [])}
    completed = _fetch_completed_stock_auctions()[:HISTORY_SIZE]
    if not completed:
        # 證交所連不上時沿用既有檔案，不覆寫
        return sorted(cached.values(), key=lambda r: (r["open_date"], r["code"]), reverse=True)

    records = []
    for rec in completed:
        old = cached.get(rec["key"]) or {}
        bid_start = datetime.date.fromisoformat(rec["bid_start"])
        rec["emerging_price"] = old.get("emerging_price")
        rec["news_count"] = old.get("news_count")
        if rec["emerging_price"] is None:
            rec["emerging_price"] = fetch_emerging_ref_price(rec["code"], bid_start)
        if rec["news_count"] is None or rec["news_count"] < 0:
            rec["news_count"] = fetch_news_count(rec["name"], bid_start)
            time.sleep(0.4)
        records.append(rec)

    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    HISTORY_PATH.write_text(
        json.dumps({"updated": _tw_today().isoformat(), "records": records}, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    return records


# --------------------------------------------------------------------------- #
# 迴歸與回測
# --------------------------------------------------------------------------- #
def _features(rec: Dict[str, Any], names: Sequence[str]) -> List[float]:
    values = {
        "em": math.log(rec["emerging_price"] / rec["floor_price"]),
        "lots": math.log(max(rec["auction_lots"], 1.0)),
        "news": math.log(1.0 + max(rec.get("news_count") or 0, 0)),
    }
    return [values[n] for n in names]


def _ols(X: List[List[float]], y: List[float]) -> List[float]:
    """最小平方法（含截距），以高斯消去法解正規方程式。回傳 [截距, 係數...]。"""
    n, k = len(y), len(X[0]) + 1
    A = [[1.0] + list(row) for row in X]
    M = [[sum(A[t][i] * A[t][j] for t in range(n)) for j in range(k)] for i in range(k)]
    v = [sum(A[t][i] * y[t] for t in range(n)) for i in range(k)]
    for i in range(k):
        pivot = max(range(i, k), key=lambda r: abs(M[r][i]))
        M[i], M[pivot] = M[pivot], M[i]
        v[i], v[pivot] = v[pivot], v[i]
        if abs(M[i][i]) < 1e-12:
            raise ValueError("變數共線，無法擬合")
        for r in range(i + 1, k):
            f = M[r][i] / M[i][i]
            for c in range(i, k):
                M[r][c] -= f * M[i][c]
            v[r] -= f * v[i]
    beta = [0.0] * k
    for i in range(k - 1, -1, -1):
        beta[i] = (v[i] - sum(M[i][c] * beta[c] for c in range(i + 1, k))) / M[i][i]
    return beta


def _predict_log(beta: List[float], x: List[float]) -> float:
    return beta[0] + sum(b * xi for b, xi in zip(beta[1:], x))


def _quantile(values: List[float], q: float) -> float:
    s = sorted(values)
    pos = (len(s) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def _recent_adjustment(residuals: List[float]) -> float:
    """近期市場冷熱校正值：最近 RECENT_WINDOW 檔擬合誤差的中位數（近期普遍標得比預測低時為負）。"""
    return _quantile(residuals[-RECENT_WINDOW:], 0.5)


def _walk_forward_residuals(X: List[List[float]], y: List[float], start: int, recent: bool = False) -> List[float]:
    """逐檔往前推：預測第 i 檔時只用第 i 檔之前的資料擬合。回傳各檔的樣本外誤差（對數）。"""
    out = []
    for i in range(start, len(y)):
        beta = _ols(X[:i], y[:i])
        pred = _predict_log(beta, X[i])
        if recent:
            pred += _recent_adjustment([yi - _predict_log(beta, xi) for yi, xi in zip(y[:i], X[:i])])
        out.append(y[i] - pred)
    return out


def _mean_abs_pct(log_errors: List[float]) -> float:
    return sum(abs(math.exp(e) - 1.0) for e in log_errors) / len(log_errors) * 100.0


def fit_model(records: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """用歷史競拍結果擬合模型。可用樣本不足時回傳 None。"""
    usable = [
        r for r in records
        if (r.get("emerging_price") or 0) > 0 and r["floor_price"] > 0 and r["lowest_win"] > 0
    ]
    usable.sort(key=lambda r: (r["open_date"], r["code"]))  # 由舊到新，回測才不會偷看未來
    if len(usable) < MIN_FIT_SAMPLES:
        return None

    y = [math.log(r["lowest_win"] / r["floor_price"]) for r in usable]
    start = max(20, len(usable) * 2 // 5)

    candidates = []
    for names in CANDIDATE_FEATURE_SETS:
        if "news" in names and any((r.get("news_count") is None or r["news_count"] < 0) for r in usable):
            continue
        X = [_features(r, names) for r in usable]
        for recent in (False, True):
            try:
                wf = _walk_forward_residuals(X, y, start, recent=recent)
            except ValueError:
                continue
            candidates.append(
                {
                    "features": names,
                    "recent": recent,
                    "backtest_mean_abs_err_pct": round(_mean_abs_pct(wf), 2),
                    "_wf": wf,
                    "_X": X,
                }
            )
    if not candidates:
        return None

    # 設定越簡單越穩健：多加一個變數（或近期校正）必須讓回測誤差下降至少 0.2 個百分點才採用
    candidates.sort(key=lambda c: len(c["features"]) + (1 if c["recent"] else 0))
    best = candidates[0]
    for cand in candidates[1:]:
        if cand["backtest_mean_abs_err_pct"] < best["backtest_mean_abs_err_pct"] - 0.2:
            best = cand

    beta = _ols(best["_X"], y)
    in_sample = [yi - _predict_log(beta, xi) for yi, xi in zip(y, best["_X"])]
    market_adj = _recent_adjustment(in_sample) if best["recent"] else 0.0
    # 出價分位數與得標機率一律採用「樣本外」回測誤差，避免高估模型準度
    wf = best["_wf"]
    residuals = wf
    wf_records = usable[start:]

    # 回測：三張單若照當時的預測出價，歷史上的得標率與多付比例（前 15 檔用來累積誤差分布，不計分）
    warmup = 15

    def _tier_backtest(log_markup_fn) -> Dict[str, float]:
        wins, total, overpay = 0, 0, []
        for i, (rec, err) in enumerate(zip(wf_records, wf)):
            if i < warmup:
                continue
            total += 1
            pred = rec["lowest_win"] / math.exp(err)  # 當時樣本外預測的最低得標價
            bid = max(rec["floor_price"], pred * math.exp(log_markup_fn(wf[:i])))
            if bid >= rec["lowest_win"]:
                wins += 1
                overpay.append(bid / rec["lowest_win"] - 1.0)
        return {
            "n": total,
            "win_rate_pct": round(wins / total * 100.0, 1) if total else 0.0,
            "median_overpay_pct": round(_quantile(overpay, 0.5) * 100.0, 1) if overpay else 0.0,
        }

    baseline = [math.log(r["lowest_win"] / (r["floor_price"] * 1.18)) for r in wf_records]
    return {
        "features": best["features"],
        "feature_labels": [FEATURE_LABELS[n] for n in best["features"]],
        "coefficients": [round(b, 4) for b in beta],
        "recent_adjustment_used": best["recent"],
        "recent_adjustment": round(market_adj, 4),
        "recent_adjustment_pct": round((math.exp(market_adj) - 1.0) * 100.0, 1),
        "residuals": [round(e, 4) for e in residuals],
        "n_samples": len(usable),
        "sample_from": usable[0]["open_date"],
        "sample_to": usable[-1]["open_date"],
        "residual_sd": round(math.sqrt(sum(e * e for e in residuals) / len(residuals)), 4),
        "backtest_n": len(wf),
        "backtest_mean_abs_err_pct": best["backtest_mean_abs_err_pct"],
        "backtest_median_abs_err_pct": round(_quantile([abs(math.exp(e) - 1.0) * 100.0 for e in wf], 0.5), 2),
        "baseline_mean_abs_err_pct": round(_mean_abs_pct(baseline), 2),
        "candidates": [
            {
                "features": c["features"],
                "feature_labels": [FEATURE_LABELS[n] for n in c["features"]],
                "recent": c["recent"],
                "backtest_mean_abs_err_pct": c["backtest_mean_abs_err_pct"],
                "selected": c is best,
            }
            for c in candidates
        ],
        "news_used": "news" in best["features"],
        "tier_backtest": {
            "A": _tier_backtest(lambda past: math.log(A_MARKUP)),
            "B": _tier_backtest(lambda past: _quantile(past, B_QUANTILE)),
            "C": _tier_backtest(lambda past: _quantile(past, C_QUANTILE)),
        },
        "fitted_on": _tw_today().isoformat(),
    }


# --------------------------------------------------------------------------- #
# 預測
# --------------------------------------------------------------------------- #
def _bid_tick(price: float, floor_price: float) -> float:
    """無條件進位到報價級距，再加一個小尾數避開整數與 .5 的撞單價位；不低於底價。"""
    step, tail = (0.1, 0.02) if price < 100 else ((0.5, 0.12) if price < 500 else (1.0, 0.2))
    ticked = math.ceil(price / step - 1e-9) * step + tail
    return round(max(ticked, floor_price), 2)


def predict(model: Dict[str, Any], floor_price: float, emerging_price: float, auction_lots: float, news_count: int) -> Optional[Dict[str, Any]]:
    """預測單一標的的最低得標價與 A/B/C 三張單出價。缺少興櫃價時回傳 None。"""
    if not model or floor_price <= 0 or emerging_price <= 0:
        return None
    if "news" in model["features"] and news_count < 0:
        return None
    rec = {"floor_price": floor_price, "emerging_price": emerging_price, "auction_lots": auction_lots, "news_count": news_count}
    log_ratio = _predict_log(model["coefficients"], _features(rec, model["features"])) + model.get("recent_adjustment", 0.0)
    predicted = max(floor_price, floor_price * math.exp(log_ratio))
    residuals = model["residuals"]

    def _win_prob(bid: float) -> float:
        margin = math.log(bid / (floor_price * math.exp(log_ratio)))
        return round(sum(1 for e in residuals if e <= margin) / len(residuals) * 100.0, 0)

    price_a = _bid_tick(predicted * A_MARKUP, floor_price)
    price_b = _bid_tick(max(predicted * math.exp(_quantile(residuals, B_QUANTILE)), price_a), floor_price)
    price_c = _bid_tick(max(predicted * math.exp(_quantile(residuals, C_QUANTILE)), price_b), floor_price)
    step = 0.1 if price_a < 100 else (0.5 if price_a < 500 else 1.0)
    if price_b <= price_a:
        price_b = round(price_a + step, 2)
    if price_c <= price_b:
        price_c = round(price_b + step, 2)

    return {
        "predicted_lowest_win": round(predicted, 2),
        "predicted_low_band": round(max(floor_price, predicted * math.exp(_quantile(residuals, 0.10))), 2),
        "predicted_high_band": round(predicted * math.exp(_quantile(residuals, 0.90)), 2),
        "emerging_price": emerging_price,
        "news_count": news_count,
        "tiers": {
            "A": {"price": price_a, "win_prob_pct": _win_prob(price_a)},
            "B": {"price": price_b, "win_prob_pct": _win_prob(price_b)},
            "C": {"price": price_c, "win_prob_pct": _win_prob(price_c)},
        },
    }


# --------------------------------------------------------------------------- #
# 預測紀錄與開標後對帳
# --------------------------------------------------------------------------- #
def record_predictions_and_score(auctions: List[Dict[str, Any]], history: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    把仍可投標（即將開始/投標中）標的的最新預測寫入紀錄檔；截標後不再更新，保留當時的預測。
    再用已公布的開標結果對帳，回傳實際追蹤成績。
    """
    ledger: Dict[str, Dict[str, Any]] = _load_json(PREDICTIONS_PATH, {}).get("predictions", {})
    today = _tw_today().isoformat()
    actual = {r["key"]: r for r in history}

    for auction in auctions:
        pred = auction.get("bid_prediction")
        open_date = scraper.parse_twse_date(auction.get("open_bid_date", ""))
        if not pred or not open_date:
            continue
        key = f"{auction.get('security_code')}_{open_date.isoformat()}"
        if key in actual or today >= open_date.isoformat():
            continue  # 結果已公布（或今天開標）：此時才做的預測不算數，不寫入紀錄
        if auction.get("status_code") in ("upcoming", "bidding") or key not in ledger:
            ledger[key] = {
                "name": auction.get("security_name"),
                "code": auction.get("security_code"),
                "open_date": open_date.isoformat(),
                "predicted_on": today,
                "frozen": auction.get("status_code") not in ("upcoming", "bidding"),
                "floor_price": scraper.parse_float(str(auction.get("min_price", "0"))),
                "predicted_lowest_win": pred["predicted_lowest_win"],
                "price_a": pred["tiers"]["A"]["price"],
                "price_b": pred["tiers"]["B"]["price"],
                "price_c": pred["tiers"]["C"]["price"],
            }

    scored = []
    for key, entry in ledger.items():
        result = actual.get(key)
        if not result or entry.get("predicted_on", "") >= entry.get("open_date", ""):
            continue
        low = result["lowest_win"]
        entry["actual_lowest_win"] = low
        entry["error_pct"] = round((entry["predicted_lowest_win"] / low - 1.0) * 100.0, 1)
        for tier in ("a", "b", "c"):
            entry[f"won_{tier}"] = entry[f"price_{tier}"] >= low
        scored.append(entry)

    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    PREDICTIONS_PATH.write_text(
        json.dumps({"updated": today, "predictions": ledger}, ensure_ascii=False, indent=1), encoding="utf-8"
    )

    scored.sort(key=lambda e: e["open_date"], reverse=True)
    summary: Dict[str, Any] = {"scored_count": len(scored), "recent": scored[:10]}
    if scored:
        summary["mean_abs_err_pct"] = round(sum(abs(e["error_pct"]) for e in scored) / len(scored), 1)
        for tier in ("a", "b", "c"):
            summary[f"win_rate_{tier}_pct"] = round(sum(1 for e in scored if e[f"won_{tier}"]) / len(scored) * 100.0, 0)
    return summary


def public_model_summary(model: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """給網頁顯示用的模型摘要（去掉逐筆誤差）。"""
    if not model:
        return {"available": False, "note": f"可用的歷史競拍樣本不足 {MIN_FIT_SAMPLES} 筆，暫時沿用固定倍數規則。"}
    out = {k: v for k, v in model.items() if k != "residuals"}
    out["available"] = True
    terms = [f"{model['coefficients'][0]:+.3f}"]
    symbols = {"em": "ln(興櫃價/底價)", "lots": "ln(競拍張數)", "news": "ln(1+新聞篇數)"}
    for name, coef in zip(model["features"], model["coefficients"][1:]):
        terms.append(f"{coef:+.3f}×{symbols[name]}")
    if model.get("recent_adjustment_used"):
        terms.append(f"{model['recent_adjustment']:+.3f}（近 {RECENT_WINDOW} 檔市場冷熱校正）")
    out["formula"] = "ln(最低得標價/底價) = " + " ".join(terms)
    return out


if __name__ == "__main__":
    hist = update_history()
    fitted = fit_model(hist)
    print(json.dumps(public_model_summary(fitted), ensure_ascii=False, indent=2))
