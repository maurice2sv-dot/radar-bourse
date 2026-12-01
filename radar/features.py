"""Construction des variables : prix, signaux d'actualité pondérés, cibles relatives au marché."""
import json

import numpy as np
import pandas as pd

from .events import CATS, SECTORS, SENSITIVE, rel_exposure

PRICE_FEATS = ["ret1", "ret5", "ret20", "rel5", "rel20", "vol20", "volratio", "dist_ma50", "rsi", "vol_rel",
               "mkt_ret5", "mkt_ret20", "sec_id", "mom12_1"]
NEWS_FEATS = [f"n_{c}" for c in CATS] + ["news_comp", "co_sent", "co_mentions"]
CAL_FEATS = ["earn_next", "earn_since", "earn_surprise", "cb_next"]
MACRO_FEATS = ["vix_rel", "vix_chg5", "taux_chg20", "petrole_ret20", "dollar_ret20", "or_ret20"]
FUND_FEATS = ["f_ey", "f_bm", "f_roe", "f_croissance", "f_levier"]
ALL_FEATS = PRICE_FEATS + NEWS_FEATS + CAL_FEATS + MACRO_FEATS + FUND_FEATS


def load_prices(con, wl, min_rows=120):
    p = pd.read_sql("SELECT ticker,date,close,volume FROM prices", con, parse_dates=["date"])
    p = p[p["ticker"].isin(list(wl))]
    close = p.pivot(index="date", columns="ticker", values="close").sort_index()
    volume = p.pivot(index="date", columns="ticker", values="volume").sort_index()
    keep = [t for t in close.columns if close[t].notna().sum() >= min_rows]
    dropped = [t for t in wl if t not in keep]
    # jours fériés différents selon les places : on reporte le dernier cours connu (3 jours max)
    return close[keep].ffill(limit=3), volume[keep].ffill(limit=3), dropped


def load_raw_prices(con, columns):
    """Cours tels que collectés, sans aucun report : sert à noter les prévisions et à repérer les trous."""
    p = pd.read_sql("SELECT ticker,date,close FROM prices", con, parse_dates=["date"])
    p = p[p["ticker"].isin(list(columns))]
    return p.pivot(index="date", columns="ticker", values="close").sort_index().reindex(columns=list(columns))


def load_scores(con):
    s = pd.read_sql("SELECT id,date,source,title,cats,polarity,tickers,techs,vol FROM scores", con,
                    parse_dates=["date"])
    for c in ("cats", "tickers", "techs"):
        s[c] = s[c].map(json.loads)
    return s


def _roll3(pos, values, n, idx):
    out = np.zeros(n)
    np.add.at(out, pos, values)
    return pd.Series(out, index=idx).rolling(3, min_periods=1).sum()


def load_earnings(con):
    e = pd.read_sql("SELECT ticker,date,surprise FROM earnings", con, parse_dates=["date"])
    return e.sort_values("date")


def _cb_dates(cal):
    out = []
    for ds in (cal or {}).get("cb", {}).values():
        out += [np.datetime64(pd.Timestamp(str(d))) for d in ds]
    return np.array(sorted(out), dtype="datetime64[ns]")


def _to_next(ev, iv, cap):
    """Jours calendaires jusqu'au prochain événement (date incluse), plafonnés. Dates supposées connues d'avance."""
    if len(ev) == 0:
        return np.full(len(iv), float(cap))
    j = np.searchsorted(ev, iv, side="left")
    d = (ev[np.minimum(j, len(ev) - 1)] - iv) / np.timedelta64(1, "D")
    return np.clip(np.where(j < len(ev), d, cap), 0, cap)


def load_macro(con):
    m = pd.read_sql("SELECT symbol,date,close FROM macro", con, parse_dates=["date"])
    return m.pivot(index="date", columns="symbol", values="close").sort_index() if len(m) else pd.DataFrame()


def macro_frame(macro, idx):
    """Variables de marché communes à toutes les valeurs. Absentes : NaN (le modèle sait les ignorer)."""
    m = macro.reindex(macro.index.union(idx)).ffill(limit=5).reindex(idx) if macro is not None and len(macro) else pd.DataFrame(index=idx)
    g = lambda s: m[s] if s in m else pd.Series(np.nan, index=idx)
    vix = g("^VIX")
    out = pd.DataFrame(index=idx)
    out["vix_rel"] = vix / vix.rolling(252, min_periods=60).median()
    out["vix_chg5"] = vix.pct_change(5, fill_method=None)
    out["taux_chg20"] = g("^TNX").diff(20)
    out["petrole_ret20"] = g("CL=F").pct_change(20, fill_method=None)
    out["dollar_ret20"] = g("DX-Y.NYB").pct_change(20, fill_method=None)
    out["or_ret20"] = g("GC=F").pct_change(20, fill_method=None)
    return out


