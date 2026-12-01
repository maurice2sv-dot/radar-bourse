"""Notation sur cours réels : jours de fermeture, cours manquants, points de comparaison."""
import numpy as np
import pandas as pd

from radar import calendrier, db, journal, model

TK = ["AAA", "BBB", "CCC.PA", "DDD.PA"]
WL = {t: {"sector": "tech"} for t in TK}


def _cours():
    # semaine de Thanksgiving 2026 : New York fermé le 26/11, Paris ouvert
    idx = pd.bdate_range("2026-11-23", "2026-12-01")
    close = pd.DataFrame(100.0, index=idx, columns=TK)
    for i, d in enumerate(idx):
        close.loc[d] = [100 + i, 100, 100 + 2 * i, 100]
    close.loc["2026-11-26", ["AAA", "BBB"]] = np.nan
    return close


def _base(tmp_path, lignes):
    con = db.connect({"db_path": "r.db", "mode": "live"}, tmp_path)
    journal.log_predictions(con, lignes[0], [(t, 1, 0.6, 0.6, "") for t in TK], "live")
    return con


def test_calendrier_distingue_ferie_et_trou():
    close = _cours()
    close.loc["2026-11-30", ["CCC.PA", "DDD.PA"]] = np.nan
    att = calendrier.seances(close)
    assert not att.loc["2026-11-26", "AAA"] and att.loc["2026-11-26", "CCC.PA"]
    trous = calendrier.manquants(close, att, TK)
    assert sorted(trous) == ["CCC.PA", "DDD.PA"]
    assert trous["CCC.PA"] == [pd.Timestamp("2026-11-30")]
    assert not calendrier.complet(close, att, TK, "2026-11-30")
    assert calendrier.complet(close, att, TK, "2026-11-26")


def test_echeance_en_seances_de_chaque_place(tmp_path):
    close = _cours()
    con = _base(tmp_path, ["2026-11-25"])
    att = calendrier.seances(close)
    # au 26/11, New York n'a pas encore atteint son échéance : tout le groupe attend
    assert journal.resolve(con, close.loc[:"2026-11-26"], WL, attendu=att.loc[:"2026-11-26"]) == 0
    assert journal.resolve(con, close, WL, attendu=att) == 4
    r = dict(con.execute("SELECT ticker, realized FROM predictions"))
    a, c = 104 / 102 - 1, 106 / 104 - 1  # AAA : 25 → 27/11 ; CCC.PA : 25 → 26/11
    assert abs(r["AAA"] - (a - (a + c) / 4)) < 1e-12


def test_place_fermee_le_jour_du_signal_non_notee(tmp_path):
    close = _cours()
    con = _base(tmp_path, ["2026-11-26"])
    assert journal.resolve(con, close, WL, attendu=calendrier.seances(close)) == 2
    etats = dict(con.execute("SELECT ticker, resolved FROM predictions"))
    assert etats == {"AAA": journal.EXCLU, "BBB": journal.EXCLU, "CCC.PA": 1, "DDD.PA": 1}


def test_aucune_note_sur_cours_reporte_puis_notation(tmp_path):
    close = _cours()
    trou = close.copy()
    trou.loc["2026-12-01", ["CCC.PA", "DDD.PA"]] = np.nan
    con = _base(tmp_path, ["2026-11-30"])
    assert journal.resolve(con, trou, WL, attendu=calendrier.seances(trou)) == 0
    assert journal.resolve(con, close, WL, attendu=calendrier.seances(close)) == 4


def test_renotation_unique_avec_copie(tmp_path):
    con = _base(tmp_path, ["2026-11-25"])
    con.execute("UPDATE predictions SET resolved=1, realized=0.5, hit=1")
    assert journal.renoter(con) == 4
    assert con.execute("SELECT COUNT(*) FROM predictions WHERE resolved=0").fetchone()[0] == 4
    assert con.execute("SELECT AVG(realized) FROM predictions_avant_v2").fetchone()[0] == 0.5
    assert journal.renoter(con) == 0


def test_point_de_comparaison_et_marge(tmp_path):
    con = _base(tmp_path, ["2026-11-25"])
    con.execute("UPDATE predictions SET resolved=1, hit=1, realized=CASE WHEN ticker='AAA' THEN 0.1 ELSE -0.1 END")
    assert journal.live_stats(con).naif.iloc[0] == 0.75
    assert journal.intervalle_par_jour([("a", 1), ("b", 0)]) is None
    lo, hi = journal.intervalle_par_jour([("a", 1), ("b", 0), ("c", 1), ("d", 0)])
    assert lo < 0.5 < hi


def test_frequence_moins_de_rotation_moins_de_frais():
    rng = np.random.default_rng(0)
    r = pd.DataFrame([{"date": d, "ticker": f"T{i}", "p": rng.random(), "m5": 0.0}
                      for d in pd.bdate_range("2020-01-01", periods=200) for i in range(20)])
    x = model.test_frequence(r, 5, cost_bps=10)
    assert [v["intervalle"] for v in x] == [5, 10, 20]
    assert x[0]["net"] < x[1]["net"] < x[2]["net"] < 0
