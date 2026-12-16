import json
import os
import random
import re
import sys
import time
from pathlib import Path

import requests

# ---------------- RÉGLAGES ----------------
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "mikel-annonces-8f3k29x")
INTERVALLE_MINUTES = 10

PRIX_MAX = 300
PRIX_MIN_CREDIBLE = 60
SCORE_MIN = 60
MAX_NOTIFS_PAR_PASSAGE = 10

RECHERCHES = [
    {"nom": "PC portable", "url": "https://www.leboncoin.fr/recherche?category=15&text=pc%20portable&sort=time&order=desc"},
    {"nom": "ThinkPad", "url": "https://www.leboncoin.fr/recherche?category=15&text=thinkpad&sort=time&order=desc"},
    {"nom": "Latitude / EliteBook", "url": "https://www.leboncoin.fr/recherche?category=15&text=latitude%20elitebook&sort=time&order=desc"},
]

MOTS_EXCLUS = [
    "hs", "pour pièces", "pour pieces", "pour piece", "à réparer", "a reparer",
    "cassé", "casse", "écran cassé", "ecran casse", "bloqué", "bloque",
    "mot de passe", "icloud", "bios verrouillé", "en panne", "ne s'allume pas",
    "whatsapp", "western union", "mandat",
]

FICHIER_VUES = Path(__file__).with_name("annonces_vues.json")

# ---------------- NOTATION ----------------
AVANT = r"(ssd|nvme|hdd|ram|ddr\d?|disque dur|disque|stockage|m\.2)\s*(?:de\s*|:\s*)?$"
APRES = r"^\s*(?:de\s+)?(ssd|nvme|hdd|ram|ddr\d?|disque|stockage|m\.2)"


def extraire_specs(texte):
    t = texte.lower()
    ram, stockage = 0, 0
    for m in re.finditer(r"(\d{1,4})\s*(go|gb|to|tb)\b", t):
        val, unite = int(m.group(1)), m.group(2)
        if unite in ("to", "tb"):
            stockage = max(stockage, val * 1000)
            continue
        avant = re.search(AVANT, t[: m.start()])
        apres = re.search(APRES, t[m.end():])
        mot = (avant or apres).group(1) if (avant or apres) else ""
        if mot in ("ram",) or mot.startswith("ddr"):
            ram = max(ram, val)
        elif mot:
            stockage = max(stockage, val)
        elif val <= 64:
            ram = max(ram, val)
        else:
            stockage = max(stockage, val)

    ssd = bool(re.search(r"\b(ssd|nvme|m\.2)\b", t)) or "macbook" in t

    gen = 0
    m = re.search(r"\bi[3579][\s-]*(\d{4,5})([a-z]\d?)?", t)
    if m:
        chiffres, suffixe = m.group(1), m.group(2) or ""
        if len(chiffres) == 5:
            gen = int(chiffres[:2])
        elif suffixe.startswith("g"):
            gen = 11
        else:
            gen = int(chiffres[0])
    else:
        m = re.search(r"(\d{1,2})\s*(?:e|ème|eme|è)?\s*g[ée]n", t)
        if m:
            gen = int(m.group(1))
        m = re.search(r"ryzen\s*[3579]\s*(\d)\d{3}", t)
        if m:
            gen = {2: 8, 3: 9, 4: 10, 5: 11, 6: 12, 7: 13}.get(int(m.group(1)), 0)
        if re.search(r"\bm[1-4]\b", t) and "macbook" in t:
            gen = 12

    famille = bool(re.search(r"\bi[579]\b|\bi[579]-|ryzen\s*[579]|\bm[1-4]\b", t))
    pro = bool(re.search(r"thinkpad|latitude|elitebook|probook|macbook|surface|zenbook|xps", t))
    garantie = bool(re.search(r"garantie|facture|boîte d'origine|boite d'origine|chargeur fourni|avec chargeur", t))
    return {"ram": ram, "stockage": stockage, "ssd": ssd, "gen": gen,
            "famille": famille, "pro": pro, "garantie": garantie}


