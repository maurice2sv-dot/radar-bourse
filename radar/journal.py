"""Journal des prédictions et auto-adaptation (poids des sources et des couples catégorie x secteur)."""
import numpy as np
import pandas as pd

from . import calendrier, db
from .events import SENSITIVE, SECTORS, rel_exposure

ZMIN = {"source": 1.96, "catsec": 2.58}  # seuil plus strict pour les couples : 81 tests simultanés


def log_predictions(con, run_date, rows, kind):
    con.executemany(
        "INSERT OR REPLACE INTO predictions(run_date,ticker,horizon,p_up,p_raw,driver,kind) VALUES (?,?,?,?,?,?,?)",
        [(run_date, t, h, p, pr, drv, kind) for t, h, p, pr, drv in rows])
    con.commit()


NOTATION = 2  # 2 : cours réels et séances propres à chaque place (décembre 2026)
EXCLU = 2     # resolved = 2 : jamais notée (place fermée le jour du signal)
DELAI = 7     # jours après la dernière échéance : au-delà, on note les valeurs disponibles sans attendre les trous


class Echeances:
    """Rendements à h séances de chaque place, calculés sur les seuls cours réellement observés.

    close : cours bruts (sans report), NaN hors univers. attendu : tableau des séances attendues (voir
    calendrier.seances) ; absent, chaque date de `close` est une séance. membre : appartenance à l'univers."""

    def __init__(self, close, attendu=None, membre=None):
        if attendu is None:
            attendu = pd.DataFrame(True, index=close.index, columns=close.columns)
        self.idx = attendu.index
        self.cols = close.columns
        self.px = close.reindex(index=self.idx)
        self.att = attendu.reindex(columns=self.cols).fillna(False).astype(bool)
        self.membre = None if membre is None else membre.reindex(index=close.index, columns=self.cols).fillna(False).astype(bool)
        self.sess = {t: np.flatnonzero(self.att[t].values) for t in self.cols}
        self.cache = {}

    def calcul(self, run_date, h):
        """(rendements, valeurs exclues, prêt). Prêt : toutes les places ont atteint leur échéance et les cours
        sont là (au moins calendrier.SEUIL), ou le délai d'attente des cours manquants est dépassé."""
        if (run_date, h) in self.cache:
            return self.cache[(run_date, h)]
        d = pd.Timestamp(run_date)
        pos = self.idx.searchsorted(d, side="right") - 1
        r, exclus, attente, manque, fin_max = {}, set(), 0, 0, -1
        for j, t in enumerate(self.cols):
            if pos < 0:
                break
            s = self.sess[t]
            i = np.searchsorted(s, pos)
            if i >= len(s) or s[i] != pos:
                exclus.add(t)  # place fermée le jour du signal
                continue
            if self.membre is not None and not (d in self.membre.index and self.membre.at[d, t]):
                continue
            if i + h >= len(s):
                attente += 1
                continue
            fin = s[i + h]
            a, b = self.px.iat[pos, j], self.px.iat[fin, j]
            fin_max = max(fin_max, fin)
            if a == a and b == b:
                r[t] = b / a - 1
            else:
                manque += 1
        pret = bool(r) and not attente and (
            manque / (len(r) + manque) <= 1 - calendrier.SEUIL
            or (self.idx[-1] - self.idx[fin_max]).days > DELAI)
        out = (pd.Series(r, dtype=float), exclus, pret)
        self.cache[(run_date, h)] = out
        return out


def resolve(con, close, wl=None, attendu=None, membre=None):
    """Compare les prédictions échues au réel : rendement de la valeur moins celui de son secteur (ou du marché).
    Aucune note sur un cours reporté ; les valeurs dont la place était fermée le jour du signal sont exclues."""
    ech = Echeances(close, attendu, membre)
    secteur = pd.Series({t: (wl or {}).get(t, {}).get("sector") for t in close.columns}, dtype=object)
    moyennes, upd, excl = {}, [], []
    for run_date, t, h, p in con.execute("SELECT run_date,ticker,horizon,p_up FROM predictions WHERE resolved=0").fetchall():
        if t not in close:
            continue
        r, exclus, pret = ech.calcul(run_date, h)
        if t in exclus:
            excl.append((EXCLU, run_date, t, h))
            continue
        if not pret or t not in r.index:
            continue
        if (run_date, h) not in moyennes:
            moyennes[(run_date, h)] = (r.groupby(secteur.reindex(r.index)).mean() if wl else None, float(r.mean()))
        par_secteur, tous = moyennes[(run_date, h)]
        x = float(r[t] - (par_secteur[secteur[t]] if wl else tous))
        if x == x:
            upd.append((x, int((p > 0.5) == (x > 0)), run_date, t, h))
    con.executemany("UPDATE predictions SET resolved=1, realized=?, hit=? WHERE run_date=? AND ticker=? AND horizon=?", upd)
    con.executemany("UPDATE predictions SET resolved=? WHERE run_date=? AND ticker=? AND horizon=?", excl)
    con.commit()
    return len(upd)


