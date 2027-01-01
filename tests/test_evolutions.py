import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import numpy as np
import pandas as pd

from radar import db, journal, pipeline


def _journal(tmp_path, n_dates):
    con = db.connect({"db_path": "r.db", "mode": "live"}, tmp_path)
    rng = np.random.default_rng(0)
    for d in pd.bdate_range("2026-01-05", periods=n_dates):
        for t in range(40):
            p = 0.47 + 0.06 * rng.random()
            up = rng.random() < p  # les hausses suivent p_raw : calibration à retrouver
            con.execute("INSERT INTO predictions(run_date,ticker,horizon,p_up,p_raw,kind,resolved,realized,hit) "
                        "VALUES (?,?,5,0.5,?,'live',1,?,1)", (d.strftime("%Y-%m-%d"), f"T{t}", p, 0.01 if up else -0.01))
    con.commit()
    return con


def test_calibration_inactive_avant_60_dates(tmp_path):
    f, nd = journal.calibration(_journal(tmp_path, 59), 5)
    assert f is None and nd == 59


def test_calibration_active_croissante_et_classement_inchange(tmp_path):
    f, nd = journal.calibration(_journal(tmp_path, 60), 5)
    assert f is not None and nd == 60
    p = np.linspace(0.47, 0.53, 200)
    q = f(p)
    assert np.all(np.diff(q) > 0)  # strictement croissante : aucun ex aequo, classement identique
    assert q.min() >= journal.CALIB_BORNES[0] and q.max() <= journal.CALIB_BORNES[1]


def test_series_gdelt_par_valeur_ecartees_si_collecte_arretee(tmp_path):
    con = db.connect({"db_path": "r.db", "mode": "live"}, tmp_path)
    for i in range(40):
        d = (pd.Timestamp("2026-09-01") + pd.Timedelta(days=i)).strftime("%Y-%m-%d")
        con.execute("INSERT INTO gdelt VALUES ('ticker','AAPL',?,10,0.1)", (d,))
        con.execute("INSERT INTO gdelt VALUES ('cat','militaire',?,10,0.1)", (d,))
    con.execute("INSERT INTO scores(id,date,source,title,cats,polarity,tickers,techs) "
                "VALUES ('gd-ticker-AAPL-2026-09-05','2026-09-05','GDELT','x','{}',0,'[]','[]')")
    con.commit()
    pipeline.gdelt_to_scores(con, {"gdelt": {"enabled": False}})
    ids = [r[0] for r in con.execute("SELECT id FROM scores")]
    assert not any(i.startswith("gd-ticker-") for i in ids) and any(i.startswith("gd-cat-") for i in ids)
    pipeline.gdelt_to_scores(con, {"gdelt": {"enabled": True}})
    assert any(r[0].startswith("gd-ticker-") for r in con.execute("SELECT id FROM scores"))


def test_rattrapage_interroge_yahoo_deux_fois(tmp_path, monkeypatch):
    from radar import collect
    monkeypatch.setattr(collect, "PAUSE_RETRY", 0)
    con = db.connect({"db_path": "r.db", "mode": "live"}, tmp_path)
    appels = []
    etat = {"n": 0}

    def trous(con_, tickers):
        return ({"AIR.PA": [pd.Timestamp("2026-12-31")]} if etat["n"] < 2 else {}), pd.DataFrame()

    def yahoo(manq, period=None, lot=None):
        etat["n"] += 1
        appels.append(etat["n"])
        return [("AIR.PA", "2026-12-31", 190.0, 1.0)] if etat["n"] == 2 else []  # absent au 1er essai, publié au 2e

    monkeypatch.setattr(collect, "_trous", trous)
    monkeypatch.setattr(collect, "_prices_yfinance", yahoo)
    assert collect.rattraper(con, ["AIR.PA"]) == 1 and appels == [1, 2]
