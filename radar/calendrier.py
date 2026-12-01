"""Séances attendues de chaque place boursière : distinguer un jour de fermeture d'un cours manquant.

Un cours absent un jour de fermeture est normal ; un cours absent un jour de séance est un trou de collecte.
Un trou est signalé, retenté, et aucune note n'est calculée sur le cours reporté à sa place.
Calendriers : bibliothèque exchange_calendars (hors ligne). Place inconnue : seules les dates cotées comptent.
"""
import pandas as pd

PLACES = {"": "XNYS", "PA": "XPAR", "DE": "XETR", "L": "XLON", "MI": "XMIL", "SW": "XSWX", "MC": "XMAD",
          "AS": "XAMS", "HE": "XHEL", "BR": "XBRU", "ST": "XSTO", "CO": "XCSE"}
SEUIL = 0.98  # part des cours attendus exigée pour considérer une date comme complète


def place(ticker):
    return PLACES.get(ticker.rsplit(".", 1)[1] if "." in ticker else "")


def seances(close, fin=None):
    """Tableau booléen dates × valeurs : vrai si la place de la valeur devait coter ce jour-là.
    close : cours bruts, sans report. Les dates vont du premier cours à `fin` (dernière date connue)."""
    import exchange_calendars as xc
    debut, fin = close.index.min(), pd.Timestamp(fin or close.index.max())
    jours, idx = {}, close.index[close.index <= fin]
    for code in sorted({c for c in map(place, close.columns) if c}):
        cal = xc.get_calendar(code, start=debut - pd.Timedelta(days=10))
        a, b = max(debut, cal.first_session), min(fin, cal.last_session)
        jours[code] = pd.DatetimeIndex(cal.sessions_in_range(a, b))
        idx = idx.union(jours[code])
    out = {}
    for t in close.columns:
        code = place(t)
        out[t] = idx.isin(jours[code]) if code else close[t].reindex(idx).notna().values
    return pd.DataFrame(out, index=idx)


def manquants(close, attendu, tickers, jours=5):
    """{valeur: [dates]} : séances attendues sans cours parmi les `jours` dernières dates connues."""
    tk = [t for t in tickers if t in close.columns]
    d = attendu.index[-jours:]
    trou = attendu.loc[d, tk] & close.reindex(index=d, columns=tk).isna()
    return {t: [x for x in d if trou.at[x, t]] for t in tk if trou[t].any()}


def sans_cours_le(close, attendu, tickers, date):
    """Valeurs dont la place cotait à `date` mais dont le cours manque."""
    d = pd.Timestamp(date)
    return {t for t in tickers if t in close.columns and d in attendu.index and attendu.at[d, t]
            and (d not in close.index or pd.isna(close.at[d, t]))}


def complet(close, attendu, tickers, date, seuil=SEUIL):
    d = pd.Timestamp(date)
    dus = [t for t in tickers if t in close.columns and d in attendu.index and attendu.at[d, t]]
    return not dus or 1 - len(sans_cours_le(close, attendu, dus, d)) / len(dus) >= seuil
