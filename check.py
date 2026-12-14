"""Surveille l'état de cols (TCS et Inforoute 74) et envoie une notification Pushover quand un état change.
L'e-mail ne part qu'en secours, si Pushover échoue, avec la raison de l'échec."""
import html
import json
import os
import re
import smtplib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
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
# Bouton de la notification Pushover (texte, adresse) : il n'est pas répété dans le texte de la notification.
METEO = ("Météo col", "https://www.meteoblue.com/fr/meteo/semaine/montets%2C-col-des_france_2992639")
LIENS = [("Page des cols Suisse", URL), ("Inforoute 74", "https://www.inforoute74.fr/"), METEO]
# Objet des e-mails : modifie librement les phrases, mais garde {col} (remplacé par le nom du col).
MESSAGES = {"Fermé": "⛔ {col} vient de fermer", "Ouvert": "✅ {col} vient de rouvrir"}
ICONES = {"Fermé": "⛔", "Ouvert": "✅"}
COULEURS = {"Fermé": "#c62828", "Ouvert": "#2e7d32"}
# Pushover : 1 = haute priorité (sonne même pendant les heures de silence), 0 = normal.
PUSHOVER_PRIORITE = 1
# Jours sur "off" dans jours.txt : -1 = notification affichée, sans son ni vibration.
PUSHOVER_PRIORITE_OFF = -1
# La nuit (ligne "nuit:" de jours.txt), si le jour a une alarme ("alarme 07:00" dans sa ligne) : 2 = urgence, sonne comme un réveil
# toutes les PUSHOVER_REPETE secondes (30 minimum) jusqu'à "J'ai vu", pendant PUSHOVER_DUREE secondes au plus (3 h max).
PUSHOVER_PRIORITE_NUIT = 2
PUSHOVER_REPETE = 30
PUSHOVER_DUREE = 10800
# Alarme à heure fixe ("alarme 07:00" dans la ligne du jour de jours.txt) : le passage qui tombe dans cette durée (secondes) avant l'heure
# attend sur place pour sonner pile à l'heure, en revérifiant les cols toutes les VERIF secondes.
# 5 h : un seul passage GitHub dans les 5 h avant l'alarme suffit (GitHub coupe un passage au bout de 6 h).
ATTENTE_MAX = 18000
VERIF = 900

# Image jointe à la notification (maquettes B3/B4) : un petit paysage par col.
# Col qui n'a pas changé = pastille FERMÉ/OUVERT ; col qui vient de changer = bandeau + barrière qui bouge.
POLICE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "polices", "Roboto.ttf")
INFOS_COLS = {"Col de la Forclaz": "1526 m · Suisse", "Col des Montets": "1461 m · France"}  # par nom affiché
JOURS_COURTS = ["Lun.", "Mar.", "Mer.", "Jeu.", "Ven.", "Sam.", "Dim."]
MOIS_COURTS = ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."]
TEINTES = {
    "Fermé": {"fond": "#2a1519", "montagne": "#46242b", "colline": "#5c2d36", "neige": "#f0dfe2", "route": "#e6c8cd",
              "texte": "#e8cfd3", "vif": "#ff6b6b", "sombre": "#2a0b0b", "fleche": "#ffb3b3", "etiquette": "#ff8a8a",
              "crete": [(0, 96), (60, 78), (110, 88), (170, 54), (230, 80), (290, 66), (354, 88)],
              "neiges": [[(160, 61), (170, 54), (180, 62), (174, 60), (170, 64), (165, 60)]],
              "colline_pts": [(0, 112), (90, 94), (177, 76), (260, 94), (354, 106)],
              "route_pts": [((0, 124), (60, 116), (120, 100), (177, 80)), ((177, 80), (230, 96), (300, 110), (354, 120))]},
    "Ouvert": {"fond": "#0e2420", "montagne": "#1d4536", "colline": "#27594a", "neige": "#e3f1ea", "route": "#cfe8dc",
               "texte": "#cfe6dc", "vif": "#5fd99a", "sombre": "#06261a", "fleche": "#a8f0c8", "etiquette": "#7ff0b3",
               "crete": [(0, 94), (54, 74), (104, 86), (176, 56), (236, 80), (298, 66), (354, 84)],
               "neiges": [[(166, 63), (176, 56), (186, 64), (180, 62), (176, 66), (171, 62)],
                          [(46, 80), (54, 74), (62, 79), (58, 78), (54, 81)]],
               "colline_pts": [(0, 112), (92, 92), (178, 78), (262, 92), (354, 104)],
               "route_pts": [((0, 124), (60, 116), (120, 100), (178, 82)), ((178, 82), (232, 96), (300, 110), (354, 120))]},
}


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