def renoter(con):
    """Changement de règle de notation : copie de sauvegarde des journaux, puis toutes les notes sont à recalculer.
    Les prévisions elles-mêmes ne changent pas. Une seule fois."""
    if db.meta_get(con, "notation") == NOTATION:
        return 0
    n = con.execute("SELECT COUNT(*) FROM predictions WHERE resolved=1").fetchone()[0]
    for table in ("predictions", "watch_log"):
        con.execute(f"CREATE TABLE IF NOT EXISTS {table}_avant_v{NOTATION} AS SELECT * FROM {table}")
    con.execute("UPDATE predictions SET resolved=0, realized=NULL, hit=NULL")
    con.execute("UPDATE watch_log SET resolved=0, excess=NULL, beat=NULL")
    db.meta_set(con, "notation", NOTATION)
    return n


def live_stats(con):
    """naif : part des cas où répondre toujours la même chose (« fera moins bien », ou l'inverse selon le plus
    fréquent) aurait eu raison. C'est le point de comparaison de la part de prévisions justes."""
    q = """SELECT horizon, kind, COUNT(*) n, AVG(hit) hit,
           AVG((p_up-(realized>0))*(p_up-(realized>0))) brier,
           MAX(AVG(realized>0), 1-AVG(realized>0)) naif
           FROM predictions WHERE resolved=1 GROUP BY horizon, kind"""
    return pd.read_sql(q, con)


SHRINK_NEUTRE = 0.3
PERIODES_MIN = 20  # périodes indépendantes en direct exigées avant d'adapter le coefficient


def independent_hits(con, h=5):
    """Réussite par date, sur des dates en direct dont les fenêtres de h jours ouvrés ne se chevauchent pas.
    Les valeurs d'une même date évoluent ensemble : une date compte pour une seule observation."""
    out, last = [], None
    for d, hit in con.execute("SELECT run_date, AVG(hit) FROM predictions WHERE resolved=1 AND kind='live' AND horizon=? "
                              "GROUP BY run_date ORDER BY run_date", (h,)):
        if last is None or np.busday_count(last, d) >= h:
            out.append(float(hit))
            last = d
    return out


def shrink_factor(stats, main, periodes):
    """Plus le modèle a fait ses preuves en conditions réelles, moins on rétrécit ses probabilités vers 50 %.
    periodes : réussite par période indépendante (voir independent_hits) ; coefficient neutre tant qu'il y en a moins
    de PERIODES_MIN. Renvoie (coefficient, prévisions résolues, part de prévisions justes)."""
    s = stats[(stats.horizon == main)]
    n = int(s.n.sum())
    hit = float((s.hit * s.n).sum() / n) if n else None
    if len(periodes) < PERIODES_MIN:
        return SHRINK_NEUTRE, n, hit
    return float(np.clip(SHRINK_NEUTRE + (np.mean(periodes) - 0.5) * 6, 0.1, 1.0)), n, hit


CALIB_DATES_MIN = 60   # dates résolues en direct exigées avant de recalibrer les probabilités
CALIB_BORNES = (0.35, 0.65)
CALIB_DEPART = 1e-3    # pente ajoutée : la transformation reste strictement croissante, le classement ne change pas


def calibration(con, h):
    """Recalibrage des probabilités brutes (régression isotonique : courbe croissante ajustée à la fréquence
    réelle de hausse relative), appris sur les seules prévisions en direct déjà résolues. Renvoie (fonction ou
    None, nombre de dates résolues). Inactif tant que les dates résolues sont moins de CALIB_DATES_MIN.
    La transformation est strictement croissante : elle change l'échelle des probabilités, jamais le classement."""
    from sklearn.isotonic import IsotonicRegression
    d = pd.read_sql("SELECT run_date, p_raw, realized FROM predictions WHERE kind='live' AND resolved=1 "
                    "AND horizon=? AND p_raw IS NOT NULL AND realized IS NOT NULL", con, params=(h,))
    nd = int(d["run_date"].nunique())
    if nd < CALIB_DATES_MIN:
        return None, nd
    iso = IsotonicRegression(y_min=CALIB_BORNES[0], y_max=CALIB_BORNES[1], out_of_bounds="clip")
    iso.fit(d["p_raw"].values, (d["realized"].values > 0).astype(float))
    return (lambda p: np.clip(iso.predict(p) + CALIB_DEPART * (np.asarray(p) - 0.5), *CALIB_BORNES)), nd


