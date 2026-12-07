"""Briefs courts (quotidien et hebdomadaire) en texte, prêts à insérer dans un email.

Chaque bloc quotidien distingue trois choses, à ne pas mélanger : « Constat » (ce qui est
observé, précédé du détail chiffré), « Appréciation » (jugement, perspective, regard sur la
fiabilité et la performance du modèle) et « Fonctionnement » (comment lire, sans jugement). Le bilan hebdomadaire
commenté (brief_weekly.md) est joint à l'envoi du lundi matin.
"""
import json
import math
import pathlib
import statistics

HIST_FILE = "brief_hist.json"
HIST_KEEP = 30
DECISIONS_FILE = "decisions.csv"
_GRP = {"actualites": "actualités", "marches": "marchés"}


def _p(x):
    return "?" if x is None or x != x else f"{x * 100:.0f} %"


def _n(x, d=1):
    """Nombre à la française (virgule décimale)."""
    return f"{x:.{d}f}".replace(".", ",")


def _sn(x, d=1):
    return ("+" if x >= 0 else "") + _n(x, d)


def _ord(k):
    return "1re" if k == 1 else f"{k}e"


# ---------- historique des classements (pour montrer les évolutions) ----------

def _load_hist(out):
    try:
        return json.loads((out / HIST_FILE).read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_hist(out, hist, rep):
    snap = {"p5": {x["ticker"]: round(x["p5"], 5) for x in rep.get("all_p5", [])}}
    vix = next((m for m in rep.get("marches", []) if m["label"] == "VIX"), None)
    if vix:
        snap["vix"] = round(vix["niveau"], 2)
    hist[rep["as_of"]] = snap
    hist = {k: hist[k] for k in sorted(hist)[-HIST_KEEP:]}
    try:
        (out / HIST_FILE).write_text(json.dumps(hist, ensure_ascii=False, indent=0), encoding="utf-8")
    except Exception:
        pass
    return hist


def _ranks(p5):
    order = sorted(p5, key=lambda t: -p5[t])
    return {t: i + 1 for i, t in enumerate(order)}


def _prev(hist, as_of, days_back=1):
    """Instantané de la séance précédente (days_back=1) ou d'environ une semaine avant (5)."""
    keys = [k for k in sorted(hist) if k < as_of]
    if not keys:
        return None, None
    k = keys[-days_back] if len(keys) >= days_back else keys[0]
    return k, hist[k]


# ---------- blocs ----------

def _bloc(titre, faits, constat, avis, mode=None):
    """Assemble un bloc : détail chiffré, constat, appréciation, fonctionnement."""
    L = [titre] + faits + [f"  Constat : {constat}", f"  Appréciation : {avis}"]
    return L + ([f"  Fonctionnement : {mode}"] if mode else [])


def _confiance(rep):
    """Jugement court sur le crédit à accorder au modèle à ce jour."""
    fr = rep.get("fraiche") or {}
    requis = fr.get("requis", 20)
    if fr.get("dates", 0) < requis or fr.get("t") is None:
        return "La fiabilité du modèle n'est pas encore démontrée en conditions réelles."
    if fr["t"] >= 2 and fr["ic"] > 0:
        return "La période fraîche montre un avantage du modèle, qui reste modeste valeur par valeur."
    return "La période fraîche ne montre pas d'avantage du modèle."

def _risque_txt(rep, t):
    r = (rep.get("risque") or {}).get(t)
    if not r:
        return ""
    return (f" ; profil {r['profil']} (volatilité {_n(r['vol'] * 100, 0)} % par an, bêta {_n(r['beta'], 1)}, "
            f"pire baisse sur un an {_n(r['dd'] * 100, 0)} %)")


def _bloc_profils(rep):
    pr = rep.get("profils")
    titre = "2. Par profil de risque"
    if not pr:
        return [titre, "  Indisponible lors de ce passage."]
    noms = {"prudent": "Prudent (peu agité)", "équilibré": "Équilibré", "dynamique": "Dynamique (très agité)"}
    L = [titre]
    for p in ("prudent", "équilibré", "dynamique"):
        g = pr.get(p) or {}
        if not g.get("top"):
            continue
        L.append(f"  {noms[p]}, {g['n']} valeurs, volatilité de {_n(g['vol_min'] * 100, 0)} à {_n(g['vol_max'] * 100, 0)} % par an : "
                 + " ; ".join(f"{x['name']} ({_ord(x['rang'])}, {_n(x['p5'] * 100)} %, bêta {_n(x['beta'], 1)})" for x in g["top"]))
    mode = ("les valeurs sont réparties en trois tiers selon leur agitation sur un an (volatilité : ampleur habituelle "
             "des variations, en % par an). Le bêta mesure la sensibilité au marché : 1 = suit le marché, 1,5 = amplifie ses "
             "mouvements de moitié, 0,5 = les amortit, négatif = évolue souvent à contre-courant. Une valeur dynamique peut gagner ou perdre beaucoup plus qu'une valeur prudente, "
             "dans les deux sens.")
    tops = {p: (pr.get(p) or {}).get("top") or [] for p in pr}
    meilleur = max(tops, key=lambda p: tops[p][0]["p5"] if tops[p] else 0)
    constat = f"les signaux les plus marqués se trouvent dans le profil {meilleur}."
    avis = ("cela ne désigne pas un potentiel supérieur : les valeurs agitées produisent souvent des écarts plus grands. "
            if meilleur == "dynamique" else "les écarts restent faibles, aucune catégorie de risque n'est à privilégier. ")
    avis += "Le risque se mesure bien, le potentiel beaucoup moins. " + _confiance(rep)
    return _bloc(titre, L[1:], constat, avis, mode)


def _bloc_valeurs(rep, main, hist):
    allp = rep.get("all_p5") or []
    p5 = {x["ticker"]: x["p5"] for x in allp}
    n = len(p5)
    ranks = _ranks(p5) if p5 else {}
    mu = statistics.mean(p5.values()) if p5 else 0.5
    sd = statistics.pstdev(p5.values()) if len(p5) > 1 else 0.0
    _, prev = _prev(hist, rep["as_of"])
    prev_ranks = _ranks(prev["p5"]) if prev and prev.get("p5") else {}

    perimes = set(rep.get("cours_perimes") or [])
    lignes, forces = [], []
    if perimes:
        lignes.append(f"  ⚠ Cours du jour manquant pour {len(perimes)} valeurs : leur rang repose sur un ancien cours, "
                      "il n'entre pas dans les notes.")
    for x in rep["watch"][:3]:
        p = x["p"][main]
        z = (p - mu) / sd if sd > 0 else 0.0
        force = "net" if abs(z) >= 2 else "modéré" if abs(z) >= 1 else "faible"
        sens = "favorable" if p > 0.5 else "défavorable" if p < 0.5 else "neutre"
        forces.append((force, sens))
        r = ranks.get(x["ticker"])
        rang = f"{_ord(r)} sur {n}" if r else "rang inconnu"
        ev = ""
        if r and x["ticker"] in prev_ranks:
            d = prev_ranks[x["ticker"]] - r
            ev = (f", hier {_ord(prev_ranks[x['ticker']])}" + (" (stable)" if d == 0 else f" ({'gagne' if d > 0 else 'perd'} {abs(d)} place{'s' if abs(d) > 1 else ''})"))
        lignes.append(f"  {x['name']} ({x['sector']}) : {rang}{ev} ; signal {force}, {sens} "
                      f"({_n(p * 100)} %, soit {_sn((p - 0.5) * 100)} pt par rapport à pile ou face) ; thème d'actualité dominant : {x['driver']}"
                      + _risque_txt(rep, x["ticker"])
                      + (" ; ⚠ cours du jour manquant" if x["ticker"] in perimes else ""))

    ecart_max = max((abs(x["p5"] - 0.5) for x in allp), default=0) * 100
    mode = (f"chaque jour, les {n} valeurs suivies sont classées selon leur chance de faire mieux que leur secteur "
             f"sur {main} séances. 50 % équivaut à pile ou face. Les écarts à 50 % sont petits par construction : "
             f"le rang et la force du signal sont plus parlants que le pourcentage brut. Signal « net » : la valeur se détache "
             f"nettement des autres (haut ou bas du classement) ; « faible » : elle reste dans le peloton. "
             f"Ces trois valeurs sont retenues pour l'attention qu'elles suscitent (actualité, volumes, résultats proches), "
             f"pas parce qu'elles sont en tête.")
    nets = [f for f in forces if f[0] == "net"]
    if not forces:
        constat, avis = "aucune valeur signalée.", "rien à juger aujourd'hui."
    elif nets:
        fav = sum(1 for f in nets if f[1] == "favorable")
        constat = (f"{len(nets)} signa{'ux' if len(nets) > 1 else 'l'} net{'s' if len(nets) > 1 else ''} "
                   f"({fav} favorable{'s' if fav > 1 else ''}, {len(nets) - fav} défavorable{'s' if len(nets) - fav > 1 else ''}).")
        avis = "pistes de veille à recouper avec l'actualité, l'avantage statistique restant mince valeur par valeur."
    else:
        constat = "signaux faibles à modérés, aucune valeur ne se détache vraiment."
        avis = "journée sans conviction : le classement n'apporte pas d'argument fort sur ces valeurs."
    if forces:
        if all(f[1] == "défavorable" for f in forces):
            avis += " Des signaux tous défavorables invitent plutôt à la prudence."
        avis += " " + _confiance(rep)
    constat += f" Écart maximal à 50 % dans l'ensemble du classement : {_n(ecart_max)} pt."
    return _bloc("1. Valeurs à surveiller", lignes, constat, avis, mode)


def _bloc_techno(rep):
    t = next((x for x in rep["techs"] if x["status"] in ("émergente", "en hausse")), None)
    if t:
        constat = f"{t['tech']} ({t['status']}, {t['m7']} mentions sur 7 jours)."
        avis = (f"thème à suivre ; valeurs liées : {', '.join(t.get('related', [])[:5]) or 'non précisées'}. "
                "Une hausse des mentions ne garantit aucun effet sur les cours.")
    elif rep.get("calib_days"):
        constat = f"calibrage en cours, encore {rep['calib_days']} jours de bourse."
        avis = ("rubrique pas encore exploitable : l'historique est trop court pour distinguer une vraie montée "
                "d'un bruit passager. Premier avis possible à la fin du calibrage.")
    else:
        constat = "aucune hausse notable."
        avis = "pas de thème technologique à suivre en particulier cette semaine."
    mode = ("le radar compte les mentions de chaque technologie (IA, semi-conducteurs, quantique...) dans la presse "
            "et compare les 7 derniers jours à l'habitude.")
    return _bloc("3. Technologie à veiller", [], constat, avis, mode)


def _invalidation(rg):
    """Ce qui rendrait la lecture du jour caduque : prochain seuil de régime et état du frein."""
    seuils = {"calme": "VIX au-dessus de 20 (passage en tension)",
              "tension": "VIX au-dessus de 30 ou S&P 500 en baisse de 5 % sur 5 séances (passage en stress)",
              "stress": "VIX au-dessus de 40 ou S&P 500 en baisse de 10 % sur 5 séances (passage en krach)",
              "krach": "retour du VIX sous 30 (sortie du krach)"}
    t = seuils.get(rg.get("niveau"))
    if not t:
        return ""
    if not rg.get("frein"):
        t += " ou d'activation du frein anti-krach"
    return "la lecture du jour est à revoir en cas de " + t + "."


def _bloc_alerte(rep):
    hs = [x for x in rep["heat"] if x["ratio"] is not None]
    h = max(hs, key=lambda x: x["ratio"]) if hs else None
    ev = rep["events"][0] if rep["events"] else None
    lignes = []
    if rep.get("alertes_marche"):
        lignes.append("  Marchés : " + " ; ".join(rep["alertes_marche"]))
    asie = [m for m in rep.get("marches", []) if m.get("asie")]
    if asie:
        lignes.append("  Asie (dernière séance close) : " + " ; ".join(f"{m['label']} {_sn(m['chg1'] * 100)} % le {m['date']}" for m in asie))
    eur = [m for m in rep.get("marches", []) if m.get("europe")]
    if eur:
        lignes.append("  Europe (dernière séance close) : " + " ; ".join(f"{m['label']} {_sn(m['chg1'] * 100)} % le {m['date']}" for m in eur))
    veur = rep.get("europe") or []
    if veur:
        lignes.append("  Valeurs européennes les mieux classées : " + " ; ".join(f"{x['name']} ({_ord(x['rang'])})" for x in veur[:5]))
        fortes = sorted((x for x in veur if x.get("ret20") is not None), key=lambda x: -x["ret20"])[:5]
        if fortes:
            lignes.append("  Valeurs européennes les plus fortes sur 20 séances : "
                          + " ; ".join(f"{x['name']} {_sn(x['ret20'] * 100)} %" for x in fortes))
    lignes.append("  Actualité : " + (f"{h['cat']} à ×{_n(h['ratio'])} la normale" if h and h["ratio"] >= 2 else
                                       f"aucune pression inhabituelle (thème le plus actif : {h['cat']}, ×{_n(h['ratio'])} la normale)" if h else
                                       "en calibrage (historique d'actualités insuffisant)"))
    if ev:
        lignes.append(f"  Événement marquant : {ev['title']} ({ev['source']})")
    if rep.get("agenda"):
        lignes.append("  À venir : " + " ; ".join(f"{a['label']} le {a['date']}" for a in rep["agenda"][:4]))
    if rep.get("macro_agenda"):
        lignes.append("  Macro à venir (heure de Paris) : " + " ; ".join(
            f"{a['label']} le {a['date']}" + (f" à {a['heure']}" if a.get("heure") else "") + f" (impact {a['impact']})"
            for a in rep["macro_agenda"][:5]))
    rg = rep.get("regime") or {}
    if rg.get("niveau"):
        lignes.append(f"  Régime de marché : {rg['niveau']} (" + " ; ".join(rg["raisons"]) + ")")
        inv = _invalidation(rg)
        if inv:
            lignes.append("  Invalidation : " + inv)
        lignes.append("  Frein anti-krach du momentum : " + (f"actif, {rg['frein_raison']}" if rg.get("frein") else "inactif"))
    vix = next((m for m in rep.get("marches", []) if m["label"] == "VIX"), None)
    mode = ("le VIX mesure la nervosité attendue sur la bourse américaine (sous 15 : calme ; 15 à 20 : normal ; "
             "20 à 30 : tension ; au-delà de 30 : stress). La pression d'actualité compare le volume d'articles par thème à sa moyenne : "
             "×1 = habituel, ×2 ou plus = inhabituel."
             + (" Les bourses asiatiques (Tokyo, Hong Kong, Shanghai) ferment avant l'ouverture de l'Europe : une forte variation"
                " y donne souvent le ton de la séance européenne ; alerte au-delà de 3 % sur une séance ou de 10 % de baisse sur 20 séances."
                if asie else "")
             + (" Régime de marché : calme (VIX sous 20), tension (20 à 30), stress (30 ou plus, ou S&P 500 en baisse de 5 % en 5 séances), "
                "krach (40 ou plus, ou baisse de 10 % en 5 séances). Le frein anti-krach s'active après un marché baissier agité : "
                "les rebonds qui suivent sont historiquement défavorables aux stratégies de tendance."
                if rg.get("niveau") else ""))
    tension = []
    if vix:
        v = vix["niveau"]
        tension.append("climat de marché " + ("calme" if v < 15 else "normal" if v < 20 else "tendu" if v < 30 else "en stress")
                       + f" (VIX {_n(v)})")
    if h:
        tension.append("actualité " + ("chargée" if h["ratio"] >= 2 else "dans la norme"))
    if rep.get("agenda"):
        tension.append(f"{len(rep['agenda'])} rendez-vous de résultats proche{'s' if len(rep['agenda']) > 1 else ''}")
    constat = (", ".join(tension) + ".") if tension else "rien de notable."
    niv = rg.get("niveau") or ("tension" if vix and vix["niveau"] >= 20 else None)
    avis = {"tension": "contexte plus agité : les mouvements de court terme sont plus amples et les signaux du modèle moins lisibles.",
            "stress": "climat de stress : mouvements amples et corrélés, les signaux de court terme sont à lire avec prudence.",
            "krach": "climat de krach : les classements de court terme perdent l'essentiel de leur sens, l'observation prime."
            }.get(niv, "pas d'alerte particulière à court terme." if niv else "contexte non évalué.")
    if rep.get("agenda"):
        avis += " Les résultats attendus peuvent déplacer les titres concernés bien au-delà de ce que le classement anticipe."
    hist = _hist_regime(rep.get("eval") or {}, niv)
    if hist:
        avis += " " + hist
    if rg.get("frein"):
        avis += " Frein actif : la règle « radar avec frein » du portefeuille fictif ne penche plus vers les valeurs en forte tendance."
    return _bloc("4. Alerte marchés et actualité", lignes, constat, avis, mode)


def _hist_regime(evl, niv):
    """Phrase sur la fiabilité historique du classement dans le régime donné."""
    x = ((evl.get("regimes") or {}).get("regimes") or {}).get(niv) if niv else None
    if not x or "ic" not in x:
        return ""
    ic, t = x["ic"], x["t"]
    qual = ("avantage net" if t == t and t >= 2 and ic > 0 else "léger avantage, non significatif" if ic > 0 else "aucun avantage")
    return f"Historiquement, dans ce climat, le classement montre : {qual}."


def _ligne_regimes(evl):
    rg = evl.get("regimes") or {}
    parts = [f"{k} {_sn(x['ic'], 3)} ({x['dates']} dates)" for k, x in (rg.get("regimes") or {}).items() if "ic" in x]
    eps = [f"{k} {_sn(x['ic'], 3)}" for k, x in (rg.get("episodes") or {}).items() if "ic" in x]
    if not parts:
        return []
    out = ["  Selon le climat de marché (IC hors échantillon) : " + " ; ".join(parts)
           + ((" ; épisodes de stress : " + " ; ".join(eps)) if eps else "")]
    fr = rg.get("frein") or {}
    if fr.get("periodes"):
        out.append(f"  Frein anti-krach, effet passé ({fr['periodes']} périodes de 5 séances où il aurait été actif) : "
                   f"radar {_sn(fr['radar'] * 100, 2)} % contre {_sn(fr['neutre'] * 100, 2)} % avec frein, par période, avant frais ; "
                   f"le frein fait mieux {fr['gagnees']} fois sur {fr['periodes']}")
    return out


def main_int(main):
    return int(main)


def _suivi_marge(sv):
    """Point de comparaison et marge d'incertitude du suivi des valeurs signalées."""
    b, x = sv.get("beat_ic"), sv.get("excess_ic")
    if not b or not x:
        return " ; hasard : 50 %, trop peu de jours pour une marge d'incertitude"
    return (f" ; hasard : 50 %. Marge d'incertitude à 90 % : {_p(b[0])} à {_p(b[1])} (écart moyen de {_sn(x[0] * 100, 2)} "
            f"à {_sn(x[1] * 100, 2)} %), {'compatible avec le hasard' if b[0] <= 0.5 <= b[1] else 'distincte du hasard'}")


def _bloc_fiabilite(rep, main, evl):
    rs = evl.get("reserve") or {}
    fr = rep.get("fraiche") or {}
    grp = " + ".join(["prix"] + [_GRP.get(g, g) for g in evl["groupes"]])
    ic, t, net = rs.get("ic", float("nan")), rs.get("t", float("nan")), rs.get("net", float("nan"))
    requis = fr.get("requis", 20)
    attendu = fr.get("complet_attendu")
    complet = f", {requis} dates vers le {attendu}" if attendu else ""
    if fr.get("dates"):
        l0 = (f"  Période fraîche depuis le {fr['debut']} (mesure de référence) : IC {_sn(fr['ic'], 3)}"
              + (f" (t = {_n(fr['t'])})" if fr.get("t") is not None else "") + f" sur {fr['dates']} date{'s' if fr['dates'] > 1 else ''}, "
              f"{_p(fr['justes'])} de prévisions justes"
              + (f" (réponse unique : {_p(fr['naif'])})" if fr.get("naif") is not None else "")
              + (f" ; {fr['dates']} sur {requis}{complet}" if fr["dates"] < requis else ""))
    else:
        premier = fr.get("premier_attendu")
        l0 = (f"  Période fraîche depuis le {fr.get('debut', '?')} (mesure de référence) : 0 date sur {requis}, "
              + (f"premier résultat attendu après la séance du {premier}" if premier else f"premiers résultats après {main} séances")
              + complet)
    quand = (f" ; calculé le {evl['date']}, prochain recalcul à partir du {evl['prochain_recalcul']}"
             if evl.get("date") and evl.get("prochain_recalcul") else "")
    attente = (f" (fixe tant que moins de {rep['shrink_requis']} périodes indépendantes en direct : "
               f"{rep['shrink_periodes']} à ce jour)"
               if rep.get("shrink_requis") and rep.get("shrink_periodes", 0) < rep["shrink_requis"] else "")
    naif = next((j.get("naif") for j in rep.get("journal", []) if j["horizon"] == main_int(main) and j["kind"] == "live"), None)
    lignes = [l0,
              f"  Historique, test réservé depuis le {evl['reserve_debut']} (ne sert plus aux réglages) : IC {_sn(ic, 3)} (t = {_n(t)}) ; "
              f"les 20 % les mieux classées font {_sn(net * 100, 2)} % par {main} jours de mieux que la moyenne, frais déduits{quand}",
              f"  Variables retenues : {grp} ; coefficient de confiance {_n(rep['shrink'], 2)}{attente} ; {rep['n_resolved']} prévisions résolues"
              + (f", {_p(rep['live_hit'])} justes" if rep.get("live_hit") is not None else "")
              + (f" (point de comparaison, toujours la même réponse : {_p(naif)})" if naif is not None else "")]
    lignes += _ligne_regimes(evl)
    sv = rep.get("suivi") or {}
    if sv.get("n"):
        lignes.append(f"  Valeurs signalées : {_p(sv['beat'])} ont battu le marché à {main} jours (écart moyen {_sn(sv['excess'] * 100, 2)} %, "
                      f"{sv['n']} cas sur {sv['jours']} jour{'s' if sv['jours'] > 1 else ''})" + _suivi_marge(sv))
    else:
        lignes.append("  Suivi des valeurs signalées démarré, premier bilan après 5 séances")
    mode = ("l'IC (coefficient d'information) mesure si le classement prévu ressemble au classement réellement observé. "
             "0 = hasard ; 0,02 à 0,05 = niveau courant chez les professionnels quand il est confirmé. "
             "Le t indique si ce résultat peut être dû à la chance : au-dessus de 2, c'est peu probable. "
             "La « période fraîche » ne contient que des prévisions faites avant les faits, après le dernier réglage du modèle : "
             "c'est la mesure de référence. Le test réservé, consulté souvent, est affiché pour mémoire.")
    nb = fr.get("dates", 0)
    constat = f"période fraîche : {nb} date{'s' if nb > 1 else ''} sur {requis}"
    constat += (f" ; test historique : IC {_sn(ic, 3)} (t = {_n(t)})." if not (math.isnan(t) or math.isnan(ic))
                else " ; test historique indisponible.")
    if nb >= requis and fr.get("t") is not None:
        avis = ("avantage confirmé sur la période fraîche." if fr["t"] >= 2 and fr["ic"] > 0 else
                "pas d'avantage démontré sur la période fraîche : les signaux restent des pistes de veille.")
    elif math.isnan(t) or math.isnan(ic):
        avis = "aucune conclusion possible sur le modèle."
    else:
        avis = "modèle non éprouvé en conditions réelles. " + (
            "L'historique montre un avantage faible mais significatif, à confirmer." if t >= 2 and net > 0 else
            "L'historique montre un léger avantage net de frais, mais trop incertain pour écarter le hasard."
            if net > 0 else "L'historique ne montre pas d'avantage net de frais.")
    j = next((j for j in rep.get("journal", []) if j["horizon"] == main_int(main) and j["kind"] == "live"), None)
    if j and j.get("hit") is not None and j.get("naif") is not None:
        avis += (f" En direct à {main} jours, le modèle "
                 + ("fait mieux" if j["hit"] > j["naif"] else "ne fait pas mieux")
                 + f" que la réponse unique ({_p(j['hit'])} contre {_p(j['naif'])}).")
    if sv.get("n") and sv.get("jours", 0) < 60:
        avis += f" Le suivi des valeurs signalées ({sv['jours']} jour{'s' if sv['jours'] > 1 else ''}) est trop court pour conclure."
    if nb < requis and attendu:
        avis += f" Prochaine échéance : {requis} dates de période fraîche vers le {attendu}."
    return _bloc("5. Fiabilité du modèle", lignes, constat, avis, mode)


_REF = {"moyenne": "moyenne de l'univers"}


def _perf_line(pf):
    st, rf = pf["strats"], pf["refs"]
    parts = [f"radar {_sn(st['radar']['perf'] * 100, 2)} %", f"momentum {_sn(st['momentum']['perf'] * 100, 2)} %"]
    parts += [f"{_REF.get(k, k)} {_sn(v * 100, 2)} %" for k, v in rf.items() if not k.startswith("moyenne_")]
    return " ; ".join(parts)


def _bloc_portefeuille(rep):
    pf = rep.get("portefeuille")
    titre = "6. Portefeuille fictif (sans argent réel)"
    if not pf or "strats" not in pf:
        pourquoi = ("  Cours incomplets : le suivi démarre au premier passage avec des cours complets." if rep.get("cours_perimes")
                    else "  Indisponible lors de ce passage.")
        return _bloc(titre, [], pourquoi.strip(), "aucun jugement possible aujourd'hui sur la performance.")
    R, M = pf["strats"]["radar"], pf["strats"]["momentum"]
    moy = pf["refs"].get("moyenne", 0.0)
    ecart = (R["perf"] - moy) * 100
    ecart_m = (R["perf"] - M["perf"]) * 100
    attente = ([f"  ⚠ Cours incomplets au {pf['en_attente']} : suivi suspendu, chiffres arrêtés à la dernière date complète"]
               if pf.get("en_attente") else [])
    lignes = attente + [f"  Règle : {pf['regle']}",
              f"  Depuis le {pf['debut']} ({pf['seances']} séance{'s' if pf['seances'] > 1 else ''}) : {_perf_line(pf)}",
              f"  Radar : pire baisse {_n(R['pire_baisse'] * 100, 2)} %, frais payés {_n(R['frais'] * 100, 2)} % ; "
              f"{R['n_lignes']} lignes, dont {', '.join(R['lignes'])} ; prochaine revue dans {pf['prochaine_revue']} séance"
              f"{'s' if pf['prochaine_revue'] > 1 else ''}"]
    F = pf["strats"].get("radar_frein")
    if F and F.get("n_lignes"):
        lignes.append(f"  Radar avec frein anti-krach (depuis le {F['debut']}) : {_sn(F['perf'] * 100, 2)} % ; frein "
                      + ("actif à la dernière revue, portefeuille neutre en tendance" if F.get("frein") else "inactif, identique au radar"))
    pp = [(p, pf["strats"].get(f"radar_{p}")) for p in ("prudent", "équilibré", "dynamique")]
    if all(x for _, x in pp):
        lignes.append("  Par profil, radar contre moyenne du profil : " + " ; ".join(
            f"{p} {_sn(x['perf'] * 100, 2)} % contre {_sn(x['ref'] * 100, 2)} %" for p, x in pp))
    mode = ("deux règles sont appliquées sans argent réel, avec les mêmes frais. « Radar » suit le classement du modèle ; "
             "« momentum » achète simplement ce qui a le plus monté sur 12 mois. Elle sert de point de comparaison au radar. Les indices réels (S&P 500, Stoxx 600) montrent ce qu'aurait rapporté un simple "
             "fonds indiciel. Par profil, la même règle est appliquée dans chaque tiers de risque et jugée contre la "
             "moyenne de ce tiers. « Radar avec frein » répartit ses lignes entre les cinq tranches de tendance quand le frein est actif, "
             "pour mesurer l'effet de ce garde-fou.")
    n = pf["seances"]
    constat = (f"le radar est {'en avance' if ecart > 0 else 'en retard'} de {_n(abs(ecart), 2)} pt sur la moyenne "
               f"et {'en avance' if ecart_m > 0 else 'en retard'} de {_n(abs(ecart_m), 2)} pt sur le momentum "
               f"({n} séance{'s' if n > 1 else ''}).")
    if n == 0:
        constat, avis = "portefeuilles constitués lors de ce passage.", "aucun jugement possible avant les premières séances."
    elif n < 60:
        avis = (f"trop tôt pour juger la performance : ces écarts peuvent relever du hasard. Premier avis possible dans "
                f"{60 - n} séances au moins.")
    elif ecart > 0 and ecart_m > 0:
        avis = (f"résultat encourageant ({R['gagnees']} périodes gagnées sur {R['periodes']}), à confirmer dans la durée.")
    else:
        avis = (f"pas d'intérêt démontré à suivre les signaux du radar ({R['gagnees']} périodes gagnées sur {R['periodes']}).")
    return _bloc(titre, lignes, constat, avis, mode)


def _bloc_etat(rep):
    anomalies = ([f"cours figés depuis {rep['stale_days']} jours"] if rep.get("stale_days", 0) > 4 else []) + rep.get("errors", [])
    plus = f" (+{len(anomalies) - 3} autres, voir data/status.json)" if len(anomalies) > 3 else ""
    constat = ("anomalies : " + " ; ".join(anomalies[:3]) + plus + ".") if anomalies else "toutes les sources ont répondu."
    mineures = ("faute d'historique", "contrôle croisé", "secteurs des valeurs sorties")
    graves = [a for a in anomalies if not any(m in a for m in mineures)]
    avis = ("données incomplètes, l'ensemble du brief est à lire avec réserve." if graves
            else "écarts mineurs, sans effet notable sur la fiabilité du brief." if anomalies
            else "rien dans la collecte n'affaiblit le brief.")
    return _bloc("7. État de la collecte", [], constat, avis)


# ---------- bilan hebdomadaire commenté ----------

def _hebdo(rep, main, evl, hist, tag):
    sec = rep["sectors"]
    rs = evl.get("reserve") or {}
    L = [f"BILAN DE LA SEMAINE au {rep['as_of']}{tag}", ""]

    # Secteurs
    L += ["A. Secteurs",
          "  Porteurs : " + ", ".join(f"{s['sector']} ({s['driver']})" for s in sec[:3]),
          "  Sous pression : " + ", ".join(f"{s['sector']} ({s['driver']})" for s in sec[-2:]),
          "  En clair : le score de chaque secteur combine sa performance sur 20 séances et la tonalité de l'actualité qui le concerne ; "
          "entre parenthèses, le thème d'actualité qui pèse le plus.",
          "  Appréciation : " + (f"écart marqué entre {sec[0]['sector']} (en tête) et {sec[-1]['sector']} (en queue), "
                                 f"le thème « {sec[0]['driver']} » structure la semaine." if sec else "données sectorielles indisponibles."), ""]

    # Évolution des classements sur la semaine
    k, old = _prev(hist, rep["as_of"], 5)
    p5 = {x["ticker"]: x["p5"] for x in rep.get("all_p5", [])}
    names = {x["ticker"]: x["name"] for x in rep.get("all_p5", [])}
    L.append("B. Mouvements du classement sur la semaine")
    if old and old.get("p5") and p5:
        r_now, r_old = _ranks(p5), _ranks(old["p5"])
        mv = sorted(((r_old[t] - r_now[t], t) for t in r_now if t in r_old), reverse=True)
        L.append(f"  Comparaison avec le {k}. Plus fortes progressions : "
                 + ", ".join(f"{names.get(t, t)} ({_ord(r_old[t])} → {_ord(r_now[t])})" for d, t in mv[:3] if d > 0))
        L.append("  Plus forts reculs : " + ", ".join(f"{names.get(t, t)} ({_ord(r_old[t])} → {_ord(r_now[t])})" for d, t in mv[::-1][:3] if d < 0))
        stab = sum(1 for d, _ in mv if abs(d) <= 10) / max(len(mv), 1)
        L.append(f"  Appréciation : {_p(stab)} des valeurs ont bougé de 10 places ou moins ; "
                 + ("classement stable, les signaux de la semaine se confirment." if stab >= 0.6 else
                    "classement très mouvant, les signaux de court terme sont à prendre avec recul."))
    else:
        L.append("  Historique en cours de constitution : les comparaisons d'une semaine sur l'autre apparaîtront dès que 5 séances seront enregistrées.")
    L.append("")

    # Journal
    jr = rep["journal"]
    L += ["C. Journal des prédictions",
          "  Taux de réussite : " + ("; ".join(f"{j['horizon']} j ({'en direct' if j['kind'] == 'live' else 'rejeu'}) {_p(j['hit'])} sur {j['n']}"
                                              + (f" contre {_p(j['naif'])} en répondant toujours pareil" if j.get("naif") is not None else "") for j in jr) or "journal vide"),
          "  En clair : part des prévisions dont le sens s'est révélé juste. « En direct » = prévisions faites avant les faits ; "
          "« rejeu » = prévisions recalculées sur le passé récent pour enrichir l'échantillon."]
    ecart = lambda j: j["hit"] - j.get("naif", 0.5)
    best = max(jr, key=ecart) if jr else None
    L.append("  Appréciation : " + (f"meilleur résultat à {best['horizon']} j ({_p(best['hit'])}) ; "
                                    + ("au-dessus de la réponse unique, écart à confirmer dans la durée."
                                       if ecart(best) > 0.02 else "aucun horizon ne fait nettement mieux que la réponse unique.")
                                    if best else "pas encore de résultats."))
    L.append("")

    # Marchés
    m = rep.get("marches", [])
    L += ["D. Marchés sur 20 séances",
          "  " + (", ".join(f"{x['label']} {_n(x['niveau'], 2)} ({_sn(x['chg20'], 2)} pt)" if x["points"] else
                             f"{x['label']} {_n(x['niveau'], 2)} ({_sn(x['chg20'] * 100)} %)" for x in m) or "indisponibles"),
          "  En clair : VIX = nervosité ; taux 10 ans = coût de l'argent à long terme ; pétrole, or, dollar = thermomètres de l'économie mondiale ; "
          "Nikkei, Hang Seng, Shanghai = santé des bourses asiatiques."]
    vix = next((x for x in m if x["label"] == "VIX"), None)
    _, old_v = _prev(hist, rep["as_of"], 5)
    tend = ""
    if vix and old_v and old_v.get("vix"):
        dv = vix["niveau"] - old_v["vix"]
        tend = f" Sur la semaine, le VIX {'monte' if dv > 0.5 else 'baisse' if dv < -0.5 else 'est stable'} ({_sn(dv)} pt)."
    L.append("  Appréciation : " + (("contexte tendu, " if vix and vix["niveau"] >= 20 else "contexte serein, ") if vix else "")
             + "les mouvements de plus de 10 % sur 20 séances signalent les marchés à surveiller." + tend)
    L.append("")

    # Fiabilité
    L += ["E. Fiabilité et construction du modèle",
          "  Variables testées (IC en développement) : " + ", ".join(
              f"{_GRP.get(x['groupe'], x['groupe'])} {_sn(x['ic'], 3)}{'' if x['garde'] else ' (écartée)'}" if x.get("ic") is not None else f"{_GRP.get(x['groupe'], x['groupe'])} (aucune donnée)"
              for x in evl["trace"]),
          f"  Test réservé : IC {_sn(rs.get('ic', float('nan')), 3)}, t = {_n(rs.get('t', float('nan')))}, "
          f"net de frais {_sn(rs.get('net', float('nan')) * 100, 2)} % par {main} j, ratio d'information net {_n(rs.get('ir_net', float('nan')), 2)}",
          f"  Règle de maintien (garder tant que dans les 50 % premières) : net de frais {_sn(rs.get('net_maintien', float('nan')) * 100, 2)} % par {main} j, "
          f"rotation {_p(rs.get('rotation_maintien', float('nan')))} contre {_p(rs.get('rotation', float('nan')))} sans maintien",
          *(["  Essai de revues moins fréquentes (développement seul, aucune règle changée) : " + " ; ".join(
              f"toutes les {x['intervalle']} séances {_sn(x['net'] * 100, 2)} % net par {main} j (ratio {_n(x['ir_net'], 2)})"
              for x in evl["frequence"])] if evl.get("frequence") else []),
          f"  Liens événement × secteur validés : {rep['n_sig']} significatifs sur {rep['n_tests']} testés",
          "  En clair : une famille de variables n'est gardée que si elle améliore réellement la prévision. "
          "Le ratio d'information rapporte le gain à sa régularité : au-dessus de 0,5, le résultat est plutôt régulier."]
    irn = rs.get("ir_net", float("nan"))
    L.append("  Appréciation : " + (("modèle sobre (seuls les prix sont retenus), " if not evl["groupes"] else "") + "résultat régulier hors échantillon ; "
                                    if not math.isnan(irn) and irn >= 0.5 else "résultat hors échantillon encore irrégulier ; ")
             + ("aucun lien actualité × secteur n'est encore prouvé." if not rep["n_sig"] else f"{rep['n_sig']} liens actualité × secteur confirmés."))
    L.append("")
    pf = rep.get("portefeuille")
    L.append("F. Portefeuille fictif")
    if pf and "strats" in pf:
        R, M = pf["strats"]["radar"], pf["strats"]["momentum"]
        for nom, S in (("Radar", R), ("Momentum", M)):
            if S.get("semaine"):
                sm = S["semaine"]
                L.append(f"  {nom} sur 5 séances : {_sn(sm['pf'] * 100, 2)} %, moyenne de l'univers {_sn(sm['moy'] * 100, 2)} %")
        L.append(f"  Depuis le {pf['debut']} : {_perf_line(pf)}")
        pp = [(p, pf["strats"].get(f"radar_{p}")) for p in ("prudent", "équilibré", "dynamique")]
        if all(x for _, x in pp):
            L.append("  Par profil (radar contre moyenne du profil, périodes gagnées) : " + " ; ".join(
                f"{p} {_sn(x['perf'] * 100, 2)} % contre {_sn(x['ref'] * 100, 2)} %, {x['gagnees']} sur {x['periodes']}" for p, x in pp))
        L.append(f"  Périodes de 5 séances gagnées contre la moyenne : radar {R['gagnees']} sur {R['periodes']}, "
                 f"momentum {M['gagnees']} sur {M['periodes']} ; frais payés : radar {_n(R['frais'] * 100, 2)} %, "
                 f"momentum {_n(M['frais'] * 100, 2)} %")
        L.append("  En clair : une période est « gagnée » quand la règle fait mieux que la moyenne entre deux revues. "
                 "Une règle sans valeur en gagne environ une sur deux.")
        n = R["periodes"]
        L.append("  Appréciation : " + ("historique encore trop court, aucune conclusion possible." if n < 4 else
                                        "le radar gagne nettement plus souvent qu'à pile ou face et devance le momentum."
                                        if R["gagnees"] / n >= 0.6 and R["perf"] > M["perf"] else
                                        "résultats proches du hasard ou inférieurs au momentum : la règle n'a pas encore fait ses preuves."))
    else:
        L.append("  Indisponible lors de ce passage.")
    L.append("")
    return L


def _piste(rep, x, rang, n, agenda):
    r = (rep.get("risque") or {}).get(x["ticker"]) or {}
    txt = f"{x['name']} ({_ord(rang)} sur {n}, {_n(x['p5'] * 100)} %"
    if r:
        txt += f", profil {r['profil']}, volatilité {_n(r['vol'] * 100, 0)} % par an, pire baisse sur un an {_n(r['dd'] * 100, 0)} %"
    txt += ")"
    if any(x["name"] in a["label"] for a in agenda):
        txt += " ; résultats proches, écart de cours possible dans les deux sens"
    return txt


def _bloc_pistes(rep):
    """Rubrique 9 : options du jour à examiner (renforcer, alléger, attendre), avec arguments pour et contre.
    Aucune recommandation : le modèle n'a pas d'avantage démontré, le choix et la taille de position restent personnels."""
    titre = "9. Pistes du jour à examiner (options, pas des recommandations)"
    p5 = rep.get("all_p5") or []
    if len(p5) < 10:
        return _bloc(titre, [], "classement indisponible.", "aucune piste proposée ce jour.")
    n = len(p5)
    ag = rep.get("agenda") or []
    haut = [_piste(rep, x, i + 1, n, ag) for i, x in enumerate(p5[:3])]
    bas = [_piste(rep, x, n - 2 + i, n, ag) for i, x in enumerate(p5[-3:])]
    pr = rep.get("profils") or {}
    prud = [f"{x['name']} ({_ord(x['rang'])}, bêta {_n(x['beta'], 1)})" for x in (pr.get("prudent") or {}).get("top", [])[:2]]
    rg = rep.get("regime") or {}
    ecart = max(abs(x["p5"] - 0.5) for x in p5) * 100
    faible = ecart < 2 or rg.get("niveau") in ("stress", "krach")
    faits = ["  Option A, renforcer ou entrer sur une valeur bien classée : " + " ; ".join(haut),
             "  Option B, alléger ou ne pas acheter une valeur mal classée (si elle est déjà détenue) : " + " ; ".join(bas)]
    if prud:
        faits.append("  Option C, rester sur des valeurs peu agitées bien classées : " + " ; ".join(prud))
    faits.append("  Option D, attendre, ne rien changer" + (" : option à considérer en priorité aujourd'hui" if faible else "")
                 + " ; l'inaction a un coût nul en frais (10 pb par sens pour le radar).")
    constat = f"écart maximal à 50 % de {_n(ecart)} pt sur {n} valeurs" + (f", régime {rg['niveau']}" if rg.get("niveau") else "") + "."
    avis = ("arguments pour : classement du jour et profil de risque connus. Arguments contre : avantage statistique mince. "
            + _confiance(rep).strip() + " Un rang élevé n'est pas un objectif de cours. "
            + ("Signal faible aujourd'hui : l'option D est la plus cohérente avec les données. " if faible else "")
            + "Avant toute décision : part de la ligne dans le portefeuille, perte maximale acceptée, horizon, fiscalité et frais réels.")
    return _bloc(titre, faits, constat, avis,
                 "les options A et B reprennent le haut et le bas du classement à 5 séances ; C reprend le tiers prudent ; D rappelle que ne rien faire est un choix. "
                 "Ce contenu ne constitue pas un conseil en investissement.")


def _reperes(rep):
    """Ligne de repères en tête de brief : régime, frein, écart maximal, premier rendez-vous macro."""
    rg = rep.get("regime") or {}
    parts = []
    if rg.get("niveau"):
        vix = rg.get("vix")
        parts.append(f"régime {rg['niveau']}" + (f" (VIX {_n(vix)})" if vix is not None and vix == vix else ""))
        parts.append("frein anti-krach " + ("actif" if rg.get("frein") else "inactif"))
    p5 = [x["p5"] for x in rep.get("all_p5", [])]
    if p5:
        parts.append(f"écart maximal à 50 % : {_n(max(abs(x - 0.5) for x in p5) * 100)} pt")
    if rep.get("macro_agenda"):
        a = rep["macro_agenda"][0]
        parts.append(f"prochain rendez-vous macro : {a['label']} le {a['date']}" + (f" à {a['heure']}" if a.get("heure") else ""))
    return ("Repères : " + " ; ".join(parts) + ".") if parts else ""


def _bloc_decisions(rep, hist, out):
    """Rubrique 8 : décisions personnelles de data/decisions.csv (date;ticker;sens;resultat_pct;plan_respecte;motifs)
    confrontées au classement du radar ce jour-là. Fichier saisi à la main ; absent ou vide : une ligne d'information."""
    titre = "8. Mes décisions contre le radar"
    try:
        lignes = (out / DECISIONS_FILE).read_text(encoding="utf-8").strip().splitlines()
    except Exception:
        lignes = []
    rows = []
    for l in lignes[1:]:
        c = [x.strip() for x in l.split(";")]
        if len(c) >= 3 and c[0] and c[1]:
            rows.append(c + [""] * (5 - len(c)))
    if not rows:
        return _bloc(titre, [], "aucune décision saisie.",
                     f"rubrique en attente : à alimenter dans data/{DECISIONS_FILE} (colonnes date;ticker;sens;resultat_pct;plan_respecte;motifs).")
    res = []
    for c in rows:
        try:
            res.append(float(c[3].replace(",", ".").replace("%", "")))
        except ValueError:
            pass
    ren = [c for c in rows if c[4]]
    oui = sum(1 for c in ren if c[4].lower() in ("oui", "o", "1", "vrai"))
    accord = []
    for d, t, sens, *_ in rows:
        snap = hist.get(d)
        if not snap or t not in snap.get("p5", {}):
            continue
        sl = sens.lower()
        if sl not in ("achat", "renfort", "vente", "allègement"):
            continue  # attente ou sens inconnu : pas de comparaison avec le classement
        accord.append((_ranks(snap["p5"])[t] <= len(snap["p5"]) / 2) == (sl in ("achat", "renfort")))
    faits = [f"  {len(rows)} décision{'s' if len(rows) > 1 else ''} saisie{'s' if len(rows) > 1 else ''}" + (f", résultat moyen {_sn(sum(res) / len(res), 2)} %" if res else "")
             + (f", plan respecté {oui} sur {len(ren)}" if ren else "")]
    if accord:
        faits.append(f"  Décisions dans le sens du classement du radar (achat dans la moitié haute, vente dans la moitié basse) : {sum(accord)} sur {len(accord)}")
    avis = ("échantillon trop court pour conclure." if len(rows) < 20 else
            "à rapprocher des résultats : une discipline respectée compte autant que le sens du signal.")
    return _bloc(titre, faits, f"{len(rows)} décision{'s' if len(rows) > 1 else ''} suivie{'s' if len(rows) > 1 else ''}.", avis,
                 "chaque ligne du fichier est comparée au classement du radar à la date de la décision (30 séances d'historique conservées).")


def generate(rep, out_dir):
    out = pathlib.Path(out_dir)
    demo = rep["mode"] == "demo"
    main = str(rep["main_horizon"])
    evl = rep["eval"]
    tag = " (DÉMO, données synthétiques)" if demo else ""
    hist = _save_hist(out, _load_hist(out), rep)

    daily = [f"Radar bourse, cours au {rep['as_of']}, généré le {rep.get('generated_utc', '')} UTC{tag}", ""]
    rp = _reperes(rep)
    if rp:
        daily += [rp, ""]
    for bloc in (_bloc_valeurs(rep, main, hist), _bloc_profils(rep), _bloc_techno(rep), _bloc_alerte(rep),
                 _bloc_fiabilite(rep, main, evl), _bloc_portefeuille(rep), _bloc_etat(rep), _bloc_decisions(rep, hist, out), _bloc_pistes(rep)):
        daily += bloc + [""]
    weekly = _hebdo(rep, main, evl, hist, tag)
    daily.append("Veille informative, pas un conseil en investissement.")
    weekly.append("Veille informative, pas un conseil en investissement.")

    (out / "brief.md").write_text("\n".join(daily) + "\n", encoding="utf-8")
    (out / "brief_weekly.md").write_text("\n".join(weekly) + "\n", encoding="utf-8")
    return daily
