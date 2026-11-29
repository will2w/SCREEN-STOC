# -*- coding: utf-8 -*-
"""
screener_engine.py
------------------
取長補短優化版：
- 保留威科夫階段判讀、F-Score / Z-Score、跨期分數變化 (Δ) 與短/中線雙軌 Top 10 輸出
- 吸納橫截面分位數縮尾 + Z-Score 與熱點甜蜜點/過熱懲罰，避免多重乘數連乘造成分數極端化
- 改用相對基準指數（預設 ^GSPC）的真實協方差 Beta，並避免 Sortino/Beta 在評分與配置中重複權衡
"""

import os
import time
import random
import json
import urllib.parse
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
import pandas as pd
import numpy as np
import yfinance as yf
from yahooquery import Ticker as YQ_Ticker
from requests import Session


class QuantScreenerEngine:
    HOTSPOT_SWEET_SPOT_MIN = 60.0
    HOTSPOT_SWEET_SPOT_MAX = 83.0

    def __init__(self, watchlist_path="Watchlist_Stocks.xlsx", cache_path="symbol_cache.json", benchmark="^GSPC"):
        self.watchlist_path = watchlist_path
        self.cache_path = cache_path
        self.benchmark = benchmark
        self.dynamic_symbol_map = {}
        self._symbol_cache = self._load_symbol_cache()
        self._history_cache = {}
        self.watchlist = self._load_watchlist()

        self.session = Session()
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9,zh-TW;q=0.8,zh;q=0.7"
        })

    def _load_symbol_cache(self):
        if os.path.exists(self.cache_path):
            try:
                with open(self.cache_path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                return {}
        return {}

    def _save_symbol_cache(self):
        try:
            with open(self.cache_path, "w", encoding="utf-8") as f:
                json.dump(self._symbol_cache, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _load_watchlist(self):
        try:
            if os.path.exists("Watchlist_Stocks.csv"):
                df = pd.read_csv("Watchlist_Stocks.csv")
            elif os.path.exists(self.watchlist_path):
                df = pd.read_excel(self.watchlist_path, sheet_name="Watchlist Stocks")
            else:
                return ["NVIDIA", "E.on", "BASF", "JinkoSolar (ADR)"]

            self.dynamic_symbol_map = {}
            name_col, sym_col = None, None

            for col in df.columns:
                col_lower = str(col).lower()
                if "name" in col_lower or "名稱" in col or "股票名稱" in col:
                    name_col = col
                if "symbol" in col_lower or "ticker" in col_lower or "代碼" in col:
                    sym_col = col

            if name_col and sym_col:
                for _, row in df.iterrows():
                    s_name = str(row[name_col]).strip()
                    s_sym = str(row[sym_col]).strip()
                    if s_name and s_sym and s_sym.lower() != "nan":
                        self.dynamic_symbol_map[s_name] = s_sym
                        self.dynamic_symbol_map[s_sym] = s_sym
                return df[name_col].dropna().astype(str).str.strip().tolist()

            for col in ["Symbol", "Ticker", "代碼", "Stock Name", "股票名稱"]:
                if col in df.columns:
                    return df[col].dropna().astype(str).str.strip().tolist()
            return df.iloc[:, 0].dropna().astype(str).str.strip().tolist()
        except Exception:
            self.dynamic_symbol_map = {}
            return ["NVIDIA", "E.on", "BASF", "JinkoSolar (ADR)"]

    def get_current_market_state(self):
        try:
            tnx = yf.Ticker("^TNX", session=self.session)
            hist = tnx.history(period="1mo")
            current_tnx = float(hist["Close"].dropna().iloc[-1]) if not hist.empty else 4.25
        except Exception:
            current_tnx = 4.25

        if current_tnx < 4.5:
            impulse = "擴張期 (Expansion - 流動性充沛)"
            m2_default = 1.9
        elif current_tnx < 5.0:
            impulse = "中性期 (Neutral)"
            m2_default = 1.2
        else:
            impulse = "收縮期 (Contraction - 防禦為主)"
            m2_default = 0.4

        return {
            "credit_impulse": impulse,
            "m2_gap": m2_default,
            "benchmark_tnx": round(current_tnx, 2),
            "sync_date": datetime.now().strftime("%Y-%m-%d")
        }

    def get_ticker_symbol(self, stock_name):
        name_clean = str(stock_name).strip()
        if name_clean in self._symbol_cache and self._symbol_cache[name_clean]:
            return self._symbol_cache[name_clean]

        if self.dynamic_symbol_map and name_clean in self.dynamic_symbol_map:
            resolved = self.dynamic_symbol_map[name_clean]
            self._symbol_cache[name_clean] = resolved
            self._save_symbol_cache()
            return resolved

        base_query = name_clean
        if "(" in base_query and ")" in base_query:
            base_query = base_query.split("(")[0].strip()
            if self.dynamic_symbol_map and base_query in self.dynamic_symbol_map:
                resolved = self.dynamic_symbol_map[base_query]
                self._symbol_cache[name_clean] = resolved
                self._save_symbol_cache()
                return resolved

        if len(base_query) <= 12 and " " not in base_query and ("." in base_query or base_query.isupper()):
            self._symbol_cache[name_clean] = base_query
            self._save_symbol_cache()
            return base_query

        best_symbol = self._execute_fuzzy_search_fallback(base_query)
        final_symbol = best_symbol if best_symbol else base_query
        self._symbol_cache[name_clean] = final_symbol
        self._save_symbol_cache()
        return final_symbol

    def _execute_fuzzy_search_fallback(self, query_str):
        queries_to_try = [
            query_str,
            query_str.replace(".", "").replace("-", " "),
            query_str.split()[0] if " " in query_str else ""
        ]
        queries_to_try = [q for q in queries_to_try if q]

        for q_var in queries_to_try:
            url = f"https://query2.finance.yahoo.com/v1/finance/search?q={urllib.parse.quote(q_var)}"
            for attempt in range(2):
                try:
                    time.sleep(0.2 * (attempt + 1))
                    res = self.session.get(url, timeout=5)
                    if res.status_code == 200:
                        data = res.json()
                        for q in data.get("quotes", []):
                            sym = q.get("symbol", "")
                            qtype = q.get("quoteType", "")
                            if qtype == "EQUITY" and sym:
                                if not any(ext in sym for ext in [".SG", ".MU", ".DU", ".HM"]):
                                    return sym
                except Exception:
                    continue
        return None

    def _fetch_chart_data(self, symbol, range_str="1y"):
        cache_key = f"{symbol}_{range_str}"
        if cache_key in self._history_cache:
            return self._history_cache[cache_key].copy()

        df = pd.DataFrame()
        clean_symbol = str(symbol).strip()

        for attempt in range(2):
            try:
                time.sleep(random.uniform(0.2, 0.5))
                url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(clean_symbol)}?range={range_str}&interval=1d"
                res = self.session.get(url, timeout=6)
                if res.status_code == 200:
                    data = res.json()
                    result = data.get("chart", {}).get("result", [])
                    if result:
                        res_dict = result[0]
                        timestamps = res_dict.get("timestamp", [])
                        indicators = res_dict.get("indicators", {}).get("quote", [{}])[0]
                        if timestamps and indicators:
                            df = pd.DataFrame({
                                "Open": indicators.get("open", []),
                                "High": indicators.get("high", []),
                                "Low": indicators.get("low", []),
                                "Close": indicators.get("close", []),
                                "Volume": indicators.get("volume", [])
                            }, index=pd.to_datetime(timestamps, unit="s"))
                            df.dropna(subset=["Close"], inplace=True)
                            if not df.empty:
                                self._history_cache[cache_key] = df.copy()
                                return df

                ticker = yf.Ticker(clean_symbol, session=self.session)
                df = ticker.history(period=range_str, timeout=6)
                if not df.empty and "Close" in df.columns and not df["Close"].isnull().all():
                    df = df.dropna(subset=["Close"]).copy()
                    self._history_cache[cache_key] = df.copy()
                    return df
            except Exception:
                pass

        if df.empty or "Close" not in df.columns or df["Close"].isnull().all():
            try:
                time.sleep(0.35)
                yq = YQ_Ticker(clean_symbol)
                yq_df = yq.history(period=range_str, interval="1d")
                if not yq_df.empty:
                    if isinstance(yq_df.index, pd.MultiIndex):
                        yq_df = yq_df.reset_index(level=0, drop=True)
                    if "close" in yq_df.columns:
                        df = pd.DataFrame({
                            "Open": yq_df.get("open", yq_df["close"]),
                            "High": yq_df.get("high", yq_df["close"]),
                            "Low": yq_df.get("low", yq_df["close"]),
                            "Close": yq_df["close"],
                            "Volume": yq_df.get("volume", 100000)
                        }, index=pd.to_datetime(yq_df.index))
                        df.dropna(subset=["Close"], inplace=True)
                        if not df.empty:
                            self._history_cache[cache_key] = df.copy()
                            return df
            except Exception:
                pass

        return df

    def get_currency_symbol(self, currency_code):
        mapping = {
            "USD": "$", "EUR": "€", "GBP": "£", "HKD": "HK$", "CNY": "¥",
            "JPY": "¥", "CHF": "CHF ", "SEK": "kr ", "KRW": "₩"
        }
        return mapping.get(currency_code, (currency_code or "USD") + " ")

    def _calculate_real_fundamental_scores(self, ticker_obj, price):
        try:
            fin = ticker_obj.financials
            bs = ticker_obj.balance_sheet
            cf = ticker_obj.cashflow

            if fin is None or bs is None or fin.empty or bs.empty:
                return 5, 2.5

            def get_row(df, possible_names):
                for name in possible_names:
                    if df is not None and not df.empty and name in df.index:
                        s = pd.to_numeric(df.loc[name], errors="coerce").dropna()
                        if not s.empty:
                            return s
                return None

            net_income_row = get_row(fin, ["Net Income", "Net Income Common Stockholders"])
            oc_row = get_row(cf, ["Operating Cash Flow", "Operating Cashflows", "Cash Flow from Continuing Operating Activities"]) if cf is not None else None
            total_assets_row = get_row(bs, ["Total Assets"])
            total_liab_row = get_row(bs, ["Total Liabilities Net Minority Interest", "Total Debt", "Total Liabilities"])
            retained_row = get_row(bs, ["Retained Earnings"])
            working_cap_row = get_row(bs, ["Working Capital"])
            ebit_row = get_row(fin, ["EBIT", "Operating Income", "Operating Income Loss"])
            revenue_row = get_row(fin, ["Total Revenue", "Operating Revenue"])

            total_assets = float(total_assets_row.iloc[0]) if total_assets_row is not None and len(total_assets_row) > 0 else 1.0
            if total_assets <= 0:
                total_assets = 1.0
            prev_assets = float(total_assets_row.iloc[1]) if total_assets_row is not None and len(total_assets_row) > 1 else total_assets

            f_pts = 5
            if net_income_row is not None and len(net_income_row) > 0 and float(net_income_row.iloc[0]) > 0:
                f_pts += 1
            if oc_row is not None and len(oc_row) > 0 and float(oc_row.iloc[0]) > 0:
                f_pts += 1
            if net_income_row is not None and len(net_income_row) > 1 and prev_assets > 0:
                curr_roa = float(net_income_row.iloc[0]) / total_assets
                prev_roa = float(net_income_row.iloc[1]) / prev_assets
                if curr_roa > prev_roa:
                    f_pts += 1
            if oc_row is not None and net_income_row is not None and len(oc_row) > 0 and len(net_income_row) > 0:
                if float(oc_row.iloc[0]) > float(net_income_row.iloc[0]):
                    f_pts += 1
            f_score = int(max(2, min(9, f_pts)))

            wc = float(working_cap_row.iloc[0]) if working_cap_row is not None and len(working_cap_row) > 0 else total_assets * 0.25
            re = float(retained_row.iloc[0]) if retained_row is not None and len(retained_row) > 0 else total_assets * 0.30
            ebit = float(ebit_row.iloc[0]) if ebit_row is not None and len(ebit_row) > 0 else total_assets * 0.10
            tot_liab = float(total_liab_row.iloc[0]) if total_liab_row is not None and len(total_liab_row) > 0 else total_assets * 0.50
            rev = float(revenue_row.iloc[0]) if revenue_row is not None and len(revenue_row) > 0 else total_assets * 0.80

            shares = 1e9
            try:
                info = getattr(ticker_obj, "info", None) or {}
                sh_val = info.get("sharesOutstanding")
                if sh_val and float(sh_val) > 0:
                    shares = float(sh_val)
            except Exception:
                pass
            mve = price * shares if price > 0 else total_assets

            x1 = wc / total_assets
            x2 = re / total_assets
            x3 = ebit / total_assets
            x4 = mve / tot_liab if tot_liab > 0 else 1.0
            x5 = rev / total_assets

            z = 1.2 * x1 + 1.4 * x2 + 3.3 * x3 + 0.6 * x4 + 0.999 * x5
            z_score = round(max(0.5, min(9.0, float(z))), 2)
            return f_score, z_score
        except Exception:
            return 5, 2.5

    def _calculate_technical_indicators(self, df):
        rsi14 = 50.0
        atr14 = 1.0
        wyckoff_phase = "Phase B 震盪蓄勢"
        sma20 = 0.0
        sma50 = 0.0
        try:
            if df is None or df.empty or "Close" not in df.columns:
                return wyckoff_phase, atr14, rsi14, sma20, sma50

            close = df["Close"].dropna()
            high = df["High"].reindex(close.index).fillna(close) if "High" in df.columns else close
            low = df["Low"].reindex(close.index).fillna(close) if "Low" in df.columns else close
            volume = df["Volume"].reindex(close.index).fillna(100000.0) if "Volume" in df.columns else pd.Series([100000.0] * len(close), index=close.index)

            curr_price = float(close.iloc[-1])
            sma20 = float(close.rolling(window=20).mean().iloc[-1]) if len(close) >= 20 else curr_price
            sma50 = float(close.rolling(window=50).mean().iloc[-1]) if len(close) >= 50 else sma20

            delta = close.diff()
            gain = delta.where(delta > 0, 0.0).rolling(window=14).mean()
            loss = (-delta.where(delta < 0, 0.0)).rolling(window=14).mean()
            rs = gain / loss.replace(0.0, np.nan)
            if not rs.empty and not pd.isna(rs.iloc[-1]):
                rsi14 = float(100.0 - (100.0 / (1.0 + float(rs.iloc[-1]))))
            elif not loss.empty and float(loss.iloc[-1]) == 0.0 and float(gain.iloc[-1]) > 0.0:
                rsi14 = 75.0

            df_tr = pd.DataFrame(index=close.index)
            df_tr["H-L"] = (high - low).abs()
            df_tr["H-PC"] = (high - close.shift(1)).abs()
            df_tr["L-PC"] = (low - close.shift(1)).abs()
            atr_series = df_tr.max(axis=1).rolling(window=14, min_periods=1).mean()
            if not atr_series.empty and not pd.isna(atr_series.iloc[-1]) and float(atr_series.iloc[-1]) > 0:
                atr14 = float(atr_series.iloc[-1])
            else:
                atr14 = curr_price * 0.03

            vol_mean = float(volume.tail(20).mean()) if len(volume) >= 20 else float(volume.mean())
            curr_vol = float(volume.iloc[-1]) if not volume.empty else 100000.0
            is_vol_surge = curr_vol > (vol_mean * 1.5) if vol_mean > 0 else False

            if curr_price > sma20 and sma20 > sma50:
                wyckoff_phase = f"Phase D/E 主升強勢 (RSI:{rsi14:.1f})"
            elif curr_price < sma20 and sma20 < sma50:
                wyckoff_phase = f"Phase E 下降派發 (RSI:{rsi14:.1f})"
            else:
                if is_vol_surge and curr_price <= float(low.tail(20).min()) * 1.03:
                    wyckoff_phase = "Phase C Spring 洗盤 (量增)"
                else:
                    wyckoff_phase = f"Phase B 箱體蓄勢 (RSI:{rsi14:.1f})"

            return wyckoff_phase, atr14, rsi14, sma20, sma50
        except Exception:
            curr_p = float(df["Close"].iloc[-1]) if df is not None and not df.empty and "Close" in df.columns else 100.0
            return wyckoff_phase, curr_p * 0.03, rsi14, curr_p, curr_p

    def _calculate_advanced_risk_metrics(self, df, bench_rets=None):
        try:
            close = df["Close"].dropna()
            daily_rets = close.pct_change().dropna()
            if daily_rets.empty:
                return 1.0, "0.0%", 1.0, 1.0

            downside_rets = daily_rets[daily_rets < 0]
            downside_std = float(downside_rets.std() * np.sqrt(252)) if not downside_rets.empty else 0.01
            if downside_std <= 1e-6:
                downside_std = 0.01
            risk_free_rate = 0.0425
            annual_return = float(daily_rets.mean() * 252)
            sortino = round(max(-2.0, min(5.0, (annual_return - risk_free_rate) / downside_std)), 2)

            cum_returns = (1.0 + daily_rets).cumprod()
            peak = cum_returns.cummax()
            drawdown = (cum_returns - peak) / peak
            mdd = float(drawdown.min()) if not drawdown.empty else 0.0
            mdd_str = f"{round(mdd * 100, 2)}%"

            beta = 1.0
            if bench_rets is not None and not bench_rets.empty:
                aligned = pd.concat([daily_rets.rename("s"), bench_rets.rename("b")], axis=1).dropna()
                b_var = float(aligned["b"].var())
                if len(aligned) >= 20 and b_var > 1e-9:
                    beta = float(aligned["s"].cov(aligned["b"]) / b_var)
                else:
                    beta = float(1.0 + (daily_rets.std() - 0.015) * 8.0)
            else:
                beta = float(1.0 + (daily_rets.std() - 0.015) * 8.0)
            beta = round(max(0.2, min(2.5, beta)), 2)

            abs_mdd = abs(mdd) if abs(mdd) > 0.001 else 0.01
            calmar = round(max(-3.0, min(6.0, annual_return / abs_mdd)), 2)

            return sortino, mdd_str, beta, calmar
        except Exception:
            return 1.0, "0.0%", 1.0, 1.0

    @staticmethod
    def _cross_sectional_zscore(series):
        s = pd.to_numeric(series, errors="coerce").fillna(0.0)
        if len(s) < 2:
            return pd.Series(0.0, index=s.index)
        lower, upper = s.quantile(0.05), s.quantile(0.95)
        s_clipped = s.clip(lower=lower, upper=upper)
        std = float(s_clipped.std())
        if std < 1e-8:
            return pd.Series(0.0, index=s.index)
        return ((s_clipped - float(s_clipped.mean())) / std).clip(-3.0, 3.0)

    def _compute_hotspot_and_adj(self, mom_1m, mom_3m, mom_12_1, atr_pct, vol_ratio=1.0):
        accel = float(mom_1m) - (float(mom_3m) / 3.0)
        h_score = (
            np.clip((accel + 0.03) / 0.18, 0.0, 1.0) * 35.0
            + np.clip((float(mom_12_1) + 0.05) / 0.65, 0.0, 1.0) * 25.0
            + np.clip((float(vol_ratio) - 0.8) / 1.2, 0.0, 1.0) * 20.0
            + np.clip((float(atr_pct) - 0.012) / 0.045, 0.0, 1.0) * 20.0
        )
        h_val = round(float(np.clip(h_score, 0.0, 100.0)), 1)
        overheated = (h_val > self.HOTSPOT_SWEET_SPOT_MAX) or (float(mom_1m) > 0.28 and float(atr_pct) > 0.042)
        if overheated:
            adj = -min(0.35, 0.12 + max(0.0, h_val - self.HOTSPOT_SWEET_SPOT_MAX) * 0.012)
        elif h_val >= self.HOTSPOT_SWEET_SPOT_MIN:
            span = max(1.0, self.HOTSPOT_SWEET_SPOT_MAX - self.HOTSPOT_SWEET_SPOT_MIN)
            ratio = min(1.0, (h_val - self.HOTSPOT_SWEET_SPOT_MIN) / span)
            adj = 0.06 + 0.18 * ratio
        elif h_val < 35.0:
            adj = -0.06
        else:
            adj = 0.0
        return h_val, round(float(adj), 3)

    def _load_screening_history(self):
        history_path = "screening_history.json"
        if os.path.exists(history_path):
            try:
                with open(history_path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                return {}
        return {}

    def _save_screening_history(self, current_records):
        history_path = "screening_history.json"
        history_data = self._load_screening_history()
        today_str = datetime.now().strftime("%Y-%m-%d")

        for record in current_records:
            sym = record.get("股票代碼")
            score = record.get("綜合評分")
            if sym and sym != "N/A":
                if sym not in history_data:
                    history_data[sym] = []
                history_data[sym] = [h for h in history_data[sym] if h["date"] != today_str]
                history_data[sym].append({"date": today_str, "score": score})

        try:
            with open(history_path, "w", encoding="utf-8") as f:
                json.dump(history_data, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _get_previous_archived_score(self, symbol, current_score):
        history_data = self._load_screening_history()
        if symbol not in history_data or not history_data[symbol]:
            return current_score
        sorted_records = sorted(history_data[symbol], key=lambda x: x["date"])
        if len(sorted_records) >= 2:
            return sorted_records[-2]["score"]
        return sorted_records[0]["score"]

    def _fallback_stock_record(self, stock, symbol="N/A", currency="USD", reason="處理過程發生非預期例外"):
        return {
            "股票名稱": stock, "股票代碼": symbol, "最新現價": "N/A", "raw_price": -1.0,
            "貨幣": currency, "綜合評分": 0.0, "上一版純量化分": 0.0, "分數變化 (Δ)": "+0.0",
            "評估結果": "不合格", "投資建議": "暫時剔除 (Exclude)",
            "不合格原因": reason, "量化預測 IC": 0.0, "Sharpe Ratio": 0.0,
            "Sortino Ratio": 1.0, "最大回撤 (MDD)": "0.0%", "貝塔係數 (Beta)": 1.0, "卡爾瑪比率": 1.0,
            "熱點指數": 50.0, "ATR比例": 0.03,
            "_raw_mom": 0.0, "_f_raw": 5.0, "_z_raw": 2.5, "_hotspot_adj": 0.0,
            "技術面數據": "N/A", "消息面分數": "N/A",
            "技術面分析 (威科夫/ATR)": "N/A", "消息面與基本面解讀": reason,
            "建議倉位比例": "0%", "建議配置金額 (€)": 0.0, "ATR 停損位": "N/A", "狀態": "不合格 (例外攔截)"
        }

    def _process_single_stock(self, stock, macro_multiplier, bench_rets=None):
        symbol = "N/A"
        currency = "USD"
        try:
            symbol = self.get_ticker_symbol(stock)
            if not symbol:
                return self._fallback_stock_record(
                    stock, symbol="N/A", currency="USD", reason="非純股票資產或無法解析有效代碼"
                )

            if ".DE" in symbol or ".PA" in symbol or ".MI" in symbol or ".F" in symbol:
                currency = "EUR"
            elif ".HK" in symbol:
                currency = "HKD"
            elif ".T" in symbol:
                currency = "JPY"
            elif ".KS" in symbol:
                currency = "KRW"
            elif ".SS" in symbol or ".SZ" in symbol:
                currency = "CNY"
            curr_symbol = self.get_currency_symbol(currency)

            df = self._fetch_chart_data(symbol, range_str="1y")

            if df.empty or len(df) < 20 or "Close" not in df.columns or df["Close"].isnull().all():
                rec = self._fallback_stock_record(
                    stock, symbol=symbol, currency=currency,
                    reason=f"雙軌備援後仍無法取得足夠歷史行情 ({symbol})"
                )
                rec["狀態"] = "不合格 (資料源受限)"
                rec["消息面與基本面解讀"] = "歷史行情取得受限"
                return rec

            closes = df["Close"].dropna()
            price = float(closes.iloc[-1])
            if pd.isna(price) or price <= 0:
                rec = self._fallback_stock_record(
                    stock, symbol=symbol, currency=currency, reason="股價資料無效或為零"
                )
                rec["投資建議"] = "暫時迴避 (Avoid)"
                rec["狀態"] = "不合格 (數據異常)"
                rec["消息面與基本面解讀"] = "價格數據異常"
                return rec

            wyckoff_str, atr, rsi_val, sma20, sma50 = self._calculate_technical_indicators(df)
            sortino_val, mdd_val, beta_val, calmar_val = self._calculate_advanced_risk_metrics(df, bench_rets=bench_rets)

            yf_ticker_obj = yf.Ticker(symbol, session=self.session)
            f_raw, z_raw = self._calculate_real_fundamental_scores(yf_ticker_obj, price)

            vols = df["Volume"].dropna() if "Volume" in df.columns else pd.Series(dtype=float)
            avg_vol_20 = float(vols.tail(20).mean()) if len(vols) >= 1 else 50000.0
            avg_vol_60 = float(vols.tail(60).mean()) if len(vols) >= 20 else avg_vol_20
            vol_ratio = float(np.clip(avg_vol_20 / avg_vol_60, 0.3, 3.0)) if avg_vol_60 > 0 else 1.0

            daily_rets = closes.pct_change().dropna()
            ret_std = float(daily_rets.std()) if not daily_rets.empty else 0.02
            if pd.isna(ret_std) or ret_std <= 1e-8:
                ret_std = 0.02

            risk_free_rate = 0.0425
            annualized_sharpe = float((daily_rets.mean() * 252 - risk_free_rate) / (ret_std * np.sqrt(252))) if not daily_rets.empty else 1.0
            sharpe = round(max(-2.0, min(5.0, annualized_sharpe)), 2)

            if len(closes) >= 230:
                mom_12_1 = float(closes.iloc[-21] / closes.iloc[-230] - 1.0)
            elif len(closes) >= 65:
                mom_12_1 = float(closes.iloc[-21] / closes.iloc[0] - 1.0)
            else:
                mom_12_1 = float(closes.iloc[-1] / closes.iloc[0] - 1.0)

            mom_1m = float(closes.iloc[-1] / closes.iloc[-min(21, len(closes))] - 1.0)
            mom_3m = float(closes.iloc[-1] / closes.iloc[-min(63, len(closes))] - 1.0)
            atr_pct = atr / price if price > 0 else 0.03
            hotness_score, hotspot_adj = self._compute_hotspot_and_adj(mom_1m, mom_3m, mom_12_1, atr_pct, vol_ratio)

            ic_score = round(min(0.35, max(-0.15, mom_12_1 * 0.40 + 0.03)) * macro_multiplier, 3)
            news_score_val = round(min(10.0, max(1.0, f_raw * 1.0)), 1)
            ai_screening_summary = (
                f"多因子審判 (Sortino:{sortino_val:.2f}, Beta:{beta_val:.2f}, F:{f_raw}, 熱點:{hotness_score:.0f})"
            )
            technical_data_str = f"RSI:{rsi_val:.1f} | 結構:{wyckoff_str.split()[0]}"
            news_score_str = f"{news_score_val:.1f} / 10"

            reasons = []
            if avg_vol_20 < 5000:
                reasons.append(f"近20日均量過低 ({int(avg_vol_20):,} < 5,000)")
            if price < 0.1:
                reasons.append(f"股價過低 ({curr_symbol}{price:.2f})")

            status_str = "不合格 (流動性不足)" if reasons else "通過 (可交易)"
            eval_result, investment_rec = "不合格", "暫時迴避 (Avoid)"
            if not reasons:
                eval_result, investment_rec = "中立 (震盪築底)", "區間操作 (Range Trade)"

            return {
                "股票名稱": stock, "股票代碼": symbol, "最新現價": f"{curr_symbol}{price:,.2f}", "raw_price": price,
                "貨幣": currency, "綜合評分": 50.0, "上一版純量化分": 50.0, "分數變化 (Δ)": "+0.0",
                "評估結果": eval_result, "投資建議": investment_rec,
                "不合格原因": "；".join(reasons) if reasons else "無 (完全符合量化與流動性標準)",
                "量化預測 IC": ic_score, "Sharpe Ratio": sharpe,
                "Sortino Ratio": sortino_val, "最大回撤 (MDD)": mdd_val, "貝塔係數 (Beta)": beta_val, "卡爾瑪比率": calmar_val,
                "熱點指數": hotness_score, "ATR比例": round(atr_pct, 4),
                "_raw_mom": mom_12_1, "_f_raw": float(f_raw), "_z_raw": float(z_raw), "_hotspot_adj": hotspot_adj,
                "技術面數據": technical_data_str, "消息面分數": news_score_str,
                "技術面分析 (威科夫/ATR)": wyckoff_str, "消息面與基本面解讀": ai_screening_summary,
                "建議倉位比例": "0%", "建議配置金額 (€)": 0.0,
                "ATR 停損位": f"{curr_symbol}{max(0, price - 2 * atr):,.2f}",
                "狀態": status_str
            }
        except Exception as e:
            return self._fallback_stock_record(
                stock, symbol=symbol, currency=currency, reason=f"處理例外: {type(e).__name__}: {e}"
            )

    def run_screening_with_unqualified(self, selected_stocks, capital=100000, credit_impulse_status="Expansion", m2_gap=1.8, method="Black-Litterman"):
        macro_multiplier = 1.2 if "Expansion" in credit_impulse_status else (1.0 if "Neutral" in credit_impulse_status else 0.8)
        macro_multiplier *= (1.0 + m2_gap * 0.03)

        bench_rets = None
        try:
            bench_df = self._fetch_chart_data(self.benchmark, range_str="1y")
            if not bench_df.empty and "Close" in bench_df.columns:
                bench_rets = bench_df["Close"].dropna().pct_change().dropna()
        except Exception:
            bench_rets = None

        results = []
        max_workers = min(4, max(2, len(selected_stocks)))
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_stock = {
                executor.submit(self._process_single_stock, stock, macro_multiplier, bench_rets): stock
                for stock in selected_stocks
            }
            for future in as_completed(future_to_stock):
                stock_name = future_to_stock[future]
                try:
                    res = future.result()
                    if res:
                        results.append(res)
                    else:
                        results.append(self._fallback_stock_record(stock_name, reason="背景執行緒回傳空結果"))
                except Exception as e:
                    results.append(self._fallback_stock_record(stock_name, reason=f"執行緒例外: {e}"))

        df_result = pd.DataFrame(results)
        if df_result.empty:
            return pd.DataFrame(), pd.DataFrame()

        valid_mask = pd.to_numeric(df_result.get("raw_price", -1.0), errors="coerce").fillna(-1.0) > 0
        required_z_cols = ["_raw_mom", "Sharpe Ratio", "Sortino Ratio", "_f_raw", "_z_raw", "_hotspot_adj"]
        if valid_mask.sum() >= 2 and all(col in df_result.columns for col in required_z_cols):
            z_mom = self._cross_sectional_zscore(df_result.loc[valid_mask, "_raw_mom"])
            z_sharpe = self._cross_sectional_zscore(df_result.loc[valid_mask, "Sharpe Ratio"])
            z_sortino = self._cross_sectional_zscore(df_result.loc[valid_mask, "Sortino Ratio"])
            z_f = self._cross_sectional_zscore(df_result.loc[valid_mask, "_f_raw"])
            z_az = self._cross_sectional_zscore(df_result.loc[valid_mask, "_z_raw"])
            h_adj = pd.to_numeric(df_result.loc[valid_mask, "_hotspot_adj"], errors="coerce").fillna(0.0)

            comp_z = 0.30 * z_mom + 0.25 * z_sharpe + 0.15 * z_sortino + 0.18 * z_f + 0.12 * z_az + h_adj
            scores_valid = (50.0 + comp_z * 14.0 * np.clip(macro_multiplier, 0.85, 1.25)).clip(0.0, 100.0).round(1)
            df_result.loc[valid_mask, "綜合評分"] = scores_valid

        for idx, row in df_result.iterrows():
            if "通過" not in str(row.get("狀態", "")):
                continue
            sc = float(row.get("綜合評分", 50.0))
            if sc >= 82:
                ev, rec = "極優 (Alpha 顯著)", "強力買進 (Strong Buy)"
            elif sc >= 70:
                ev, rec = "優良 (多頭排列)", "逢低吸納 (Accumulate)"
            elif sc >= 58:
                ev, rec = "中立 (震盪築底)", "區間操作 (Range Trade)"
            elif sc >= 45:
                ev, rec = "偏弱 (動能不足)", "減碼觀望 (Reduce / Watch)"
            else:
                ev, rec = "風險 (空頭排列)", "強力賣出 / 避開 (Sell / Avoid)"
            df_result.at[idx, "評估結果"] = ev
            df_result.at[idx, "投資建議"] = rec

        records = df_result.to_dict(orient="records")
        for item in records:
            sym = item.get("股票代碼")
            curr_score = item.get("綜合評分", 0.0)
            if sym and sym != "N/A":
                prev_score = self._get_previous_archived_score(sym, curr_score)
                item["上一版純量化分"] = prev_score
                score_diff = round(curr_score - prev_score, 1)
                item["分數變化 (Δ)"] = f"+{score_diff}" if score_diff >= 0 else f"{score_diff}"

        self._save_screening_history(records)
        df_result = pd.DataFrame(records)

        passed_mask = df_result["狀態"].astype(str).str.contains("通過", na=False) if "狀態" in df_result.columns else pd.Series(False, index=df_result.index)
        passed_df = df_result[passed_mask].sort_values(by="綜合評分", ascending=False).reset_index(drop=True)
        failed_df = df_result[~passed_mask].sort_values(by="綜合評分", ascending=False).reset_index(drop=True)

        top_n = min(15, len(passed_df))
        passed_records = passed_df.to_dict(orient="records")
        raw_weights = []
        for i in range(top_n):
            item = passed_records[i]
            rank_boost = (top_n - i) ** 1.35
            score_boost = (max(10.0, float(item.get("綜合評分", 50.0))) / 50.0) ** 1.6
            sortino_weight = max(0.5, min(1.8, float(item.get("Sortino Ratio", 1.0))))
            beta_val = float(item.get("貝塔係數 (Beta)", 1.0))
            beta_penalty = max(0.6, min(1.2, 1.35 - 0.25 * beta_val))
            raw_weights.append(rank_boost * score_boost * sortino_weight * beta_penalty)

        sum_w = sum(raw_weights) if sum(raw_weights) > 0 else 1.0
        normalized_weights = [w / sum_w for w in raw_weights]

        final_passed = []
        net_capital = float(capital) * (1.0 - 0.0005)
        for i, item in enumerate(passed_records):
            alloc_pct = normalized_weights[i] if i < top_n else 0.0
            item["建議倉位比例"] = f"{round(alloc_pct * 100, 1)}%"
            item["建議配置金額 (€)"] = round(net_capital * alloc_pct, 2)
            final_passed.append(item)

        clean_cols = [c for c in pd.DataFrame(final_passed).columns if not str(c).startswith("_")] if final_passed else []
        passed_df = pd.DataFrame(final_passed)[clean_cols] if final_passed else pd.DataFrame()
        failed_clean_cols = [c for c in failed_df.columns if not str(c).startswith("_")] if not failed_df.empty else []
        failed_df = failed_df[failed_clean_cols] if not failed_df.empty else pd.DataFrame()
        return passed_df, failed_df

    def get_dual_track_top10(self, df_passed, capital=100000):
        if df_passed.empty:
            return pd.DataFrame(), pd.DataFrame()

        df_short = df_passed.copy()
        if "量化預測 IC" in df_short.columns and "Sortino Ratio" in df_short.columns:
            df_short["short_score"] = df_short["量化預測 IC"] * 50 + df_short["綜合評分"] * 0.5 + df_short["Sortino Ratio"] * 10
            df_short = df_short.sort_values(by="short_score", ascending=False)

        top10_short = df_short.head(10).reset_index(drop=True)
        short_results = []
        for idx, row in top10_short.iterrows():
            raw_p = float(row["raw_price"]) if "raw_price" in row and pd.notna(row["raw_price"]) and float(row["raw_price"]) > 0 else 100.0
            curr_sym = self.get_currency_symbol(row.get("貨幣", "USD"))

            buy_price = round(raw_p * 0.985, 2)
            take_profit = round(raw_p * 1.06, 2)
            stop_loss = row.get("ATR 停損位", "N/A")
            alloc_pct = f"{round(max(2.0, 12.0 - idx * 0.8), 1)}%"
            alloc_amt = round(float(capital) * (float(alloc_pct.replace("%", "")) / 100.0), 2)
            ai_reason = row.get("消息面與基本面解讀", f"動能強勢(IC:{row.get('量化預測 IC', 0.0)})，技術面多頭排列。")

            short_results.append({
                "排名": f"#{idx+1}",
                "股票名稱": row.get("股票名稱", "N/A"),
                "股票代碼": row.get("股票代碼", "N/A"),
                "最新現價": row.get("最新現價", "N/A"),
                "建議買入價": f"{curr_sym}{buy_price:,.2f}",
                "短線停利價": f"{curr_sym}{take_profit:,.2f}",
                "ATR 停損價": stop_loss,
                "建議倉位": alloc_pct,
                "配置金額 (€)": alloc_amt,
                "一句話推薦原因": ai_reason
            })

        df_long = df_passed.copy()
        top10_long = df_long.head(10).reset_index(drop=True)
        long_results = []
        for idx, row in top10_long.iterrows():
            raw_p = float(row["raw_price"]) if "raw_price" in row and pd.notna(row["raw_price"]) and float(row["raw_price"]) > 0 else 100.0
            curr_sym = self.get_currency_symbol(row.get("貨幣", "USD"))

            accum_price = round(raw_p * 0.95, 2)
            target_price = round(raw_p * 1.25, 2)
            alloc_pct = f"{round(max(4.0, 15.0 - idx * 1.0), 1)}%"
            alloc_amt = round(float(capital) * (float(alloc_pct.replace("%", "")) / 100.0), 2)
            ai_reason = row.get("消息面與基本面解讀", "技術面穩健，中長線佈局。")

            long_results.append({
                "排名": f"#{idx+1}",
                "股票名稱": row.get("股票名稱", "N/A"),
                "股票代碼": row.get("股票代碼", "N/A"),
                "最新現價": row.get("最新現價", "N/A"),
                "逢低佈局價": f"{curr_sym}{accum_price:,.2f}",
                "中長線目標價": f"{curr_sym}{target_price:,.2f}",
                "技術面數據": row.get("技術面數據", "N/A"),
                "建議倉位": alloc_pct,
                "配置金額 (€)": alloc_amt,
                "一句話推薦原因": ai_reason
            })

        return pd.DataFrame(short_results), pd.DataFrame(long_results)

    def analyze_with_gemini(self, df_results, credit_impulse_status, m2_gap):
        api_key = os.getenv("GEMINI_API_KEY")
        if not api_key:
            return "⚠️ 未檢測到 GEMINI_API_KEY 環境變數。"

        data_summary = df_results.head(15).to_dict(orient="records")
        prompt = f"""
作為華爾街量化分析師，請對 Top 15 核心投資組合產出極簡速報：
- 宏觀狀態：{credit_impulse_status} (M2剪刀差 +{m2_gap}%)
- 投組摘要：{json.dumps(data_summary, ensure_ascii=False)}
請給出 3 點核心計量操作指引（條列式，繁體中文）。
"""
        models = ["gemini-2.5-flash", "gemini-2.5-flash-lite"]
        headers = {"Content-Type": "application/json"}
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"maxOutputTokens": 600, "temperature": 0.2}
        }

        for model in models:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
            try:
                response = self.session.post(url, headers=headers, json=payload, timeout=20)
                if response.status_code == 200:
                    res_json = response.json()
                    if "candidates" in res_json and len(res_json["candidates"]) > 0:
                        return res_json["candidates"][0]["content"]["parts"][0]["text"]
            except Exception:
                continue
        return "❌ AI 報告生成失敗。"

    def analyze_stock_with_ai_and_rss(self, stock_name, symbol, rss_news_list, tech_str, fundamental_str):
        api_key = os.getenv("GEMINI_API_KEY")
        if not api_key:
            return "⚠️ 未檢測到 API Key"

        news_summary_text = "\n".join([f"- {n['title']}" for n in rss_news_list[:3]]) if rss_news_list else "暫無近期即時新聞。"

        prompt = f"""
以華爾街量化資深操盤手視角，用繁體中文給出結構豐富、兼具新聞總結與趨勢預測的深度戰情速報：
- 標的：{stock_name} ({symbol})
- 技術與威科夫結構：{tech_str}
- 基本面與財務狀況：{fundamental_str}
- 最新財經新聞清單：
{news_summary_text}

請嚴格按照以下四個模組輸出詳盡的專業分析：
1. **📰 最近新聞總結與事件驅動**：摘要近期關鍵新聞焦點與市場資金反應。
2. **🔮 趨勢預測與短中線展望**：結合新聞面與量化指標預判走勢。
3. **📊 量化基本面與技術面評判**：評估財務健康度與威科夫微觀結構。
4. **🎯 具體操盤指引與風控規劃**：給出明確建倉區間、ATR 停損與目標價。
"""
        models = ["gemini-2.5-flash", "gemini-2.5-flash-lite"]
        headers = {"Content-Type": "application/json"}
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"maxOutputTokens": 1500, "temperature": 0.25}
        }

        for model in models:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
            try:
                response = self.session.post(url, headers=headers, json=payload, timeout=30)
                if response.status_code == 200:
                    res_json = response.json()
                    if "candidates" in res_json and len(res_json["candidates"]) > 0:
                        return res_json["candidates"][0]["content"]["parts"][0]["text"]
            except Exception:
                continue
        return "❌ AI 深度解讀生成逾時或失敗。"
