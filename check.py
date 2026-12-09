"""Surveille l'état de cols sur tcs.ch et envoie un e-mail quand un état change."""
import html
import json
import os
import re
import smtplib
import sys
import urllib.request
from email.message import EmailMessage

URL = "https://www.tcs.ch/fr/tools/inforoute-situation-trafic/cols-en-suisse.php"
COLS = ["La Forclaz", "Col des Montets"]
STATE_FILE = "etat.json"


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


def envoyer_mail(sujet, corps):
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = sujet, os.environ["GMAIL_USER"], os.environ["MAIL_TO"]
    msg.set_content(corps)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(os.environ["GMAIL_USER"], os.environ["GMAIL_APP_PASSWORD"])
        s.send_message(msg)


def main():
    text = page_text()
    nouveau = {col: etat(text, col) for col in COLS}
    ancien = json.load(open(STATE_FILE)) if os.path.exists(STATE_FILE) else {}
    changes = [f"{c} : {ancien[c]} -> {nouveau[c]}" for c in COLS if c in ancien and ancien[c] != nouveau[c]]
    print(nouveau)
    if changes:
        envoyer_mail("Changement col : " + ", ".join(changes), "\n".join(changes) + f"\n\n{URL}")
    json.dump(nouveau, open(STATE_FILE, "w"), ensure_ascii=False)


if __name__ == "__main__":
    if sys.argv[1:] == ["test"]:
        t = "La Forclaz, 1526 m Martigny - Trient Fermé ... Col des Montets, 1461 m Ouvert"
        assert etat(t, "La Forclaz") == "Fermé" and etat(t, "Col des Montets") == "Ouvert"
        assert etat("Col des Montets fermé jusqu'à nouvel avis", "Col des Montets") == "Fermé"
        print("ok")
    else:
        main()