def load_fundamentals(con):
    f = pd.read_sql("SELECT ticker,concept,start,end,filed,val FROM fundamentals", con)
    if f.empty:
        return {}
    for c in ("start", "end", "filed"):
        f[c] = pd.to_datetime(f[c], errors="coerce")
    return {t: g for t, g in f.groupby("ticker")}


def fund_frame(fu, idx, price):
    """Ratios connus à chaque date (date de dépôt + 1 jour) : rendement bénéficiaire, valeur comptable / cours,
    rentabilité des capitaux propres, croissance du chiffre d'affaires, endettement."""
    out = pd.DataFrame(np.nan, index=idx, columns=FUND_FEATS)
    if fu is None or fu.empty:
        return out

    def pick(concepts, annual):
        a = fu[fu["concept"].isin(concepts)]
        if annual:
            dur = (a["end"] - a["start"]).dt.days
            a = a[(dur >= 330) & (dur <= 400)]
        else:
            a = a[a["start"].isna()]
        if a.empty:
            return None
        a = a.assign(prio=a["concept"].map({c: i for i, c in enumerate(concepts)}))
        return a.sort_values(["end", "prio", "filed"]).drop_duplicates("end")[["end", "filed", "val"]].sort_values("end")

    def asof(s, col="val"):
        if s is None or s.empty:
            return pd.Series(np.nan, index=idx)
        s = s.sort_values("filed")
        s = s[s["end"] == s["end"].cummax()]  # à chaque dépôt, la période la plus récente connue
        m = pd.merge_asof(pd.DataFrame({"date": idx}), s[["filed", col]].rename(columns={"filed": "date"}),
                          on="date", direction="backward", allow_exact_matches=False)
        return pd.Series(m[col].values, index=idx)

    ni = pick(["NetIncomeLoss"], True)
    rev = pick(["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet"], True)
    if rev is not None:
        gap = rev["end"].diff().dt.days
        rev = rev.assign(g=np.where(gap.between(330, 400), rev["val"] / rev["val"].shift(1) - 1, np.nan))
    NI, EQ = asof(ni), asof(pick(["StockholdersEquity"], False))
    mcap = asof(pick(["EntityCommonStockSharesOutstanding"], False)) * price.values
    out["f_ey"] = NI / mcap
    out["f_bm"] = EQ / mcap
    out["f_roe"] = NI / EQ.where(EQ > 0)
    out["f_croissance"] = asof(rev, "g") if rev is not None else np.nan
    out["f_levier"] = asof(pick(["Liabilities"], False)) / asof(pick(["Assets"], False))
    return out.replace([np.inf, -np.inf], np.nan)


