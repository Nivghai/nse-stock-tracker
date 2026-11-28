#!/usr/bin/env python3
"""
India Macro + Valuation + Scanner dashboard (Streamlit).
Tabs: Macro relationships | Macro charts | Valuation screener | Chartink-style scanner
Data: FRED (macro, no key needed) and Yahoo Finance via yfinance (prices, fundamentals).
"""
import datetime as dt
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st
import yfinance as yf

st.set_page_config(page_title="India Macro & Stock Dashboard", layout="wide", page_icon="📈")

# ------------------------------------------------------------------ config
FRED = {  # series ids; some India series on FRED lag by months - see the data-freshness table
    "repo": "INTDSRINM193N",       # India discount/policy rate (monthly)
    "cpi_idx": "INDCPIALLMINMEI",  # India CPI index (monthly)
    "usdinr": "DEXINUS",           # INR per USD (daily)
    "crude": "DCOILWTICO",         # WTI crude (daily)
    "yield10": "INDIRLTLT01STM",   # India 10Y govt yield (monthly)
    "gdp_usd": "MKTGDPINA646NWDB", # India GDP, current USD (annual)
}
YF_MACRO = {"nifty": "^NSEI", "nifty500": "^CRSLDX", "gold": "GC=F", "silver": "SI=F", "copper": "HG=F"}
DEFAULT_UNIVERSE = (
    "RELIANCE TCS HDFCBANK INFY ICICIBANK ITC SBIN LT HINDUNILVR BHARTIARTL AXISBANK KOTAKBANK "
    "MARUTI SUNPHARMA TITAN ASIANPAINT NESTLEIND ULTRACEMCO WIPRO HCLTECH EICHERMOT TATASTEEL "
    "ONGC NTPC POWERGRID COALINDA BAJFINANCE DRREDDY CIPLA HINDALCO"
)

# ------------------------------------------------------------------ data loaders
@st.cache_data(ttl=6 * 3600, show_spinner=False)
def fred(series_id: str) -> pd.Series:
    try:
        df = pd.read_csv(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}")
        df.columns = ["date", "v"]
        df["date"] = pd.to_datetime(df["date"])
        df["v"] = pd.to_numeric(df["v"], errors="coerce")
        return df.dropna().set_index("date")["v"]
    except Exception:
        return pd.Series(dtype=float)

@st.cache_data(ttl=3600, show_spinner=False)
def yf_close(ticker: str, period="max") -> pd.Series:
    try:
        h = yf.Ticker(ticker).history(period=period, auto_adjust=True)["Close"].dropna()
        h.index = h.index.tz_localize(None)
        return h
    except Exception:
        return pd.Series(dtype=float)

@st.cache_data(ttl=3600, show_spinner=False)
def stock_history(sym: str, period="3y") -> pd.DataFrame:
    try:
        h = yf.Ticker(sym + ".NS").history(period=period, auto_adjust=True)[["Close", "Volume"]].dropna()
        h.index = h.index.tz_localize(None)
        return h
    except Exception:
        return pd.DataFrame()

@st.cache_data(ttl=3600, show_spinner=False)
def macro_monthly() -> pd.DataFrame:
    s = {k: fred(v) for k, v in FRED.items() if k != "gdp_usd"}
    s["nifty"] = yf_close(YF_MACRO["nifty"])
    m = pd.DataFrame({k: v.resample("ME").last() for k, v in s.items() if len(v)})
    if "cpi_idx" in m:
        m["cpi_yoy"] = m["cpi_idx"].pct_change(12, fill_method=None) * 100
    if "yield10" in m:  # bond price proxy: 7-year modified duration vs. first observation
        y = m["yield10"]
        base = y.dropna().iloc[0] if y.notna().any() else 0
        m["bond_price"] = 100 * (1 - 7 * (y - base) / 100)
    return m.dropna(how="all")

# ------------------------------------------------------------------ stock metrics
def price_metrics(sym: str) -> dict | None:
    h = yf_close(sym + ".NS")
    if len(h) < 30:
        return None
    last_d, last = h.index[-1], h.iloc[-1]
    ath = h.max()
    year_ago = h[h.index <= last_d - pd.DateOffset(years=1)]
    ly_month = h[(h.index.year == last_d.year - 1) & (h.index.month == last_d.month)]
    return {
        "Symbol": sym, "Close": round(last, 2),
        "ATH": round(ath, 2), "ATH date": h.idxmax().strftime("%Y-%m-%d"),
        "% below ATH": round((last / ath - 1) * 100, 1),
        "vs same day last yr %": round((last / year_ago.iloc[-1] - 1) * 100, 1) if len(year_ago) else np.nan,
        "vs last-yr same-month high %": round((last / ly_month.max() - 1) * 100, 1) if len(ly_month) else np.nan,
    }