def learn_weights(con, close, scores, wl, h=5):
    """Recalcule tous les poids depuis l'historique complet.
    Pour chaque article échu : le secteur (ou la valeur) visé a-t-il surperformé le marché dans le sens prévu ?
    Une observation par jour et par clé. Le nombre d'observations indépendantes est borné par durée / h
    (les fenêtres de h jours se chevauchent). Un poids ne quitte 1,0 que si le test est significatif."""
    if scores.empty:
        return 0, 0
    idx, n = close.index, len(close)
    fwd = close.shift(-h) / close - 1
    mkt = fwd.mean(axis=1)
    xr = rel_exposure(wl)
    sec_x = {}
    for s in SECTORS:
        cols = [t for t in close.columns if wl[t]["sector"] == s]
        if cols:
            sec_x[s] = (fwd[cols].mean(axis=1) - mkt).values
    tk_x = {t: (fwd[t] - mkt).values for t in close.columns}
    # centrage sur la médiane : un secteur qui monte tout le temps ne valide pas à tort chaque événement
    sec_x = {k: v - np.nanmedian(v) for k, v in sec_x.items()}
    tk_x = {k: v - np.nanmedian(v) for k, v in tk_x.items()}
    obs = {}  # (kind, key) -> {jour: [somme des succès, nombre]}

    def add(kind, key, pos, hit):
        a = obs.setdefault((kind, key), {}).setdefault(pos, [0, 0])
        a[0] += hit
        a[1] += 1

    pos_all = np.minimum(idx.searchsorted(scores["date"].values), n - 1)
    for row, pos in zip(scores.itertuples(), pos_all):
        if pos >= n - h:
            continue  # pas encore échu
        vals = {c: i * (row.polarity if c in SENSITIVE else 1.0) for c, i in row.cats.items()}
        eff = {}
        for s, x in sec_x.items():
            real = x[pos]
            if real != real:
                continue
            tot = 0.0
            for c, v in vals.items():
                e = v * xr[c][s]
                tot += e
                if abs(xr[c][s]) >= 0.1 and abs(v) > 1e-9:
                    add("catsec", f"{c}|{s}", pos, int(np.sign(e) * real > 0))
            eff[s] = tot
        for s in sorted(eff, key=lambda k: -abs(eff[k]))[:2]:
            if abs(eff[s]) >= 0.1:
                add("source", row.source, pos, int(np.sign(eff[s]) * sec_x[s][pos] > 0))
        if abs(row.polarity) > 1e-9:
            for t in row.tickers:
                real = tk_x.get(t, [np.nan] * n)[pos]
                if real == real:
                    add("source", row.source, pos, int(np.sign(row.polarity) * real > 0))
    out, sig = [], 0
    for (kind, key), days in obs.items():
        N = len(days)
        H = sum(a / b for a, b in days.values())
        span = max(days) - min(days) + 1
        neff = min(N, max(1.0, span / h))
        rate = H / N
        z = (rate - 0.5) * 2 * np.sqrt(neff)
        ok = N >= 30 and abs(z) >= ZMIN[kind]
        sig += bool(ok and kind == "catsec")
        val = float(np.clip(1 + ((H + 5) / (N + 10) - 0.5) * 8, 0.2, 2.5)) if ok else 1.0
        out.append((kind, key, val, N, H, float(z)))
    con.execute("DELETE FROM weights")
    con.executemany("INSERT INTO weights VALUES (?,?,?,?,?,?)", out)
    con.commit()
    return sum(1 for o in out if o[0] == "catsec"), int(sig)


def log_watch(con, run_date, tickers, p5):
    """Enregistre les valeurs signalées dans le brief (ce que l'utilisateur lit réellement)."""
    con.execute("DELETE FROM watch_log WHERE run_date=? AND resolved=0", (run_date,))
    con.executemany("INSERT OR REPLACE INTO watch_log(run_date,rank,ticker,p5) VALUES (?,?,?,?)",
                    [(run_date, i + 1, t, p) for i, (t, p) in enumerate(zip(tickers, p5))])
    con.commit()