def heure_alarme(contenu, ici):
    """La nuit, lit "alarme 07:02" (aussi "alarme 7h02") dans la ligne du jour où cette nuit se termine,
    ex. "lundi: on, 20:00 off, alarme 07:00" = alarme du lundi matin (nuit de dimanche à lundi).
    Retourne (date et heure de l'alarme si elle est encore à venir cette nuit, sinon None ; True si ce jour a une alarme).
    Jour sans alarme, ou pas la nuit : (None, False), la nuit reste silencieuse."""
    lignes = {}
    for ligne in contenu.splitlines():
        nom, _, valeur = ligne.partition(":")
        lignes[nom.strip().lower()] = valeur
    nuit = re.findall(r"(\d{1,2})\s*[h:]\s*(\d{2})?", lignes.get("nuit", ""))
    if len(nuit) != 2 or not est_la_nuit(contenu, ici.strftime("%H:%M")):
        return None, False
    dans = lambda h, m: (int(h) * 60 + int(m or 0) - ici.hour * 60 - ici.minute) % 1440  # minutes d'ici là
    fin = dans(*nuit[1])
    jour = JOURS[(ici + timedelta(minutes=fin)).weekday()]
    alarme = [a for m in lignes.get(jour, "").split(",")
              for a in re.findall(r"^alarme\s*:?\s*(\d{1,2})\s*[h:]\s*(\d{2})?$", m.strip().lower())]
    if not alarme:
        return None, False
    if dans(*alarme[0]) >= fin:  # l'heure de l'alarme est déjà passée cette nuit
        return None, True
    return (ici + timedelta(minutes=dans(*alarme[0]))).replace(second=0, microsecond=0), True


def suivre_alarme(alarme, items, heure_a, ici):
    """alarme = alarme en attente dans etat.json, {"heure": date ISO, "cols": [noms]} ou None.
    Un col qui ferme avant l'heure de l'alarme entre dans l'attente ; un col qui rouvre en sort.
    Retourne (alarme à garder ou None, cols pour lesquels sonner maintenant)."""
    fermes = {it[0] for it in items if it[1] == "Fermé"}
    cols = [c for c in (alarme or {}).get("cols", []) if c in fermes]
    heure = (alarme or {}).get("heure")
    nouvelles = [it[0] for it in items if it[2] and it[1] == "Fermé"]
    if nouvelles and heure_a:
        cols, heure = sorted(set(cols) | set(nouvelles)), heure_a.isoformat()
    if not cols:
        return None, []
    if datetime.fromisoformat(heure) <= ici:
        return None, cols
    return {"heure": heure, "cols": cols}, []


def courbe(points, n=60):
    """Points le long d'une courbe de Bézier (2 à 4 points de contrôle)."""
    def pt(t, ps):
        while len(ps) > 1:
            ps = [(a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t) for a, b in zip(ps, ps[1:])]
        return ps[0]
    return [pt(i / n, list(points)) for i in range(n + 1)]


