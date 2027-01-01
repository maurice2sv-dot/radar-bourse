"""Orchestration : collecte, scoring, apprentissage, prédiction, journal, rapport."""
import datetime as dt
import json
import pathlib

import numpy as np
import pandas as pd

from . import analysis, calendrier, collect, db, europe, events, features, gdelt, gdelt_events, journal, model, portefeuille, regime, risque, univers


def score_new(con, cfg):
    matchers = events.company_matchers(cfg["watchlist"])
    rows = con.execute("SELECT a.id,a.date,a.source,a.title,a.text FROM articles a "
                       "LEFT JOIN scores s ON s.id=a.id WHERE s.id IS NULL").fetchall()
    out = []
    for i, d, src, title, text in rows:
        s = events.score_article(title, text, matchers)
        out.append((i, d, src, title, json.dumps(s["cats"]), s["polarity"], json.dumps(s["tickers"]), json.dumps(s["techs"])))
    con.executemany("INSERT INTO scores(id,date,source,title,cats,polarity,tickers,techs) VALUES (?,?,?,?,?,?,?,?)", out)
    con.commit()
    return len(out)


def gdelt_to_scores(con, cfg=None):
    """Transforme les séries GDELT en signaux quotidiens. Volume et ton sont comparés à leur propre norme
    des 90 jours précédents. Le signal du jour J est daté J+1 : il n'est connu qu'une fois la journée finie.
    Les séries par valeur viennent de l'ancienne collecte (config gdelt.enabled: false), arrêtée depuis le
    15/11/2026 : elles sont écartées tant que cette collecte reste arrêtée (plus de signal figé dans les variables)."""
    g = pd.read_sql("SELECT kind,key,date,vol,tone FROM gdelt", con, parse_dates=["date"])
    if cfg is not None and not cfg.get("gdelt", {}).get("enabled", False):
        con.execute("DELETE FROM scores WHERE id LIKE 'gd-ticker-%'")
        con.commit()
        g = g[g["kind"] != "ticker"]
    if g.empty:
        return 0
    today = pd.Timestamp(dt.datetime.now(dt.timezone.utc).date())
    rows = []
    for (kind, key), s in g.groupby(["kind", "key"]):
        s = s.sort_values("date")
        s = s[s["date"] < today]  # journée en cours incomplète
        base = s["vol"].shift(1).rolling(90, min_periods=20).mean()
        ratio = (s["vol"] / (base + 1e-9)).clip(0, 4)
        tm = s["tone"].shift(1).rolling(90, min_periods=20).median()
        ts = s["tone"].shift(1).rolling(90, min_periods=20).std()
        pol = ((s["tone"] - tm) / (2 * ts + 1e-6)).clip(-1, 1).fillna(0)
        for d, b, r, p in zip(s["date"], base, ratio, pol):
            if b != b or b <= 0:
                continue
            day = (d + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
            cats, tk = ({key: float(r) / 2}, []) if kind == "cat" else ({}, [key])
            rows.append((f"gd-{kind}-{key}-{day}", day, "GDELT", f"GDELT {key} : volume ×{r:.1f}, ton {p:+.2f}",
                         json.dumps(cats), float(p), json.dumps(tk), "[]", float(r)))
    con.executemany("INSERT OR REPLACE INTO scores(id,date,source,title,cats,polarity,tickers,techs,vol) VALUES (?,?,?,?,?,?,?,?,?)", rows)
    con.commit()
    return len(rows)


def replay(con, df, feats, cfg):
    """Rejeu point-in-time : à chaque date passée, entraîne sur le seul passé connu et journalise."""
    if con.execute("SELECT COUNT(*) FROM predictions").fetchone()[0] > 0:
        return 0
    dates = sorted(df["date"].unique())
    n, step = cfg["replay_dates"], 5
    pts = dates[-(n * step) - 21:-21:step]
    for d in pts:
        rows = []
        for h in cfg["horizons"]:
            tk, p = model.predict_at(df, d, feats, h, iters=80)
            rows += [(t, h, float(x), float(x), "") for t, x in zip(tk, p)]
        journal.log_predictions(con, pd.Timestamp(d).strftime("%Y-%m-%d"), rows, "replay")
    return len(pts)


def evaluation(con, d, cfg, h, macro=None):
    """Sélection des groupes de variables (hebdomadaire, période de développement seulement),
    puis mesure sur la période de test réservée avec les groupes retenus."""
    debut = str(cfg["evaluation"]["test_reserve_debut"])
    sel = db.meta_get(con, "selection")
    today = dt.date.today()
    # couverture de chaque groupe (valeurs ayant des données) : une source qui arrive relance la sélection
    cov = {g: int(d.loc[d[f].notna().any(axis=1), "ticker"].nunique()) for g, f in model.GROUPS.items()}
    grown = sel is not None and any(n > 1.2 * sel.get("couverture", {}).get(g, 0) + 1 for g, n in cov.items())
    stale = (sel is None or sel.get("reserve_debut") != debut or sel.get("version") != 5 or grown
             or (today - dt.date.fromisoformat(sel["date"])).days >= cfg["evaluation"].get("reselection_jours", 7))
    if stale:
        groups, trace, dev = model.select_groups(d, cfg, h)
        sel = {"version": 5, "date": today.isoformat(), "reserve_debut": debut, "groupes": groups, "trace": trace, "dev": dev,
               "couverture": cov}
        dates, dev_folds, _ = model.split(d, cfg, h)
        sel["frequence"] = model.test_frequence(model.walk(d, model.feats_for(groups), h, dev_folds, dates), h,
                                                cfg["evaluation"].get("cout_bps", 10))
        db.meta_set(con, "selection", sel)
    res = sel.get("reserve_cache") if not stale else None
    if res is None or sel.get("reserve_groupes") != sel["groupes"]:
        # recalcul hebdomadaire seulement : le test réservé ne sert plus aux réglages (voir période fraîche)
        res = model.evaluate_reserve(d, cfg, h, sel["groupes"])
        sel.update(reserve_cache=res, reserve_groupes=sel["groupes"])
        db.meta_set(con, "selection", sel)
    if stale or "regimes" not in sel or sel.get("regimes_groupes") != sel["groupes"]:
        # fiabilité selon le climat de marché : mêmes prévisions hors échantillon (développement + test réservé),
        # classées selon le VIX du jour du signal et sur les épisodes de stress connus (recalcul hebdomadaire)
        try:
            dates = np.array(sorted(d["date"].unique()))
            r = model.walk(d, model.feats_for(sel["groupes"]), h, regime.plis(dates), dates)
            rg = regime.par_regime(r, h, macro, cfg["evaluation"].get("cout_bps", 10), model.evaluate)
            rg["frein"] = regime.effet_frein(r, d, h, macro)
            sel.update(regimes=rg, regimes_groupes=sel["groupes"])
        except Exception as ex:
            sel.update(regimes={"erreur": f"{type(ex).__name__} {str(ex)[:80]}"}, regimes_groupes=sel["groupes"])
        db.meta_set(con, "selection", sel)
    opened = db.meta_get(con, "reserve_ouverte")
    if opened is None or opened.get("debut") != debut:
        opened = {"debut": debut, "le": today.isoformat()}
        db.meta_set(con, "reserve_ouverte", opened)
    prochain = dt.date.fromisoformat(sel["date"]) + dt.timedelta(days=cfg["evaluation"].get("reselection_jours", 7))
    out = dict(sel, reserve=res, reserve_ouverte_le=opened["le"], recalcule=stale, prochain_recalcul=prochain.isoformat())
    out.pop("reserve_cache", None)
    return out


def run(cfg, root=".", do_replay=True):
    log, errs = {}, []
    con = db.connect(cfg, root)
    hz, main = cfg["horizons"], cfg["main_horizon"]
    live = cfg["mode"] == "live"
    if live:  # univers élargi et appartenance historique (contre le biais du survivant)
        wl_full, membership, ulog, uerrs = univers.load(cfg, root, live=True)
        log.update(ulog)
        errs += uerrs
    else:
        wl_full, membership = cfg["watchlist"], {t: [[None, None]] for t in cfg["watchlist"]}
    actives = {t: v for t, v in wl_full.items() if univers.is_active(membership.get(t, [[None, None]]))}
    if cfg["mode"] == "demo":
        if con.execute("SELECT COUNT(*) FROM prices").fetchone()[0] == 0:
            collect.demo_generate(cfg, con)
    else:  # chaque source est isolée : une panne est signalée, jamais bloquante
        st, e = collect.collect_prices_live(dict(cfg, watchlist=wl_full), con)
        log["cours"], errs = st["sources"], errs + e
        try:
            cc, e = collect.cross_check(dict(cfg, watchlist=actives), con)
            log.update(cc)
            errs += e
        except Exception as ex:
            log["controle_croise"] = f"indisponible ({type(ex).__name__})"
            errs.append(f"contrôle croisé des cours indisponible ({type(ex).__name__})")
        try:
            log["resultats"], e = collect.collect_earnings_live(dict(cfg, watchlist=actives), con)
            errs += e
            log["marches"], e = collect.collect_macro_live(cfg, con)
            errs += e
            log["fondamentaux"], e = collect.collect_fundamentals_live(dict(cfg, watchlist=wl_full), con)
            errs += e
        except Exception as ex:
            errs.append(f"calendrier des résultats : {type(ex).__name__}")
        try:
            log["flux_ok"], ko = collect.collect_news_live(cfg, con, root)
            errs += ko
        except Exception as ex:
            errs.append(f"flux RSS : {type(ex).__name__}")
        try:
            log["gdelt_series"], e = gdelt.import_csv(cfg, con, root)
            errs += e
            log["gdelt_evenements"], e = gdelt_events.collect(cfg, con)  # après l'import : prime sur les anciennes séries
            errs += e
            log["gdelt_signaux"] = gdelt_to_scores(con, cfg)
        except Exception as ex:
            errs.append(f"GDELT : {type(ex).__name__} {str(ex)[:80]}")
    log["nouveaux_articles"] = score_new(con, cfg)

    close, volume, dropped = features.load_prices(con, wl_full)
    if close.shape[1] < 5 or len(close) < 300:
        raise RuntimeError(f"Cours insuffisants ({close.shape[1]} valeurs, {len(close)} jours) : {errs}")
    dropped = [t for t in dropped if t in actives]
    if dropped:
        errs.append(f"valeurs actives écartées faute d'historique ({len(dropped)}) : " + ", ".join(dropped[:15])
                    + (" ..." if len(dropped) > 15 else ""))
    wl = {t: wl_full[t] for t in close.columns}
    member = univers.mask(membership, close.index, close.columns)
    close_m = close.where(member)
    # cours bruts et séances attendues : aucune note sur un cours reporté, trous signalés
    brut = features.load_raw_prices(con, close.columns)
    suivis = [t for t in close.columns if t in actives]
    if live:
        attendu = calendrier.seances(brut, close.index[-1])
        trous = calendrier.manquants(brut, attendu, suivis)
        if trous:
            dates = sorted({d for ds in trous.values() for d in ds})
            errs.insert(0, f"cours manquants ({len(trous)} valeurs sur {len(suivis)}, séances du "
                        + ", ".join(d.strftime("%d/%m") for d in dates) + ") : " + ", ".join(sorted(trous)[:15])
                        + (" ..." if len(trous) > 15 else ""))
    else:
        attendu = None
    sus = collect.suspicious_moves(close, member)
    if sus:
        errs.append("cours suspects (plus de 40 % en une séance, à vérifier) : " + ", ".join(sus[:8]))
    log["univers_du_jour"] = int(member.iloc[-1].sum())
    if live:  # biais du survivant résiduel : part des membres historiques de l'indice dont on a les cours
        try:
            log["couverture_indice"] = univers.couverture(root, close)
        except Exception as ex:
            log["couverture_indice"] = f"indisponible ({type(ex).__name__})"
    scores = features.load_scores(con)

    # 1. Évaluation honnête : poids neutres (les poids appris utilisent des rendements qui seraient « futurs »)
    cal = {"earn": features.load_earnings(con), "cb": cfg.get("calendrier", {}).get("banques_centrales", {})}
    macro = features.load_macro(con)
    fund = features.load_fundamentals(con)
    df0 = features.build_features(close, volume, scores, wl, hz, cal=cal, macro=macro, fund=fund, member=member)
    ev = evaluation(con, df0.dropna(subset=["ret20"]), cfg, main, macro)

    # 2. Journal : rejeu point-in-time puis résolution
    if do_replay:
        log["rejeu"] = replay(con, df0, features.ALL_FEATS, cfg)
    a_renoter = journal.renoter(con)
    if a_renoter:
        log["notes_recalculees"] = int(a_renoter)
    notes = brut.where(univers.mask(membership, brut.index, brut.columns))
    appartient = univers.mask(membership, brut.index, brut.columns)
    log["resolues"] = journal.resolve(con, notes, wl, attendu=attendu, membre=appartient)
    log["signalees_resolues"] = journal.resolve_watch(con, notes, h=main, attendu=attendu, membre=appartient)

    # 3. Apprentissage : poids des sources et des couples catégorie x secteur, avec test de signification
    n_tests, n_sig = journal.learn_weights(con, close_m, scores, wl, h=main)
    wsrc, wcs = db.get_weights(con, "source"), db.get_weights(con, "catsec")

    # 4. Prédiction du jour avec les poids appris
    df = features.build_features(close, volume, scores, wl, hz, wsrc, wcs, cal=cal, macro=macro, fund=fund, member=member)
    preds, last = model.predict_latest(df.dropna(subset=["ret20"]), model.feats_for(ev["groupes"]), hz)
    stats = journal.live_stats(con)
    periodes = journal.independent_hits(con, main)
    k, n_res, hit = journal.shrink_factor(stats, main, periodes)
    preds["p_up"] = 0.5 + k * (preds["p_raw"] - 0.5)
    calib = {}
    for h in hz:  # recalibrage monotone (classement inchangé) dès CALIB_DATES_MIN dates résolues en direct
        f, nd = journal.calibration(con, h)
        calib[str(h)] = {"actif": f is not None, "dates": nd, "requis": journal.CALIB_DATES_MIN}
        if f is not None:
            m = preds["h"] == h
            preds.loc[m, "p_up"] = f(preds.loc[m, "p_raw"].values)
    rep = analysis.analyze(df, scores, close, dict(cfg, watchlist=wl), preds, wcs, cal, macro)
    run_date = last.strftime("%Y-%m-%d")
    # une prévision faite sur un ancien cours (trou à la date du signal) n'entre pas au journal
    perimes = calendrier.sans_cours_le(brut, attendu, suivis, last) if live else set()
    signalees = [w for w in rep["watch"][:3] if w["ticker"] not in perimes]
    journal.log_watch(con, run_date, [w["ticker"] for w in signalees], [w["p"][str(main)] for w in signalees])
    journal.log_predictions(con, run_date, [(r.ticker, int(r.h), r.p_up, r.p_raw, rep["drivers"][r.ticker])
                                            for r in preds.itertuples() if r.ticker not in perimes], "live")
    rep["cours_perimes"] = sorted(perimes)

    def w(kind, where=""):
        return [{"key": a, "value": b, "n": c, "hits": d, "z": z} for a, b, c, d, z in
                con.execute(f"SELECT key,value,n,hits,z FROM weights WHERE kind=? {where} ORDER BY ABS(z) DESC", (kind,))]

    pairs = []
    for x in w("catsec", "AND value<>1"):
        c, s = x["key"].split("|")
        pairs.append(dict(x, key=f"{analysis.CAT_FR[c]} × {analysis.SEC_FR[s]}"))
    today = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    rep.update({"mode": cfg["mode"], "eval": ev, "main_horizon": main, "horizons": hz,
                "weights_source": w("source"), "weights_pairs": pairs, "n_tests": n_tests, "n_sig": n_sig,
                "suivi": journal.watch_stats(con),
                "fraiche": journal.fresh_stats(con, cfg["evaluation"].get("periode_fraiche_debut", run_date), main), "cout_bps": cfg["evaluation"].get("cout_bps", 10), "gain_min_ic": cfg["evaluation"].get("gain_min_ic", 0.003), "journal": stats.to_dict("records"), "calibration": calib, "shrink": k, "shrink_periodes": len(periodes), "shrink_requis": journal.PERIODES_MIN, "n_resolved": n_res, "live_hit": hit,
                "n_articles": int(len(scores)), "n_gdelt": int((scores["source"] == "GDELT").sum()) if len(scores) else 0,
                "generated_utc": today.strftime("%Y-%m-%d %H:%M"), "stale_days": int((today.date() - last.date()).days),
                "errors": errs, "log": log})
    rep.pop("drivers")
    out = pathlib.Path(root) / "data"
    try:  # profil de risque de chaque valeur (volatilité, bêta, pire baisse sur un an)
        rq = risque.metrics(close, member)
        rep["risque"] = {t: {k: round(v, 4) if isinstance(v, float) else v for k, v in x.items()} for t, x in rq.items()}
        rep["profils"] = risque.par_profil(rq, rep["all_p5"])
    except Exception as ex:
        rq = {}
        errs.append(f"profils de risque : {type(ex).__name__} {str(ex)[:80]}")
    try:  # suivi des valeurs européennes (affichage seulement)
        rep["europe"] = europe.resume(close, rep["all_p5"])
    except Exception as ex:
        errs.append(f"suivi européen : {type(ex).__name__} {str(ex)[:80]}")
    try:  # portefeuille fictif : règle appliquée sans argent réel, état conservé dans data/
        nom = "portefeuille.json" if cfg["mode"] == "live" else "portefeuille_demo.json"
        if live and not calendrier.complet(brut, attendu, suivis, last):
            # cours incomplets : le portefeuille attend, les séances seront reprises avec les cours réels
            etat = portefeuille.apercu(out / nom)
            if etat:
                rep["portefeuille"] = dict(etat, en_attente=run_date)
        else:
            rep["portefeuille"] = portefeuille.update(close, rep["all_p5"], run_date, out / nom, rep["cout_bps"],
                                                      member=member, macro=macro, refs=cfg.get("references"),
                                                      profils={t: x["profil"] for t, x in rq.items()},
                                                      frein=bool(rep.get("regime", {}).get("frein")))
    except Exception as ex:
        errs.append(f"portefeuille fictif : {type(ex).__name__} {str(ex)[:80]}")
    (out / "report.json").write_text(json.dumps(rep, ensure_ascii=False, default=float, indent=1))
    (out / "status.json").write_text(json.dumps({"genere_utc": rep["generated_utc"], "mode": cfg["mode"], "cours_au": run_date,
                                                 "jours_de_retard": rep["stale_days"], "anomalies": errs, "journal": log},
                                                ensure_ascii=False, indent=1))
    con.close()
    return rep