def fundamentals(sym: str) -> dict:
    out = {"Symbol": sym, "Name": sym, "P/E": np.nan, "ROE %": np.nan, "ROCE %": np.nan, "EPS": np.nan}
    try:
        t = yf.Ticker(sym + ".NS")
        info = t.info
        out["Name"] = info.get("shortName", sym)
        out["P/E"] = info.get("trailingPE", np.nan)
        out["EPS"] = info.get("trailingEps", np.nan)
        roe = info.get("returnOnEquity")
        out["ROE %"] = roe * 100 if roe is not None else np.nan
        fin, bs = t.financials, t.balance_sheet
        ebit = fin.loc["EBIT"].dropna().iloc[0]
        cap_emp = bs.loc["Total Assets"].dropna().iloc[0] - bs.loc["Current Liabilities"].dropna().iloc[0]
        out["ROCE %"] = ebit / cap_emp * 100
    except Exception:
        pass
    return out

@st.cache_data(ttl=6 * 3600, show_spinner="Fetching fundamentals and price history...")
def build_universe(symbols: tuple) -> pd.DataFrame:
    with ThreadPoolExecutor(8) as ex:
        f = list(ex.map(fundamentals, symbols))
        p = list(ex.map(price_metrics, symbols))
    df = pd.DataFrame(f).merge(pd.DataFrame([x for x in p if x]), on="Symbol", how="inner")
    return df.round(2)

# ------------------------------------------------------------------ scanner (chartink style)
def ema(s, n): return s.ewm(span=n, adjust=False).mean()

def crossed_above(fast, slow, lookback):
    x = (fast.shift(1) <= slow.shift(1)) & (fast > slow)
    return bool(x.iloc[-lookback:].any())

def run_scan(symbols, vol_on, vol_n, vol_mult, cross_rules, mode, lookback, min_gain):
    hits = []
    for sym in symbols:
        h = stock_history(sym)
        if len(h) < 60:
            continue
        c, v = h["Close"], h["Volume"]
        checks = []
        if vol_on:
            checks.append(v.iloc[-1] > v.rolling(vol_n).mean().iloc[-1] * vol_mult)
        if min_gain is not None:
            checks.append((c.iloc[-1] / c.iloc[-2] - 1) * 100 >= min_gain)
        cr = [crossed_above(ema(c, f), ema(c, s), lookback) for f, s, on in cross_rules if on]
        if cr:
            checks.append(all(cr) if mode == "ALL" else any(cr))
        if checks and all(checks):
            hits.append({"Symbol": sym, "Close": round(c.iloc[-1], 2),
                         "Day %": round((c.iloc[-1] / c.iloc[-2] - 1) * 100, 2),
                         "Volume": int(v.iloc[-1]),
                         f"Vol / SMA{vol_n}": round(v.iloc[-1] / v.rolling(vol_n).mean().iloc[-1], 2)})
    return pd.DataFrame(hits)

# ------------------------------------------------------------------ UI
def line(df, cols, title, ytitle=""):
    fig = go.Figure()
    for c in cols:
        if c in df and df[c].notna().any():
            fig.add_scatter(x=df.index, y=df[c], name=c, mode="lines")
    fig.update_layout(title=title, yaxis_title=ytitle, height=340, margin=dict(l=10, r=10, t=40, b=10))
    return fig