def pointilles(d, pts, plein, vide, **style):
    """Trace une ligne en pointillés le long de `pts`."""
    reste, trace = plein, True
    for a, b in zip(pts, pts[1:]):
        lg = ((b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2) ** 0.5
        pos = 0
        while lg - pos > 1e-9:
            pas = min(reste, lg - pos)
            if trace:
                f0, f1 = pos / lg, (pos + pas) / lg
                d.line([(a[0] + (b[0] - a[0]) * f0, a[1] + (b[1] - a[1]) * f0),
                        (a[0] + (b[0] - a[0]) * f1, a[1] + (b[1] - a[1]) * f1)], **style)
            pos += pas
            reste -= pas
            if reste <= 1e-9:
                trace = not trace
                reste = plein if trace else vide


def image_cols(items, quand):
    """Image PNG (maquettes B3/B4) : un paysage par col, bandeau « VIENT DE … » sur ceux qui viennent de changer.
    items = [(nom affiché, état, détail, depuis, ...)] ; détail non vide = le col vient de changer.
    Ne plante jamais : retourne None si Pillow manque ou en cas de souci (la notification part alors en texte)."""
    try:
        from PIL import Image, ImageDraw, ImageFont
        S = 4  # dessin 4 fois plus grand puis réduit de moitié : traits lisses, image finale 708 px de large
        polices = {}

        def police(taille, graisse):
            if (taille, graisse) not in polices:
                try:
                    f = ImageFont.truetype(POLICE, taille * S)
                    f.set_variation_by_axes([graisse, 100])  # axes de Roboto : graisse, largeur
                except Exception:  # police absente : DejaVu (présente sur GitHub), sinon police de Pillow
                    try:
                        f = ImageFont.truetype("DejaVuSans-Bold.ttf" if graisse >= 600 else "DejaVuSans.ttf", taille * S)
                    except Exception:
                        f = ImageFont.load_default(taille * S)
                polices[taille, graisse] = f
            return polices[taille, graisse]

        P = lambda pts: [(x * S, y * S) for x, y in pts]
        hauteur = 48 + sum(2 + (30 if it[2] else 0) + 132 for it in items)
        img = Image.new("RGB", (354 * S, hauteur * S), "#0f1b2a")
        d = ImageDraw.Draw(img, "RGBA")
        d.text((16 * S, 24 * S), "ÉTAT DES COLS", font=police(13, 500), fill="#9dbde0", anchor="lm")
        date = f"{JOURS_COURTS[quand.weekday()]} {quand.day} {MOIS_COURTS[quand.month - 1]} · {quand:%Hh%M}"
        d.text((338 * S, 24 * S), date, font=police(17, 700), fill="#ffffff", anchor="rm")
        y = 48
        for nom, e, detail, depuis, *_ in items:
            t, change = TEINTES[e], bool(detail)
            y += 2
            if change:  # bandeau : flèche vers le bas = vient de fermer, vers le haut = vient d'ouvrir
                d.rectangle(P([(0, y), (354, y + 30)]), fill=t["vif"])
                d.ellipse(P([(12, y + 6), (30, y + 24)]), fill=t["sombre"])
                sens = 1 if e == "Fermé" else -1
                d.line(P([(21, y + 15 - 4 * sens), (21, y + 15 + 4 * sens)]), fill=t["vif"], width=2 * S)
                d.line(P([(17.5, y + 15 + 0.5 * sens), (21, y + 15 + 4 * sens), (24.5, y + 15 + 0.5 * sens)]),
                       fill=t["vif"], width=2 * S, joint="curve")
                d.text((38 * S, (y + 15) * S), "VIENT DE FERMER" if e == "Fermé" else "VIENT D'OUVRIR",
                       font=police(14, 700), fill=t["sombre"], anchor="lm")
                d.text((342 * S, (y + 15) * S), f"{quand:%Hh%M}", font=police(14, 700), fill=t["sombre"], anchor="rm")
                y += 30
            # paysage
            decale = lambda pts: [(x, y + v) for x, v in pts]
            d.rectangle(P([(0, y), (354, y + 132)]), fill=t["fond"])
            d.polygon(P(decale(t["crete"]) + [(354, y + 132), (0, y + 132)]), fill=t["montagne"])
            for neige in t["neiges"]:
                d.polygon(P(decale(neige)), fill=t["neige"])
            d.polygon(P(decale(t["colline_pts"]) + [(354, y + 132), (0, y + 132)]), fill=t["colline"])
            for seg in t["route_pts"]:
                pointilles(d, P(courbe(decale(seg))), 6 * S, 5 * S, fill=t["route"], width=int(2.5 * S))
            if e == "Fermé":  # barrière baissée sur la route
                for x in (161, 190):
                    d.rectangle(P([(x, y + 64), (x + 3, y + 82)]), fill="#e6e6e6")
                d.rectangle(P([(158, y + 62), (196, y + 70)]), fill="#ffffff")
                for x in (158, 172, 186):
                    d.rectangle(P([(x, y + 62), (x + 7, y + 70)]), fill="#e53935")
                if change:  # flèche courbe : la barrière vient de descendre
                    pointilles(d, P(courbe([(164, y + 28), (198, y + 24), (200, y + 54)])), 4 * S, 3 * S,
                               fill=t["fleche"], width=2 * S)
                    d.polygon(P([(195, y + 53), (205, y + 53), (200, y + 62)]), fill=t["fleche"])
            elif change:  # barrière levée + flèche courbe : elle vient de monter
                d.rectangle(P([(161, y + 64), (164, y + 82)]), fill="#e6e6e6")
                d.rectangle(P([(190, y + 72), (193, y + 82)]), fill="#e6e6e6")
                d.rectangle(P([(159, y + 26), (166, y + 66)]), fill="#ffffff")
                for v in (26, 40, 54):
                    d.rectangle(P([(159, y + v), (166, y + v + 7)]), fill="#e53935")
                pointilles(d, P(courbe([(202, y + 62), (204, y + 30), (175, y + 28)])), 4 * S, 3 * S,
                           fill=t["fleche"], width=2 * S)
                d.polygon(P([(176, y + 23), (176, y + 33), (167, y + 28)]), fill=t["fleche"])
            # textes
            d.text((14 * S, (y + 22) * S), nom, font=police(17, 500), fill="#ffffff", anchor="lm")
            sous = INFOS_COLS.get(nom, "")
            if depuis and not change:
                depuis = depuis.replace(f"/{quand.year} à", " à")  # année en cours : inutile
                sous += (" · " if sous else "") + "depuis le " + (depuis if len(depuis) <= 20 else depuis[:19] + "…")
            d.text((14 * S, (y + 43) * S), sous, font=police(13, 400), fill=t["texte"], anchor="lm")
            if change:  # étiquette « ouvert → FERMÉ » (ancien état barré)
                avant, apres = ("ouvert", "FERMÉ") if e == "Fermé" else ("fermé", "OUVERT")
                f1, f2 = police(13, 400), police(13, 700)
                l1, l2, l3 = d.textlength(avant, font=f1), 22 * S, d.textlength(apres, font=f2)
                x = 342 * S - (l1 + l2 + l3) - 20 * S
                d.rounded_rectangle([x, (y + 12) * S, 342 * S, (y + 36) * S], radius=12 * S, fill=(0, 0, 0, 115))
                x += 10 * S
                d.text((x, (y + 24) * S), avant, font=f1, fill=t["texte"], anchor="lm")
                d.line([(x, (y + 24.5) * S), (x + l1, (y + 24.5) * S)], fill=t["texte"], width=int(1.2 * S))
                a = x + l1  # flèche dessinée : Roboto n'a pas le caractère « → »
                d.line([(a + 5 * S, (y + 24) * S), (a + 16 * S, (y + 24) * S)], fill=t["texte"], width=int(1.5 * S))
                d.line([(a + 12.5 * S, (y + 20.5) * S), (a + 16 * S, (y + 24) * S), (a + 12.5 * S, (y + 27.5) * S)],
                       fill=t["texte"], width=int(1.5 * S), joint="curve")
                d.text((x + l1 + l2, (y + 24) * S), apres, font=f2, fill=t["etiquette"], anchor="lm")
            else:  # pastille FERMÉ / OUVERT
                f = police(13, 700)
                l = d.textlength(e.upper(), font=f)
                x = 342 * S - l - 20 * S
                d.rounded_rectangle([x, (y + 12) * S, 342 * S, (y + 36) * S], radius=12 * S, fill=t["vif"])
                d.text((x + 10 * S, (y + 24) * S), e.upper(), font=f, fill=t["sombre"], anchor="lm")
            y += 132
        img = img.resize((354 * 2, hauteur * 2), Image.LANCZOS)
        sortie = __import__("io").BytesIO()
        img.save(sortie, "PNG", optimize=True)
        return sortie.getvalue()
    except Exception as erreur:
        print(f"Image non créée, notification en texte : {erreur}")
        return None


def formulaire(champs, image=None):
    """Corps multipart/form-data (nécessaire pour joindre une image à Pushover). Retourne (corps, type)."""
    limite = "surveillance" + os.urandom(8).hex()
    corps = b"".join(f'--{limite}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                     for k, v in champs.items())
    if image:
        corps += (f'--{limite}\r\nContent-Disposition: form-data; name="attachment"; filename="cols.png"\r\n'
                  'Content-Type: image/png\r\n\r\n').encode() + image + b"\r\n"
    return corps + f"--{limite}--\r\n".encode(), f"multipart/form-data; boundary={limite}"


def envoyer_pushover(titre, texte, priorite=PUSHOVER_PRIORITE, image=None, lien=None, en_html=False):
    """Notification Pushover, avec éventuellement une image jointe et un bouton lien (url, texte du bouton).
    en_html : le texte contient des liens <a href="…">nom</a> (seul le nom s'affiche).
    Ne plante jamais. Retourne None si elle est partie, sinon la raison de l'échec (texte)."""
    token, user = os.environ.get("PUSHOVER_TOKEN"), os.environ.get("PUSHOVER_USER")
    if not (token and user):
        return "Pushover n'est pas configuré (secrets PUSHOVER_TOKEN / PUSHOVER_USER absents sur GitHub)."
    corps, type_ = formulaire({
        "token": token, "user": user, "title": titre[:250], "message": texte[:1024],
        "priority": priorite,
        **({"retry": PUSHOVER_REPETE, "expire": PUSHOVER_DUREE, "sound": "persistent"} if priorite == 2 else {}),
        **({"url": lien[0], "url_title": lien[1]} if lien else {}),
        **({"html": 1} if en_html else {}),
    }, image)
    try:
        req = urllib.request.Request("https://api.pushover.net/1/messages.json", corps, {"Content-Type": type_})
        urllib.request.urlopen(req, timeout=30)
        return None
    except urllib.error.HTTPError as e:  # Pushover a répondu mais refusé : il explique pourquoi dans "errors"
        try:
            detail = " ; ".join(json.loads(e.read()).get("errors", []))
        except Exception:
            detail = ""
        return f"Pushover a refusé la notification (code {e.code})" + (f" : {detail}" if detail else ".")
    except Exception as e:  # pas de réponse : réseau, délai dépassé, serveur en panne...
        return f"Pushover n'a pas pu être joint : {e}"


# Mode test : un menu par col dans "Run workflow". Choix -> (état forcé, état d'avant).
TEST_VARIABLES = {"La Forclaz": "TEST_FORCLAZ", "Col des Montets": "TEST_MONTETS"}
TEST_CHOIX = {"vient de fermer": ("Fermé", "Ouvert"), "vient d'ouvrir": ("Ouvert", "Fermé"),
              "déjà fermé": ("Fermé", "Fermé"), "déjà ouvert": ("Ouvert", "Ouvert")}


def forcer_test(etats, ancien, choix):
    """Mode test : choix = {clé du col: choix du menu}. « état réel » (ou vide) = état réel, sans changement."""
    etats, ancien = dict(etats), dict(ancien)
    for col, c in choix.items():
        if c in ("", "état réel"):
            ancien[col] = etats[col][0]  # un vrai changement en cours n'est pas mélangé au test
        elif c in TEST_CHOIX:
            e, avant = TEST_CHOIX[c]
            etats[col], ancien[col] = (e, etats[col][1]), avant
        else:
            sys.exit(f"Test impossible : choix « {c} » inconnu pour {col}")
    return etats, ancien


def main():
    sources = {"tcs": page_text(), "inforoute74": json.loads(telecharger(URL_74))}
    lire = {"tcs": lambda t, c: (etat(t, c), None), "inforoute74": etat_74}
    etats = {cle: lire[src](sources[src], cherche) for cle, (_, src, cherche) in COLS.items()}
    maintenant = datetime.now(ZoneInfo("Europe/Paris")).strftime("%d/%m/%Y à %Hh%M")
    ancien = json.load(open(STATE_FILE)) if os.path.exists(STATE_FILE) else {}
    choix = {col: os.environ.get(var, "") for col, var in TEST_VARIABLES.items()}  # menus de "Run workflow"
    test = any(c not in ("", "état réel") for c in choix.values())
    if test:
        etats, ancien = forcer_test(etats, ancien, choix)
    nouveau, changes, items = bilan(ancien, etats)
    print(etats)
    if test and not changes:
        print("Test : aucun col sur « vient de fermer » ou « vient d'ouvrir », donc pas de notification.")
    ici = datetime.now(ZoneInfo("Europe/Paris"))
    jour = JOURS[ici.weekday()]
    contenu = open(JOURS_FILE).read() if os.path.exists(JOURS_FILE) else ""
    heure = ici.strftime("%H:%M")
    heure_a, avec_alarme = heure_alarme(contenu, ici)
    # Un test ne touche pas à l'alarme en attente (etat.json n'est pas modifié).
    alarme, sonne = suivre_alarme(None if test else ancien.get("alarme"), items, heure_a, ici)
    if changes or sonne:  # notification seulement si un col a changé d'état, ou à l'heure de l'alarme
        # Raison de fermeture : cherchée seulement pour un col Inforoute 74 fermé ("Col des MONTETS" -> "Montets").
        items = [it + (raison_74(cherche.split()[-1]) if src == "inforoute74" and it[1] == "Fermé" else None,)
                 for it, (_, src, cherche) in zip(items, COLS.values())]
        minutes = frequence(open(WORKFLOW).read()) if os.path.exists(WORKFLOW) else None
        pied = [f"Dernière actualisation : {maintenant}."]
        if minutes:  # ligne omise si le cron n'est pas au format "*/N"
            pied.append(f"Vérification automatique environ toutes les {minutes} minutes.")
        lignes = "\n".join(" – ".join([f"{it[0]} : {it[1].upper()}"] + sous_titre(*it[1:])) for it in items)
        sujet = ("🧪 TEST – " if test else "") + (" / ".join(changes) or f"⏰ {', '.join(sonne)} : toujours fermé")
        # Pushover n'a qu'un seul champ lien : tous les liens vont dans le texte (cliquables dans l'appli).
        liens = "\n".join(f"{nom} : {url}" for nom, url in LIENS if (nom, url) != METEO)
        # La nuit, c'est l'alarme écrite dans la ligne du jour qui décide (on/off ne compte que le jour).
        if sonne:
            priorite = PUSHOVER_PRIORITE_NUIT
            print(f"Heure de l'alarme et toujours fermé ({', '.join(sonne)}) : alarme Pushover d'urgence")
        elif est_la_nuit(contenu, heure) and any(it[2] and it[1] == "Fermé" for it in items) and avec_alarme and not heure_a:
            priorite = PUSHOVER_PRIORITE_NUIT
            print("Nuit (jours.txt), un col vient de fermer après l'heure de l'alarme : alarme Pushover d'urgence")
        elif est_la_nuit(contenu, heure):  # avant l'heure de l'alarme, réouverture, ou jour sans alarme : sans bruit
            priorite = PUSHOVER_PRIORITE_OFF
            print("Nuit (jours.txt) : notification Pushover silencieuse"
                  + (f", alarme prévue à {heure_a:%H:%M} si toujours fermé" if heure_a and alarme else ""))
        elif not jour_actif(contenu, jour, heure):
            priorite = PUSHOVER_PRIORITE_OFF
            print(f"{jour} sur off (jours.txt) : notification Pushover silencieuse")
        else:
            priorite = PUSHOVER_PRIORITE
        image = image_cols(items, ici)
        if image:  # titre court + image ; le détail est dans l'image
            titre = ("🧪 TEST – " if test else "") + ("⏰ " if sonne else "") + " · ".join(f"{it[0].split()[-1]} {it[1].lower()}" for it in items)
            # Pushover affiche toujours le texte au-dessus de l'image, puis le bouton. Liens HTML : seul le nom s'affiche.
            texte = "\n".join(f'<a href="{html.escape(url)}">{html.escape(nom)}</a>' for nom, url in LIENS if (nom, url) != METEO)
        else:  # sans image : l'ancien texte complet, liens compris
            titre = sujet
            texte = lignes + "\n\n" + pied[0] + "\n" + liens
        erreur = envoyer_pushover(titre, texte, priorite, image, (METEO[1], METEO[0]), en_html=bool(image))
        if erreur:  # e-mail de secours seulement si Pushover a échoué
            print(erreur)
            alerte = f"⚠️ Cet e-mail est envoyé parce que la notification Pushover a échoué. Raison : {erreur}"
            texte = alerte + "\n\n" + lignes + "\n\n" + "\n".join(pied + [f"{nom} : {url}" for nom, url in LIENS])
            envoyer_mail(sujet, texte, mail_html(items, pied, alerte))
    if test:  # un test ne touche jamais etat.json : le vrai suivi continue normalement
        return None
    if alarme:
        nouveau["alarme"] = alarme
    json.dump(nouveau, open(STATE_FILE, "w"), ensure_ascii=False)
    return datetime.fromisoformat(alarme["heure"]) if alarme else None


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
        reel = {"La Forclaz": ("Ouvert", None), "Col des Montets": ("Ouvert", "x")}
        vu = {"La Forclaz": "Fermé", "Col des Montets": "Ouvert"}  # vrai changement de la Forclaz en cours
        e, a = forcer_test(reel, vu, {"La Forclaz": "état réel", "Col des Montets": "vient de fermer"})
        assert bilan(a, e)[1] == ["⛔ Col des Montets vient de fermer"] and e["Col des Montets"] == ("Fermé", "x")
        e, a = forcer_test(reel, vu, {"La Forclaz": "déjà fermé", "Col des Montets": "vient d'ouvrir"})
        n, c, i2 = bilan(a, e)
        assert c == ["✅ Col des Montets vient de rouvrir"] and i2[0][1:3] == ("Fermé", "")
        e, a = forcer_test(reel, vu, {"La Forclaz": "vient d'ouvrir", "Col des Montets": "vient de fermer"})
        assert bilan(a, e)[1] == ["✅ Col de la Forclaz vient de rouvrir", "⛔ Col des Montets vient de fermer"]
        e, a = forcer_test(reel, vu, {"La Forclaz": "déjà ouvert", "Col des Montets": ""})
        assert bilan(a, e)[1] == []  # rien ne « vient de » changer : pas de notification
        try:
            forcer_test(reel, vu, {"La Forclaz": "bidon"})
            assert False
        except SystemExit:
            pass
        n = "nuit: 22:00 - 07:00"
        assert est_la_nuit(n, "23:15") and est_la_nuit(n, "02:00") and est_la_nuit(n, "22:00")
        assert not est_la_nuit(n, "07:00") and not est_la_nuit(n, "12:00") and not est_la_nuit("", "23:00")
        assert est_la_nuit("Nuit : 1h - 5h30", "05:29") and not est_la_nuit("nuit: 1h - 5h30", "05:30")
        assert not est_la_nuit("nuit: bidon", "23:00")
        est_la_nuit(open(JOURS_FILE).read(), "23:00")  # le vrai jours.txt se lit sans erreur
        assert jour_actif("nuit: 22:00 - 07:00\nlundi: on", "lundi")  # la ligne nuit ne gêne pas les jours
        # image jointe : un col qui vient de fermer + un qui ne bouge pas, puis les deux qui changent
        quand = datetime(2026, 12, 11, 2, 3)
        png = image_cols(i, quand)
        assert png and png[:8] == b"\x89PNG\r\n\x1a\n", "image non créée"
        deux = [("Col de la Forclaz", "Fermé", "vient de fermer", None), ("Col des Montets", "Ouvert", "vient de rouvrir", "x")]
        assert image_cols(deux, quand)[:4] == b"\x89PNG"
        assert image_cols([("Col inconnu", "Bizarre", "", None)], quand) is None  # souci = None, pas de plantage
        # Pushover avec image et bouton lien : envoyé en multipart
        os.environ["PUSHOVER_TOKEN"] = os.environ["PUSHOVER_USER"] = "faux"
        envoye = []
        urllib.request.urlopen = lambda req, **k: envoye.append(req)
        assert envoyer_pushover("t", "x", 1, png, ("https://exemple.fr", "Météo col")) is None
        corps = envoye[0].data
        assert b'name="html"' not in corps
        envoyer_pushover("t", '<a href="https://exemple.fr">Exemple</a>', 1, png, None, en_html=True)
        assert b'name="html"' in envoye[-1].data
        assert b'name="url_title"' in corps and b'filename="cols.png"' in corps and png in corps
        assert envoye[0].get_header("Content-type").startswith("multipart/form-data; boundary=")
        urllib.request.urlopen = vrai_urlopen
        os.environ.pop("PUSHOVER_TOKEN"); os.environ.pop("PUSHOVER_USER")
        # alarme à heure fixe
        # 14/12/2026 = lundi
        j = "nuit: 20:00 - 09:00\nlundi: on, 20:00 off, alarme 7h02\nmardi: off, 14:00 on, Alarme 06:30\nmercredi: on"
        paris = ZoneInfo("Europe/Paris")
        assert heure_alarme(j, datetime(2026, 12, 14, 2, 30, 15, tzinfo=paris)) == (datetime(2026, 12, 14, 7, 2, tzinfo=paris), True)
        assert heure_alarme(j, datetime(2026, 12, 13, 21, 0, tzinfo=paris)) == (datetime(2026, 12, 14, 7, 2, tzinfo=paris), True)
        assert heure_alarme(j, datetime(2026, 12, 14, 7, 30, tzinfo=paris)) == (None, True)  # après l'heure : sonne tout de suite
        assert heure_alarme(j, datetime(2026, 12, 14, 12, 0, tzinfo=paris)) == (None, False)  # journée
        # dimanche 23h -> alarme du lundi ; lundi 23h -> alarme du mardi (6h30) ; mardi 23h -> mercredi sans alarme
        assert heure_alarme(j, datetime(2026, 12, 14, 23, 0, tzinfo=paris)) == (datetime(2026, 12, 15, 6, 30, tzinfo=paris), True)
        assert heure_alarme(j, datetime(2026, 12, 15, 23, 0, tzinfo=paris)) == (None, False)
        assert heure_alarme(j, datetime(2026, 12, 16, 3, 0, tzinfo=paris)) == (None, False)
        assert heure_alarme("nuit: 20:00 - 09:00\nalarme: 07:00", datetime(2026, 12, 14, 2, 0, tzinfo=paris)) == (None, False)
        assert jour_actif(j, "lundi", "12:00") and not jour_actif(j, "lundi", "21:00")  # "alarme" ne gêne pas on/off
        assert not jour_actif(j, "mardi", "07:00") and jour_actif(j, "mardi", "15:00")
        heure_alarme(open(JOURS_FILE).read(), datetime(2026, 12, 14, 2, 0, tzinfo=paris))  # le vrai jours.txt se lit
        a7 = datetime(2026, 12, 14, 7, 2, tzinfo=paris)
        ferme = [("Col des Montets", "Fermé", "vient de fermer", None), ("Col de la Forclaz", "Ouvert", "", None)]
        a, s = suivre_alarme(None, ferme, a7, datetime(2026, 12, 14, 2, 0, tzinfo=paris))
        assert a == {"heure": a7.isoformat(), "cols": ["Col des Montets"]} and s == []
        toujours = [("Col des Montets", "Fermé", "", None), ("Col de la Forclaz", "Ouvert", "", None)]
        assert suivre_alarme(a, toujours, None, datetime(2026, 12, 14, 7, 1, 59, tzinfo=paris)) == (a, [])
        assert suivre_alarme(a, toujours, None, a7) == (None, ["Col des Montets"])  # pile à l'heure : sonne
        rouvert = [("Col des Montets", "Ouvert", "vient de rouvrir", None), ("Col de la Forclaz", "Ouvert", "", None)]
        assert suivre_alarme(a, rouvert, a7, datetime(2026, 12, 14, 5, 0, tzinfo=paris)) == (None, [])  # annulée
        assert suivre_alarme(None, ferme, None, datetime(2026, 12, 14, 7, 30, tzinfo=paris)) == (None, [])
        print("ok")
    else:
        prochaine = main()
        # Alarme en attente : ce passage reste là jusqu'à l'heure pile, et surveille les cols en attendant.
        while prochaine and 0 < (reste := (prochaine - datetime.now(ZoneInfo("Europe/Paris"))).total_seconds()) <= ATTENTE_MAX:
            print(f"Alarme prévue à {prochaine:%H:%M:%S} : attente ({reste:.0f} s restantes)")
            time.sleep(min(reste, VERIF))
            try:
                prochaine = main()  # None si le col a rouvert ou si l'alarme vient de sonner
            except Exception as e:  # un site en panne ne doit pas faire perdre l'alarme : on réessaie au tour suivant
                print(f"Vérification impossible pendant l'attente : {e}")