def resolve_watch(con, close, h=5, attendu=None, membre=None):
    """Après h séances : la valeur signalée a-t-elle battu la moyenne des valeurs suivies ?"""
    ech, upd, excl = Echeances(close, attendu, membre), [], []
    for run_date, rank, t in con.execute("SELECT run_date,rank,ticker FROM watch_log WHERE resolved=0").fetchall():
        if t not in close:
            continue
        r, exclus, pret = ech.calcul(run_date, h)
        if t in exclus:
            excl.append((EXCLU, run_date, rank))
        elif pret and t in r.index:
            x = float(r[t] - r.mean())
            upd.append((x, int(x > 0), run_date, rank))
    con.executemany("UPDATE watch_log SET resolved=1, excess=?, beat=? WHERE run_date=? AND rank=?", upd)
    con.executemany("UPDATE watch_log SET resolved=? WHERE run_date=? AND rank=?", excl)
    con.commit()
    return len(upd)


def intervalle_par_jour(lignes, tirages=4000):
    """Intervalle à 90 % de la moyenne, par tirage répété des jours (les valeurs d'un même jour évoluent ensemble).
    lignes : (jour, valeur). Moins de 3 jours : pas d'intervalle."""
    jours = {}
    for j, v in lignes:
        jours.setdefault(j, []).append(v)
    if len(jours) < 3:
        return None
    s = np.array([sum(v) for v in jours.values()], dtype=float)
    n = np.array([len(v) for v in jours.values()], dtype=float)
    i = np.random.default_rng(0).integers(0, len(s), (tirages, len(s)))
    return [float(x) for x in np.percentile(s[i].sum(1) / n[i].sum(1), [5, 95])]


def watch_stats(con):
    n, beat, ex = con.execute("SELECT COUNT(*), AVG(beat), AVG(excess) FROM watch_log WHERE resolved=1").fetchone()
    days = con.execute("SELECT COUNT(DISTINCT run_date) FROM watch_log WHERE resolved=1").fetchone()[0]
    pending = con.execute("SELECT COUNT(DISTINCT run_date) FROM watch_log WHERE resolved=0").fetchone()[0]
    r = con.execute("SELECT run_date, beat, excess FROM watch_log WHERE resolved=1 ORDER BY run_date, rank").fetchall()
    return {"n": int(n), "jours": int(days), "beat": beat, "excess": ex, "en_attente": int(pending),
            "beat_ic": intervalle_par_jour([(d, b) for d, b, _ in r]),
            "excess_ic": intervalle_par_jour([(d, x) for d, _, x in r])}


DATES_MIN = 20  # dates résolues exigées avant l'appréciation de la période fraîche


def _jour_ouvre(d, k):
    """k jours ouvrés après d (estimation : jours fériés et passages manqués non pris en compte)."""
    return str(np.busday_offset(str(d), k, roll="backward"))


def fresh_stats(con, debut, h=5):
    """Période fraîche : prévisions faites en direct après `debut`, jamais vues pendant la construction ni les réglages.
    IC par date (corrélation de rang entre probabilité prévue et résultat réel), t sur dates sans chevauchement."""
    p = pd.read_sql("SELECT run_date, ticker, p_up, realized FROM predictions WHERE kind='live' AND resolved=1 "
                    "AND horizon=? AND run_date>=?", con, params=(h, str(debut)))
    out = {"debut": str(debut), "dates": 0, "ic": None, "t": None, "justes": None, "naif": None, "n": int(len(p)),
           "requis": DATES_MIN, "premier_attendu": _jour_ouvre(debut, h),
           "complet_attendu": _jour_ouvre(debut, DATES_MIN - 1 + h)}
    if p.empty:
        return out
    ic = p.groupby("run_date").apply(lambda g: g["p_up"].rank().corr(g["realized"].rank()) if len(g) > 5 else np.nan).dropna()
    icn = ic.iloc[::h]
    if len(ic):  # la prochaine date résolue suit la dernière acquise
        out["complet_attendu"] = _jour_ouvre(max(ic.index), h + DATES_MIN - len(ic)) if len(ic) < DATES_MIN else None
    out.update(dates=int(len(ic)), ic=float(ic.mean()) if len(ic) else None,
               t=float(icn.mean() / icn.std() * np.sqrt(len(icn))) if len(icn) > 2 and icn.std() > 0 else None,
               justes=float(((p["p_up"] > 0.5) == (p["realized"] > 0)).mean()),
               naif=float(max((p["realized"] > 0).mean(), 1 - (p["realized"] > 0).mean())))
    return out
