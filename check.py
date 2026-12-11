"""Surveille l'état de cols (TCS et Inforoute 74) et envoie une notification Pushover quand un état change.
L'e-mail ne part qu'en secours, si Pushover échoue, avec la raison de l'échec."""
import html
import json
import os
import re
import smtplib
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from email.message import EmailMessage
from zoneinfo import ZoneInfo

URL = "https://www.tcs.ch/fr/tools/inforoute-situation-trafic/cols-en-suisse.php"
# Données de la carte Inforoute 74 (Département de la Haute-Savoie), une URL par couche.
URL_74_COUCHE = "https://www.inforoute74.fr/mod_turbolead/mod/inforoute/index.php?action=367&layer="
URL_74 = URL_74_COUCHE + "layer-repere_cols"
# Couches d'événements où peut figurer la raison d'une fermeture (route barrée, déviation, danger...).
COUCHES_EVENEMENTS = ["layer-closed_road", "layer-deviation", "layer-repere_danger", "layer-repere_autre"]
# Clé dans etat.json : (nom affiché dans l'e-mail, source, nom cherché sur la source).
COLS = {
    "La Forclaz": ("Col de la Forclaz", "tcs", "La Forclaz"),
    "Col des Montets": ("Col des Montets", "inforoute74", "Col des MONTETS"),
}
STATE_FILE = "etat.json"
JOURS_FILE = "jours.txt"
JOURS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
WORKFLOW = ".github/workflows/surveillance.yml"
# Liens en bas de l'e-mail : (texte affiché, adresse). Ajoute ou modifie librement.
LIENS = [("Page des cols Suisse", URL), ("Inforoute 74", "https://www.inforoute74.fr/")]
# Objet des e-mails : modifie librement les phrases, mais garde {col} (remplacé par le nom du col).
MESSAGES = {"Fermé": "⛔ {col} vient de fermer", "Ouvert": "✅ {col} vient de rouvrir"}
ICONES = {"Fermé": "⛔", "Ouvert": "✅"}
COULEURS = {"Fermé": "#c62828", "Ouvert": "#2e7d32"}
# Pushover : 1 = haute priorité (sonne même pendant les heures de silence), 0 = normal.
PUSHOVER_PRIORITE = 1
# Jours sur "off" dans jours.txt : -1 = notification affichée, sans son ni vibration.
PUSHOVER_PRIORITE_OFF = -1
# La nuit (ligne "nuit:" de jours.txt), si le jour est sur "on" : 2 = urgence, sonne comme un réveil
# toutes les PUSHOVER_REPETE secondes (30 minimum) jusqu'à "J'ai vu", pendant PUSHOVER_DUREE secondes au plus (3 h max).
PUSHOVER_PRIORITE_NUIT = 2
PUSHOVER_REPETE = 30
PUSHOVER_DUREE = 10800