def noter(annonce):
    prix = annonce["prix"]
    s = extraire_specs(annonce["titre"] + " " + annonce["texte"])
    points, raisons = 0.0, []

    points += 35 * max(0.0, 1 - prix / PRIX_MAX)

    if s["ram"] >= 16:
        points += 20; raisons.append(f"{s['ram']} Go de RAM")
    elif s["ram"] >= 8:
        points += 10; raisons.append(f"{s['ram']} Go de RAM")

    if s["ssd"]:
        points += 15; raisons.append("SSD")
        if s["stockage"] >= 256:
            points += 5; raisons.append(f"{s['stockage']} Go")

    if s["gen"] >= 10:
        points += 20; raisons.append(f"processeur {s['gen']}e gén.")
    elif s["gen"] >= 8:
        points += 15; raisons.append(f"processeur {s['gen']}e gén.")
    elif s["gen"] >= 6:
        points += 8; raisons.append(f"processeur {s['gen']}e gén.")

    if s["famille"]:
        points += 5
    if s["pro"]:
        points += 5; raisons.append("modèle pro")
    if s["garantie"]:
        points += 5; raisons.append("garantie/facture/chargeur")

    return min(100, round(points)), raisons


def est_retenue(annonce):
    prix = annonce["prix"]
    if prix is None or prix > PRIX_MAX or prix < PRIX_MIN_CREDIBLE:
        return False
    contenu = (annonce["titre"] + " " + annonce["texte"]).lower()
    return not any(re.search(r"(?<!\w)" + re.escape(mot) + r"(?!\w)", contenu) for mot in MOTS_EXCLUS)


# ---------------- LEBONCOIN + NOTIFS ----------------
def chercher(client, url):
    resultat = client.search(url=url, page=1, limit=35)
    return list(getattr(resultat, "ads", []))


def lire_annonce(ad):
    prix = getattr(ad, "price", None)
    if isinstance(prix, (list, tuple)):
        prix = prix[0] if prix else None
    return {
        "id": str(getattr(ad, "id", "")),
        "titre": str(getattr(ad, "subject", "") or ""),
        "texte": str(getattr(ad, "body", "") or ""),
        "prix": float(prix) if prix is not None else None,
        "url": str(getattr(ad, "url", "") or ""),
    }


def notifier(annonce, note, raisons):
    requests.post(
        "https://ntfy.sh/",
        json={
            "topic": NTFY_TOPIC,
            "title": f"{note}/100 · {annonce['prix']:.0f} €",
            "message": annonce["titre"] + ("\n" + ", ".join(raisons) if raisons else ""),
            "click": annonce["url"],
            "priority": 4 if note >= 80 else 3,
            "tags": ["star"] if note >= 80 else ["computer"],
        },
        timeout=15,
    )


# ---------------- BOUCLE PRINCIPALE ----------------
def charger_vues():
    try:
        return set(json.loads(FICHIER_VUES.read_text(encoding="utf-8")))
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def sauver_vues(vues):
    FICHIER_VUES.write_text(json.dumps(sorted(vues)[-5000:]), encoding="utf-8")


def passage(client, vues, premier_lancement):
    candidates = []
    for recherche in RECHERCHES:
        try:
            annonces = chercher(client, recherche["url"])
        except Exception as erreur:
            print(f"[{recherche['nom']}] erreur : {erreur}")
            continue

        nouvelles = 0
        for ad in annonces:
            annonce = lire_annonce(ad)
            if not annonce["id"] or annonce["id"] in vues:
                continue
            vues.add(annonce["id"])
            nouvelles += 1
            if premier_lancement or not est_retenue(annonce):
                continue
            note, raisons = noter(annonce)
            if note >= SCORE_MIN:
                candidates.append((note, annonce, raisons))
        print(f"[{recherche['nom']}] {len(annonces)} annonces lues, {nouvelles} nouvelles")
        time.sleep(random.uniform(3, 8))

    candidates.sort(key=lambda c: c[0], reverse=True)
    for note, annonce, raisons in candidates[:MAX_NOTIFS_PAR_PASSAGE]:
        notifier(annonce, note, raisons)
        print(f"  -> notifiée : {annonce['titre']} ({annonce['prix']:.0f} €, {note}/100)")
    sauver_vues(vues)


def main():
    import lbc

    client = lbc.Client()
    vues = charger_vues()
    premier_lancement = vues is None
    if premier_lancement:
        vues = set()
        print("Premier lancement : je mémorise les annonces actuelles sans notifier.")

    if "--une-fois" in sys.argv:
        passage(client, vues, premier_lancement)
        return

    while True:
        passage(client, vues, premier_lancement)
        premier_lancement = False
        time.sleep(max(INTERVALLE_MINUTES * 60 + random.uniform(-60, 60), 300))


if __name__ == "__main__":
    main()
