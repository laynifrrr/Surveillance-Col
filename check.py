"""Surveille l'état de cols sur tcs.ch et envoie un e-mail quand un état change."""
import html
import json
import os
import re
import smtplib
import sys
import urllib.request
from datetime import datetime
from email.message import EmailMessage
from zoneinfo import ZoneInfo

URL = "https://www.tcs.ch/fr/tools/inforoute-situation-trafic/cols-en-suisse.php"
# Nom exact sur le site TCS (sert à la recherche) : nom affiché dans l'e-mail.
COLS = {"La Forclaz": "Col de la Forclaz", "Col des Montets": "Col des Montets"}
STATE_FILE = "etat.json"
WORKFLOW = ".github/workflows/surveillance.yml"
# Liens en bas de l'e-mail : (texte affiché, adresse). Ajoute ou modifie librement.
LIENS = [("Voir la page des cols", URL), ("Inforoute 74", "https://www.inforoute74.fr/")]
# Objet des e-mails : modifie librement les phrases, mais garde {col} (remplacé par le nom du col).
MESSAGES = {"Fermé": "⛔ {col} vient de fermer", "Ouvert": "✅ {col} vient de rouvrir"}
ICONES = {"Fermé": "⛔", "Ouvert": "✅"}
COULEURS = {"Fermé": "#c62828", "Ouvert": "#2e7d32"}


def page_text():
    req = urllib.request.Request(URL, headers={"User-Agent": "Mozilla/5.0"})
    raw = urllib.request.urlopen(req, timeout=60).read().decode("utf-8", "replace")
    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", raw, flags=re.S | re.I)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text)))


def etat(text, col):
    # Deux repères indépendants : la phrase "La Forclaz ouvert à tous les véhicules",
    # sinon le titre "La Forclaz, 1526 m" suivi du libellé Ouvert/Fermé de la carte.
    m = (re.search(re.escape(col) + r" (ouvert|fermé)\b", text, re.I)
         or re.search(re.escape(col) + r", \d+ m.{0,500}?\b(Ouvert|Fermé)\b", text, re.S))
    if not m:
        sys.exit(f"Col introuvable sur la page : {col}")  # le workflow échoue -> GitHub t'envoie un mail
    return m.group(1).capitalize()


def bilan(ancien, etats):
    """Retourne (nouvel état à enregistrer, objets des changements, [(nom affiché, état, détail)])."""
    nouveau, changes, items = {}, [], []
    for col, e in etats.items():
        avant = ancien.get(col)
        if isinstance(avant, dict):  # format de la version précédente : {"etat": ..., "depuis": ...}
            avant = avant["etat"]
        change = avant is not None and avant != e
        nouveau[col] = e
        if change:
            changes.append(MESSAGES[e].format(col=COLS[col]))
        verbe = "fermer" if e == "Fermé" else "rouvrir"
        items.append((COLS[col], e, f"vient de {verbe} (était {avant.lower()})" if change else ""))
    return nouveau, changes, items


def frequence(yml):
    # Lit le "15" de cron: "*/15 * * * *" dans surveillance.yml ; introuvable = None.
    m = re.search(r"cron:\s*[\"']?\*/(\d+)", yml)
    return m.group(1) if m else None


def mail_html(items, pied):
    blocs = "".join(
        f'<p style="font-size:26px;font-weight:bold;margin:0">{nom}</p>'
        f'<p style="font-size:40px;font-weight:bold;color:{COULEURS[e]};margin:4px 0">{ICONES[e]} {e.upper()}</p>'
        f'<p style="font-size:18px;color:#555555;margin:0 0 24px">{detail}</p>'
        for nom, e, detail in items)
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


def main():
    text = page_text()
    maintenant = datetime.now(ZoneInfo("Europe/Paris")).strftime("%d/%m/%Y à %Hh%M")
    ancien = json.load(open(STATE_FILE)) if os.path.exists(STATE_FILE) else {}
    nouveau, changes, items = bilan(ancien, {col: etat(text, col) for col in COLS})
    print(nouveau)
    if changes:  # e-mail seulement si un col a changé d'état
        minutes = frequence(open(WORKFLOW).read()) if os.path.exists(WORKFLOW) else None
        pied = [f"Dernière actualisation : {maintenant}"]
        if minutes:  # ligne omise si le cron n'est pas au format "*/N"
            pied.append(f"Vérification automatique environ toutes les {minutes} minutes")
        texte = "\n".join(f"{nom} : {e.upper()}" + (f" – {d}" if d else "") for nom, e, d in items)
        texte += "\n\n" + "\n".join(pied + [f"{nom} : {url}" for nom, url in LIENS])
        envoyer_mail(" / ".join(changes), texte, mail_html(items, pied))
    json.dump(nouveau, open(STATE_FILE, "w"), ensure_ascii=False)


if __name__ == "__main__":
    if sys.argv[1:] == ["test"]:
        t = "La Forclaz, 1526 m Martigny - Trient Fermé ... Col des Montets, 1461 m Ouvert"
        assert etat(t, "La Forclaz") == "Fermé" and etat(t, "Col des Montets") == "Ouvert"
        assert etat("Col des Montets fermé jusqu'à nouvel avis", "Col des Montets") == "Fermé"
        # anciens formats de etat.json, un col qui ferme, un qui ne bouge pas
        n, c, i = bilan({"La Forclaz": "Ouvert", "Col des Montets": {"etat": "Ouvert", "depuis": None}},
                        {"La Forclaz": "Fermé", "Col des Montets": "Ouvert"})
        assert c == ["⛔ Col de la Forclaz vient de fermer"]
        assert i == [("Col de la Forclaz", "Fermé", "vient de fermer (était ouvert)"), ("Col des Montets", "Ouvert", "")]
        assert bilan({"La Forclaz": "Fermé"}, {"La Forclaz": "Ouvert"})[2][0][2] == "vient de rouvrir (était fermé)"
        assert n == {"La Forclaz": "Fermé", "Col des Montets": "Ouvert"}
        assert bilan(n, {"La Forclaz": "Fermé", "Col des Montets": "Ouvert"})[1] == []  # rien ne change : pas d'e-mail
        assert "FERMÉ" in mail_html(i, ["Dernière actualisation : 09/12/2026 à 17h30"])
        assert frequence('    - cron: "*/15 * * * *"   # toutes les 15 minutes') == "15"
        assert frequence("cron: '0 * * * *'") is None
        print("ok")
    else:
        main()