def telecharger(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    return urllib.request.urlopen(req, timeout=60).read().decode("utf-8", "replace")


def page_text():
    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", telecharger(URL), flags=re.S | re.I)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text)))


def etat(text, col):
    # Deux repères indépendants : la phrase "La Forclaz ouvert à tous les véhicules",
    # sinon le titre "La Forclaz, 1526 m" suivi du libellé Ouvert/Fermé de la carte.
    m = (re.search(re.escape(col) + r" (ouvert|fermé)\b", text, re.I)
         or re.search(re.escape(col) + r", \d+ m.{0,500}?\b(Ouvert|Fermé)\b", text, re.S))
    if not m:
        sys.exit(f"Col introuvable sur la page : {col}")  # le workflow échoue -> GitHub t'envoie un mail
    return m.group(1).capitalize()


def date_74(s):
    # "15/02/26  22:00" -> "15/02/2026 à 22h00" ; format inattendu = texte brut.
    try:
        return datetime.strptime(" ".join(s.split()), "%d/%m/%y %H:%M").strftime("%d/%m/%Y à %Hh%M")
    except (ValueError, AttributeError):
        return s


def etat_74(data, col):
    """Retourne (état, depuis) d'un col dans les données Inforoute 74."""
    for f in data["features"]:
        p = f["properties"]
        if col.lower() in p.get("titre", "").lower():
            code = p.get("code", "").lower()  # "C14" = ouvert, "c14_ferme" = fermé
            if code not in ("c14", "c14_ferme"):
                sys.exit(f"Code inconnu pour {col} sur Inforoute 74 : {p.get('code')}")
            return ("Fermé" if code == "c14_ferme" else "Ouvert"), date_74(p.get("date_evt_debut"))
    sys.exit(f"Col introuvable sur Inforoute 74 : {col}")


def raison_74(mot):
    """Texte des événements Inforoute 74 qui mentionnent `mot` (ex. raison d'une fermeture).
    Ne plante jamais : en cas de souci ou si rien n'est trouvé, retourne None et l'e-mail part sans."""
    textes = []
    for couche in COUCHES_EVENEMENTS:
        try:
            for f in json.loads(telecharger(URL_74_COUCHE + couche)).get("features", []):
                p = f.get("properties") or {}
                t = " – ".join(x for x in (p.get("titre"), p.get("description")) if isinstance(x, str) and x)
                if mot.lower() in t.lower():
                    t = re.sub(r"<br\s*/?>", " – ", html.unescape(t))
                    t = re.sub(r"<[^>]+>|-{3,}", " ", t)
                    textes.append(re.sub(r"(\s*–\s*)+", " – ", re.sub(r"\s+", " ", t)).strip(" –"))
        except Exception:  # couche absente, réseau, format changé... on ignore cette couche
            continue
    texte = " / ".join(dict.fromkeys(t for t in textes if t))  # sans doublons
    return (texte[:400] + "…" if len(texte) > 400 else texte) or None


def bilan(ancien, etats):
    """etats = {clé: (état, depuis)}.
    Retourne (nouvel état à enregistrer, objets des changements, [(nom affiché, état, détail, depuis)])."""
    nouveau, changes, items = {}, [], []
    for col, (e, depuis) in etats.items():
        avant = ancien.get(col)
        if isinstance(avant, dict):  # format d'une version précédente : {"etat": ..., "depuis": ...}
            avant = avant["etat"]
        change = avant is not None and avant != e
        nouveau[col] = e
        nom = COLS[col][0]
        if change:
            changes.append(MESSAGES[e].format(col=nom))
        verbe = "fermer" if e == "Fermé" else "rouvrir"
        items.append((nom, e, f"vient de {verbe} (était {avant.lower()})" if change else "", depuis))
    return nouveau, changes, items


def frequence(yml):
    # Lit le "15" de cron: "*/15 * * * *" dans surveillance.yml ; introuvable = None.
    m = re.search(r"cron:\s*[\"']?\*/(\d+)", yml)
    return m.group(1) if m else None


def sous_titre(e, detail, depuis, raison=None):
    return (([f"{e.lower()} depuis le {depuis}"] if depuis else []) + ([detail] if detail else [])
            + ([f"Raison : {raison}"] if raison else []))


def mail_html(items, pied, alerte=None):
    blocs = (f'<p style="font-size:16px;background:#fff3cd;border:1px solid #e0a800;padding:10px;margin:0 0 24px">'
             f'{html.escape(alerte)}</p>') if alerte else ""
    for nom, e, *reste in items:  # reste = détail, depuis, et éventuellement raison
        lignes = "<br>".join(html.escape(l) for l in sous_titre(e, *reste))  # texte venu du web : échappé
        blocs += (f'<p style="font-size:26px;font-weight:bold;margin:0">{nom}</p>'
                  f'<p style="font-size:40px;font-weight:bold;color:{COULEURS[e]};margin:4px 0">{ICONES[e]} {e.upper()}</p>'
                  f'<p style="font-size:18px;color:#555555;margin:0 0 24px">{lignes}</p>')
    return (f'<div style="font-family:Arial,sans-serif">{blocs}'
            f'<p style="font-size:14px;color:#777777">{"<br>".join(pied)}<br>'
            + "<br>".join(f'<a href="{url}">{nom}</a>' for nom, url in LIENS) + '</p></div>')


def envoyer_mail(sujet, texte, page):
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = sujet, os.environ["GMAIL_USER"], os.environ["MAIL_TO"]
    msg.set_content(texte)  # version texte, pour les messageries sans HTML
    msg.add_alternative(page, subtype="html")
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(os.environ["GMAIL_USER"], os.environ["GMAIL_APP_PASSWORD"])
        s.send_message(msg)


def jour_actif(contenu, jour, heure="00:00"):
    """Lit jours.txt. Ligne du jour : état de départ, puis éventuellement "HH:MM état" séparés par des virgules,
    ex. "lundi: on, 22:00 off" ou "samedi: off, 08h00 on, 20h00 off". False seulement si l'état à `heure` est off.
    Jour absent ou fichier absent = actif ; morceau illisible = ignoré."""
    for ligne in contenu.splitlines():
        nom, _, valeur = ligne.partition(":")
        if nom.strip().lower() != jour:
            continue
        morceaux = [m.strip().lower() for m in valeur.split(",")]
        etat_courant = morceaux[0] != "off"
        changements = []
        for m in morceaux[1:]:
            h = re.fullmatch(r"(\d{1,2})\s*[h:]\s*(\d{2})?\s+(on|off)", m)
            if h:
                changements.append((f"{int(h.group(1)):02d}:{h.group(2) or '00'}", h.group(3) != "off"))
        for debut, actif in sorted(changements):
            if heure >= debut:
                etat_courant = actif
        return etat_courant
    return True


def est_la_nuit(contenu, heure):
    """Ligne "nuit: 22:00 - 07:00" de jours.txt (aussi "22h - 7h"). Peut passer minuit. Ligne absente ou illisible = jamais la nuit."""
    for ligne in contenu.splitlines():
        nom, _, valeur = ligne.partition(":")
        if nom.strip().lower() != "nuit":
            continue
        h = re.findall(r"(\d{1,2})\s*[h:]\s*(\d{2})?", valeur)
        if len(h) != 2:
            return False
        debut, fin = (f"{int(a):02d}:{b or '00'}" for a, b in h)
        return debut <= heure < fin if debut <= fin else (heure >= debut or heure < fin)
    return False


def envoyer_pushover(titre, texte, priorite=PUSHOVER_PRIORITE):
    """Notification Pushover. Ne plante jamais. Retourne None si elle est partie, sinon la raison de l'échec (texte)."""
    token, user = os.environ.get("PUSHOVER_TOKEN"), os.environ.get("PUSHOVER_USER")
    if not (token and user):
        return "Pushover n'est pas configuré (secrets PUSHOVER_TOKEN / PUSHOVER_USER absents sur GitHub)."
    data = urllib.parse.urlencode({
        "token": token, "user": user, "title": titre[:250], "message": texte[:1024],
        "priority": priorite,
        **({"retry": PUSHOVER_REPETE, "expire": PUSHOVER_DUREE, "sound": "persistent"} if priorite == 2 else {}),
    }).encode()
    try:
        urllib.request.urlopen("https://api.pushover.net/1/messages.json", data, timeout=30)
        return None
    except urllib.error.HTTPError as e:  # Pushover a répondu mais refusé : il explique pourquoi dans "errors"
        try:
            detail = " ; ".join(json.loads(e.read()).get("errors", []))
        except Exception:
            detail = ""
        return f"Pushover a refusé la notification (code {e.code})" + (f" : {detail}" if detail else ".")
    except Exception as e:  # pas de réponse : réseau, délai dépassé, serveur en panne...
        return f"Pushover n'a pas pu être joint : {e}"


def forcer_test(etats, ancien, col, e):
    """Mode test : force `col` à l'état `e` et fait croire qu'il était dans l'état inverse, pour déclencher l'alerte."""
    if col not in COLS or e not in ICONES:
        sys.exit(f"Test impossible : col « {col} » ou état « {e} » inconnu")
    etats = {**etats, col: (e, etats[col][1])}
    return etats, {**ancien, col: "Ouvert" if e == "Fermé" else "Fermé"}


def main():
    sources = {"tcs": page_text(), "inforoute74": json.loads(telecharger(URL_74))}
    lire = {"tcs": lambda t, c: (etat(t, c), None), "inforoute74": etat_74}
    etats = {cle: lire[src](sources[src], cherche) for cle, (_, src, cherche) in COLS.items()}
    maintenant = datetime.now(ZoneInfo("Europe/Paris")).strftime("%d/%m/%Y à %Hh%M")
    ancien = json.load(open(STATE_FILE)) if os.path.exists(STATE_FILE) else {}
    test_col = os.environ.get("TEST_COL", "")
    test = test_col not in ("", "aucun")  # choisi dans "Run workflow" sur GitHub
    if test:
        etats, ancien = forcer_test(etats, ancien, test_col, os.environ.get("TEST_ETAT", ""))
    nouveau, changes, items = bilan(ancien, etats)
    print(etats)
    if changes:  # notification seulement si un col a changé d'état
        # Raison de fermeture : cherchée seulement pour un col Inforoute 74 fermé ("Col des MONTETS" -> "Montets").
        items = [it + (raison_74(cherche.split()[-1]) if src == "inforoute74" and it[1] == "Fermé" else None,)
                 for it, (_, src, cherche) in zip(items, COLS.values())]
        minutes = frequence(open(WORKFLOW).read()) if os.path.exists(WORKFLOW) else None
        pied = [f"Dernière actualisation : {maintenant}."]
        if minutes:  # ligne omise si le cron n'est pas au format "*/N"
            pied.append(f"Vérification automatique environ toutes les {minutes} minutes.")
        lignes = "\n".join(" – ".join([f"{it[0]} : {it[1].upper()}"] + sous_titre(*it[1:])) for it in items)
        sujet = ("🧪 TEST – " if test else "") + " / ".join(changes)
        # Pushover n'a qu'un seul champ lien : tous les liens vont dans le texte (cliquables dans l'appli).
        ici = datetime.now(ZoneInfo("Europe/Paris"))
        jour = JOURS[ici.weekday()]
        contenu = open(JOURS_FILE).read() if os.path.exists(JOURS_FILE) else ""
        heure = ici.strftime("%H:%M")
        if not jour_actif(contenu, jour, heure):  # le "off" l'emporte toujours, même la nuit
            priorite = PUSHOVER_PRIORITE_OFF
            print(f"{jour} sur off (jours.txt) : notification Pushover silencieuse")
        elif est_la_nuit(contenu, heure):
            priorite = PUSHOVER_PRIORITE_NUIT
            print("Nuit (jours.txt) : alarme Pushover d'urgence")
        else:
            priorite = PUSHOVER_PRIORITE
        erreur = envoyer_pushover(sujet, lignes + "\n\n" + pied[0] + "\n" + "\n".join(f"{nom} : {url}" for nom, url in LIENS),
                                  priorite)
        if erreur:  # e-mail de secours seulement si Pushover a échoué
            print(erreur)
            alerte = f"⚠️ Cet e-mail est envoyé parce que la notification Pushover a échoué. Raison : {erreur}"
            texte = alerte + "\n\n" + lignes + "\n\n" + "\n".join(pied + [f"{nom} : {url}" for nom, url in LIENS])
            envoyer_mail(sujet, texte, mail_html(items, pied, alerte))
    if not test:  # un test ne touche jamais etat.json : le vrai suivi continue normalement
        json.dump(nouveau, open(STATE_FILE, "w"), ensure_ascii=False)


if __name__ == "__main__":
    if sys.argv[1:] == ["test"]:
        t = "La Forclaz, 1526 m Martigny - Trient Fermé ... Col des Montets, 1461 m Ouvert"
        assert etat(t, "La Forclaz") == "Fermé" and etat(t, "Col des Montets") == "Ouvert"
        assert etat("Col des Montets fermé jusqu'à nouvel avis", "Col des Montets") == "Fermé"
        # extrait réel d'Inforoute 74 ; attention, il existe aussi un "Col de la FORCLAZ" en Haute-Savoie (Talloires)
        d74 = {"features": [
            {"properties": {"titre": "Col de la FORCLAZ - 1157m (RD42 Talloires-Montmin)", "code": "c14_ferme",
                            "date_evt_debut": "06/12/12  16:30"}},
            {"properties": {"titre": "Col des MONTETS - 1461m (RD1506 Chamonix / Vallorcine)", "code": "C14",
                            "date_evt_debut": "15/02/26  22:00"}}]}
        assert etat_74(d74, "Col des MONTETS") == ("Ouvert", "15/02/2026 à 22h00")
        assert date_74("bizarre") == "bizarre" and date_74(None) is None
        # anciens formats de etat.json, un col qui ferme, un qui ne bouge pas
        n, c, i = bilan({"La Forclaz": "Ouvert", "Col des Montets": {"etat": "Ouvert", "depuis": None}},
                        {"La Forclaz": ("Fermé", None), "Col des Montets": ("Ouvert", "15/02/2026 à 22h00")})
        assert c == ["⛔ Col de la Forclaz vient de fermer"]
        assert i == [("Col de la Forclaz", "Fermé", "vient de fermer (était ouvert)", None),
                     ("Col des Montets", "Ouvert", "", "15/02/2026 à 22h00")]
        assert n == {"La Forclaz": "Fermé", "Col des Montets": "Ouvert"}
        assert bilan(n, {"La Forclaz": ("Fermé", None), "Col des Montets": ("Ouvert", None)})[1] == []  # pas d'e-mail
        h = mail_html(i, ["Dernière actualisation : 09/12/2026 à 17h30"])
        assert "FERMÉ" in h and "ouvert depuis le 15/02/2026 à 22h00" in h
        # raison de fermeture : trouvée, nettoyée, et jamais d'erreur même si une couche plante
        vraie = telecharger
        couches = {URL_74_COUCHE + "layer-closed_road": json.dumps({"features": [
            {"properties": {"titre": "RD1506 - Col des Montets - Route barrée",
                            "description": "Risque d'avalanches<br />------<br />Passage par le tunnel réservé"}},
            {"properties": {"titre": "RD909 - Aravis", "description": None}}]})}
        def faux(u):
            if u not in couches:
                raise OSError("couche en panne")
            return couches[u]
        telecharger = faux
        r = raison_74("Montets")
        assert r == "RD1506 - Col des Montets - Route barrée – Risque d'avalanches – Passage par le tunnel réservé", r
        assert raison_74("Inexistant") is None
        telecharger = lambda u: "pas du json"
        assert raison_74("Montets") is None
        telecharger = vraie
        h = mail_html([("Col des Montets", "Fermé", "", None, "<b>avalanche</b>")], ["x"])
        assert "Raison : &lt;b&gt;avalanche&lt;/b&gt;" in h
        assert frequence('    - cron: "*/15 * * * *"   # toutes les 15 minutes') == "15"
        assert frequence("cron: '0 * * * *'") is None
        # Pushover : sans secrets, ne fait rien et ne plante pas ; avec de faux secrets hors ligne, ne plante pas non plus
        os.environ.pop("PUSHOVER_TOKEN", None); os.environ.pop("PUSHOVER_USER", None)
        assert "pas configuré" in envoyer_pushover("titre", "texte")
        os.environ["PUSHOVER_TOKEN"] = os.environ["PUSHOVER_USER"] = "faux"
        vrai_urlopen = urllib.request.urlopen
        def refus(*a, **k):
            raise urllib.error.HTTPError("u", 400, "Bad", {}, __import__("io").BytesIO(b'{"errors":["user key is invalid"]}'))
        urllib.request.urlopen = refus
        assert envoyer_pushover("t", "x") == "Pushover a refusé la notification (code 400) : user key is invalid"
        urllib.request.urlopen = lambda *a, **k: (_ for _ in ()).throw(TimeoutError("timed out"))
        assert envoyer_pushover("t", "x") == "Pushover n'a pas pu être joint : timed out"
        urllib.request.urlopen = lambda *a, **k: None
        assert envoyer_pushover("t", "x") is None
        urllib.request.urlopen = vrai_urlopen
        os.environ.pop("PUSHOVER_TOKEN"); os.environ.pop("PUSHOVER_USER")
        assert "Raison : &lt;x&gt;" in mail_html(i, ["p"], "Raison : <x>")
        assert jour_actif(open(JOURS_FILE).read(), "lundi")  # le vrai jours.txt se lit sans erreur
        j = "# commentaire\nLundi : OFF\nmardi: on\n"
        assert not jour_actif(j, "lundi") and jour_actif(j, "mardi") and jour_actif(j, "mercredi") and jour_actif("", "jeudi")
        j = "lundi: on, 22:00 off\nsamedi: off, 8h on, 20h00 off\ndimanche: on, bidon, 7:30 off"
        assert jour_actif(j, "lundi", "21:59") and not jour_actif(j, "lundi", "22:00")
        assert not jour_actif(j, "samedi", "07:59") and jour_actif(j, "samedi", "08:00") and not jour_actif(j, "samedi", "20:15")
        assert jour_actif(j, "dimanche", "07:29") and not jour_actif(j, "dimanche", "09:00")
        e, a = forcer_test({"La Forclaz": ("Ouvert", None), "Col des Montets": ("Ouvert", "x")},
                           {"La Forclaz": "Ouvert", "Col des Montets": "Ouvert"}, "Col des Montets", "Fermé")
        assert bilan(a, e)[1] == ["⛔ Col des Montets vient de fermer"] and e["Col des Montets"] == ("Fermé", "x")
        e, a = forcer_test({"La Forclaz": ("Fermé", None)}, {"La Forclaz": "Fermé"}, "La Forclaz", "Ouvert")
        assert bilan(a, e)[1] == ["✅ Col de la Forclaz vient de rouvrir"]
        n = "nuit: 22:00 - 07:00"
        assert est_la_nuit(n, "23:15") and est_la_nuit(n, "02:00") and est_la_nuit(n, "22:00")
        assert not est_la_nuit(n, "07:00") and not est_la_nuit(n, "12:00") and not est_la_nuit("", "23:00")
        assert est_la_nuit("Nuit : 1h - 5h30", "05:29") and not est_la_nuit("nuit: 1h - 5h30", "05:30")
        assert not est_la_nuit("nuit: bidon", "23:00")
        est_la_nuit(open(JOURS_FILE).read(), "23:00")  # le vrai jours.txt se lit sans erreur
        assert jour_actif("nuit: 22:00 - 07:00\nlundi: on", "lundi")  # la ligne nuit ne gêne pas les jours
        print("ok")
    else:
        main()