def run_app():
    st.title("📈 India Macro, Valuation & Scanner Dashboard")
    if st.button("⚡ Refresh all data", type="primary"):
        st.cache_data.clear(); st.rerun()

    t1, t2, t3, t4 = st.tabs(["1. Macro relationships", "2. Macro charts", "3. Valuation screener", "4. Custom scanner"])
    m = macro_monthly()

    # ---------------- TAB 1
    with t1:
        st.subheader("Macro comparison table")
        if m.empty:
            st.error("Could not load macro data (FRED/Yahoo unreachable). Check internet access.")
        else:
            cols = {"repo": "Policy rate %", "cpi_yoy": "CPI inflation % YoY", "usdinr": "USD/INR",
                    "crude": "Crude (WTI $)", "nifty": "Nifty 50", "yield10": "10Y yield %", "bond_price": "Bond price (proxy)"}
            rows = []
            for k, name in cols.items():
                if k not in m: continue
                s = m[k].dropna()
                if s.empty: continue
                rows.append({"Indicator": name, "Latest": round(s.iloc[-1], 2), "As of": s.index[-1].strftime("%b %Y"),
                             "3M change": round(s.iloc[-1] - s.iloc[-4], 2) if len(s) > 3 else np.nan,
                             "12M change": round(s.iloc[-1] - s.iloc[-13], 2) if len(s) > 12 else np.nan,
                             "Trend": "▲" if len(s) > 3 and s.iloc[-1] > s.iloc[-4] else "▼"})
            st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)

            st.subheader("Does your chain of cause and effect hold in the data?")
            lag = st.slider("Lag (months) applied to the 'cause' series", 0, 12, 0)
            d = pd.DataFrame({
                "bond_price": m.get("bond_price"), "yield": m.get("yield10"), "rate": m.get("repo"),
                "inflation": m.get("cpi_yoy"),
                "inr_strength": -m["usdinr"].pct_change(fill_method=None) * 100 if "usdinr" in m else None,
                "crude": m["crude"].pct_change(fill_method=None) * 100 if "crude" in m else None,
                "nifty": m["nifty"].pct_change(fill_method=None) * 100 if "nifty" in m else None,
            })
            d[["bond_price", "yield", "rate", "inflation"]] = d[["bond_price", "yield", "rate", "inflation"]].diff()
            chain = [("bond_price", "rate", -1, "Bond price falls, policy rate rises"),
                     ("rate", "inflation", +1, "Rate rises, inflation rises (your claim)"),
                     ("inflation", "inr_strength", +1, "Inflation rises, currency strengthens (your claim)"),
                     ("inr_strength", "crude", -1, "Stronger INR, lower commodity prices"),
                     ("inr_strength", "nifty", -1, "Stronger INR, lower stock market"),
                     ("nifty", "yield", -1, "Lower stock market, higher yield"),
                     ("bond_price", "yield", -1, "Bond price down, yield up (mathematical identity)")]
            res = []
            for a, b, sign, text in chain:
                if d[a].isna().all() or d[b].isna().all(): continue
                r = d[a].shift(lag).corr(d[b])
                res.append({"Link": text, "Your expected sign": "+" if sign > 0 else "-",
                            "Observed correlation": round(r, 2),
                            "Verdict": "✅ supported" if r * sign > 0.15 else ("❌ contradicted" if r * sign < -0.15 else "➖ weak / none")})
            st.dataframe(pd.DataFrame(res), use_container_width=True, hide_index=True)
            st.caption("Correlations use monthly changes. Correlation is not causation, and the sign depends on the period and the lag.")
            corr = d.dropna(how="all").corr().round(2)
            st.plotly_chart(px.imshow(corr, text_auto=True, color_continuous_scale="RdYlGn", zmin=-1, zmax=1,
                                      title="Correlation matrix (monthly changes)"), use_container_width=True)

    # ---------------- TAB 2
    with t2:
        yrs = st.slider("History (years)", 2, 30, 10)
        cut = m.index.max() - pd.DateOffset(years=yrs) if not m.empty else None
        mm = m[m.index >= cut] if cut is not None else m
        c1, c2 = st.columns(2)
        c1.plotly_chart(line(mm, ["cpi_yoy"], "1. Inflation (CPI, % YoY)", "%"), use_container_width=True)
        c2.plotly_chart(line(mm, ["repo"], "2. Interest rate (policy)", "%"), use_container_width=True)
        c3, c4 = st.columns(2)
        c3.plotly_chart(line(mm, ["yield10"], "3. India 10Y bond yield", "%"), use_container_width=True)
        gdp = fred(FRED["gdp_usd"]); usd = fred(FRED["usdinr"])
        if len(gdp):
            g = (gdp / 1e12).to_frame("GDP (USD trillion)")
            c4.plotly_chart(px.bar(g[g.index.year >= dt.date.today().year - yrs], y="GDP (USD trillion)",
                                   title="4. GDP (current USD, annual)").update_layout(height=340), use_container_width=True)

        st.subheader("5. Warren Buffett indicator (market cap / GDP)")
        mcap_now = st.number_input("Current total Indian market cap (₹ trillion), edit to the latest figure", value=450.0, step=5.0)
        n5 = yf_close(YF_MACRO["nifty500"])
        if len(gdp) and len(usd) and len(n5):
            g_inr = (gdp.resample("D").ffill().reindex(n5.index, method="ffill") *
                     usd.resample("D").ffill().reindex(n5.index, method="ffill")) / 1e12
            mcap = n5 / n5.iloc[-1] * mcap_now        # history scaled from today's anchor via Nifty 500
            bi = (mcap / g_inr * 100).dropna()
            bi = bi[bi.index >= bi.index.max() - pd.DateOffset(years=yrs)]
            fig = line(bi.to_frame("Buffett ratio %"), ["Buffett ratio %"], "Market cap / GDP (%)", "%")
            for lvl, txt in [(75, "fair ~75%"), (100, "overvalued ~100%")]:
                fig.add_hline(y=lvl, line_dash="dot", annotation_text=txt)
            st.plotly_chart(fig, use_container_width=True)
            st.caption("Estimate: history is today's market cap scaled by Nifty 500, and GDP lags a year. Treat as indicative.")

        st.subheader("6. Commodities (rebased to 100)")
        com = pd.DataFrame({n: yf_close(YF_MACRO[k]) for k, n in [("gold", "Gold"), ("silver", "Silver"), ("copper", "Copper")]})
        com["Crude (WTI)"] = fred(FRED["crude"])
        com = com[com.index >= com.index.max() - pd.DateOffset(years=min(yrs, 10))].resample("W").last().ffill()
        st.plotly_chart(line(com / com.bfill().iloc[0] * 100, list(com.columns), "Commodities, rebased"), use_container_width=True)

        fresh = [{"Series": k, "Last observation": (fred(v).index.max().strftime("%Y-%m-%d") if len(fred(v)) else "no data")}
                 for k, v in FRED.items()]
        with st.expander("Data freshness (FRED India series can lag by months)"):
            st.dataframe(pd.DataFrame(fresh), hide_index=True)

    # ---------------- TAB 3
    with t3:
        st.subheader("Valuation screener")
        syms = tuple(st.text_area("NSE symbols (space/comma separated, no .NS)", DEFAULT_UNIVERSE).replace(",", " ").upper().split())
        c1, c2, c3 = st.columns(3)
        pe_lo = c1.number_input("P/E min", value=10.0); pe_hi = c2.number_input("P/E max", value=25.0)
        only = c3.checkbox("Show only highlighted stocks")
        df = build_universe(syms)
        if df.empty:
            st.warning("No data returned.")
        else:
            df["P/E 10-25"] = df["P/E"].between(pe_lo, pe_hi)
            df["ROCE > ROE"] = df["ROCE %"] > df["ROE %"]
            view = df[df["P/E 10-25"] | df["ROCE > ROE"]] if only else df
            def hl(r):
                if r["P/E 10-25"] and r["ROCE > ROE"]: bg = "background-color:#14532d;color:white"
                elif r["P/E 10-25"]: bg = "background-color:#1e3a8a;color:white"
                elif r["ROCE > ROE"]: bg = "background-color:#78350f;color:white"
                else: bg = ""
                return [bg] * len(r)
            st.dataframe(view.sort_values("P/E").style.apply(hl, axis=1), use_container_width=True, hide_index=True)
            st.caption("🟩 both  |  🟦 P/E in range  |  🟧 ROCE > ROE.  Price columns compare with the all-time high, "
                       "the same day last year and the same month's high last year.")
            ok = df.dropna(subset=["P/E", "EPS"])
            if len(ok) > 3:
                st.plotly_chart(px.scatter(ok, x="P/E", y="EPS", hover_name="Name", color="ROCE > ROE",
                                           title="Does a lower P/E come with higher earnings (EPS)? "
                                                 f"corr = {ok['P/E'].corr(ok['EPS']):.2f}"), use_container_width=True)

    # ---------------- TAB 4
    with t4:
        st.subheader("Custom scanner (Chartink-style)")
        st.caption("Default setup mirrors your screenshot: Volume > SMA(Volume,5) × 1.05, plus EMA crossovers.")
        s_syms = tuple(st.text_area("Scan universe", DEFAULT_UNIVERSE, key="scanuni").replace(",", " ").upper().split())
        a, b, c = st.columns(3)
        vol_on = a.checkbox("Volume filter", True)
        vol_n = a.number_input("SMA period (volume)", 1, 200, 5)
        vol_mult = a.number_input("× multiplier", value=1.05, step=0.01)
        use_gain = b.checkbox("Min day gain filter", False)
        min_gain = b.number_input("Min day gain %", value=3.0, step=0.5)
        mode = b.radio("Combine crossovers", ["ALL", "ANY"], horizontal=True)
        lookback = c.number_input("Crossover within last N days", 1, 30, 1)
        st.write("EMA crossover rules (fast crosses above slow)")
        rules = st.data_editor(pd.DataFrame({"fast": [1, 1, 3], "slow": [3, 5, 5], "on": [True, True, True]}),
                               num_rows="dynamic", use_container_width=True, hide_index=True)
        if st.button("▶ Run scan", type="primary"):
            with st.spinner("Scanning..."):
                r = run_scan(s_syms, vol_on, int(vol_n), vol_mult,
                             [(int(x.fast), int(x.slow), bool(x.on)) for x in rules.itertuples()],
                             mode, int(lookback), min_gain if use_gain else None)
            st.success(f"{len(r)} stock(s) match") if len(r) else st.info("No stock matches. Try ANY, or a longer lookback.")
            if len(r): st.dataframe(r, use_container_width=True, hide_index=True)

if __name__ == "__main__":
    run_app()