def build_features(close, volume, scores, wl, horizons, wsrc=None, wcs=None, cal=None, macro=None, fund=None, member=None):
    """member : tableau booléen dates × valeurs (appartenance historique à l'univers). Les lignes hors univers
    sont retirées après le calcul des variables propres à chaque valeur, avant toute moyenne de marché ou de secteur."""
    wsrc, wcs = wsrc or {}, wcs or {}
    idx, n = close.index, len(close)
    iv = idx.values.astype("datetime64[ns]")
    cb_next = _to_next(_cb_dates(cal), iv, 15) / 15
    mf = macro_frame(macro, idx)
    earn = (cal or {}).get("earn")
    earn_by = {t: g for t, g in earn.groupby("ticker")} if earn is not None and len(earn) else {}
    xr = rel_exposure(wl)
    has = len(scores) > 0
    if has:
        pos = np.minimum(idx.searchsorted(scores["date"].values), n - 1)
        ws = scores["source"].map(lambda s: wsrc.get(s, 1.0)).values.astype(float)
        pol = scores["polarity"].values
        sv = scores["vol"].fillna(1.0).values
        cat3 = {}
        for c in CATS:
            inten = np.array([d.get(c, 0.0) for d in scores["cats"]])
            cat3[c] = _roll3(pos, ws * inten * (pol if c in SENSITIVE else 1.0), n, idx)
    else:
        cat3 = {c: pd.Series(np.zeros(n), index=idx) for c in CATS}
    rets = close.pct_change(fill_method=None)
    if member is not None:
        member = member.reindex(index=idx, columns=close.columns).fillna(False).astype(bool)
    mkt = (rets.where(member) if member is not None else rets).mean(axis=1)
    frames = []
    for t in close.columns:
        c, r1, v = close[t], rets[t], volume[t]
        sector = wl[t]["sector"]
        f = pd.DataFrame(index=idx)
        f["ret1"], f["ret5"], f["ret20"] = r1, c.pct_change(5, fill_method=None), c.pct_change(20, fill_method=None)
        f["vol20"] = r1.rolling(20).std()
        f["volratio"] = r1.rolling(5).std() / (r1.rolling(60).std() + 1e-9)
        f["dist_ma50"] = c / c.rolling(50).mean() - 1
        d = c.diff()
        up, dn = d.clip(lower=0).rolling(14).mean(), (-d.clip(upper=0)).rolling(14).mean()
        f["rsi"] = 100 - 100 / (1 + up / (dn + 1e-9))
        f["mom12_1"] = c.shift(21) / c.shift(252) - 1  # tendance 12 mois hors dernier mois (facteur classique)
        f["vol_rel"] = v / (v.rolling(20).mean() + 1e-9)
        f["mkt_ret5"] = mkt.rolling(5).sum()
        f["mkt_ret20"] = mkt.rolling(20).sum()
        g = earn_by.get(t)
        ev = g["date"].values.astype("datetime64[ns]") if g is not None else np.array([], dtype="datetime64[ns]")
        f["earn_next"] = _to_next(ev, iv, 30) / 30
        j = np.searchsorted(ev, iv, side="left") - 1  # dernier résultat strictement passé : surprise connue
        since = np.where(j >= 0, (iv - ev[np.maximum(j, 0)]) / np.timedelta64(1, "D"), 30) if len(ev) else np.full(n, 30.0)
        f["earn_since"] = np.clip(since, 0, 30) / 30
        sur = g["surprise"].values.astype(float) if g is not None else np.zeros(0)
        f["earn_surprise"] = np.clip(np.nan_to_num(np.where(j >= 0, sur[np.maximum(j, 0)], 0.0)), -0.5, 0.5) if len(ev) else 0.0
        f["cb_next"] = cb_next
        for k in MACRO_FEATS:
            f[k] = mf[k].values
        ff = fund_frame((fund or {}).get(t), idx, c)
        for k in FUND_FEATS:
            f[k] = ff[k].values
        f["sec_id"] = SECTORS.index(sector)  # sans lui, les actualités serviraient surtout à reconnaître le secteur
        comp = 0
        for k in CATS:
            f[f"n_{k}"] = cat3[k] * xr[k][sector]
            comp = comp + wcs.get(f"{k}|{sector}", 1.0) * f[f"n_{k}"]
        f["news_comp"] = comp
        if has:
            m = np.array([t in tk for tk in scores["tickers"]])
            f["co_sent"] = _roll3(pos[m], (ws * pol)[m], n, idx)
            ment = _roll3(pos[m], sv[m], n, idx)
        else:
            f["co_sent"], ment = 0.0, pd.Series(np.zeros(n), index=idx)
        f["co_mentions"] = ment / (ment.rolling(60, min_periods=10).mean() + 0.5)
        for h in horizons:
            f[f"fwd{h}"] = c.shift(-h) / c - 1
        f["ticker"], f["sector"], f["date"] = t, sector, idx
        if member is not None:
            f = f[member[t].values]
        if len(f):
            frames.append(f)
    df = pd.concat(frames, ignore_index=True)
    g = df.groupby("date")
    gs = df.groupby(["date", "sector"])
    for h in horizons:
        df[f"m{h}"] = df[f"fwd{h}"] - g[f"fwd{h}"].transform("mean")    # contre la moyenne des valeurs suivies
        df[f"x{h}"] = df[f"fwd{h}"] - gs[f"fwd{h}"].transform("mean")   # cible : contre la moyenne de son secteur
    for k in FUND_FEATS + ["mom12_1"]:  # comme les professionnels : rang de chaque valeur parmi celles qui publient
        df[k] = g[k].rank(pct=True)
    df["rel5"] = df["ret5"] - g["ret5"].transform("mean")
    df["rel20"] = df["ret20"] - g["ret20"].transform("mean")
    return df
