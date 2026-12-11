#!/usr/bin/env python3
"""
poller_werkzeuge.py - Werkzeuge fuer die Auftraege des Batch-Schedulers.

Ohne diese Datei schickt der Poller eine nackte Chat-Anfrage an den lokalen
llama-server. Das Modell kann dann nichts nachschlagen - und schlimmer: es
merkt es nicht. Ein Testauftrag am 28.08.2026 ("rufe diese Seite auf") lieferte
"konnte nicht erreicht werden, kein HTTP-Statuscode", obwohl nie ein Abruf
stattgefunden hat. Erfundene Fehlschlaege sind schlechter als ein ehrliches
"kann ich nicht".

Angeboten werden fuenf Werkzeuge:

  suche_web            DuckDuckGo
  hole_seite           beliebige Adresse, PDF wird mitgelesen (Ausschnitt)
  datei_speichern      laedt vollstaendig nach /home/gh/downloads und meldet
                       die echte Groesse aus dem Dateisystem
  wissenschaft_suchen  K10plus, Crossref, OpenAlex, EuropePMC, arXiv, DOAJ
  zeitung_suchen       Volltext des Toelzer Kurier ueber web2.heissa.de

Seit dem 18.09.2026 kommen vier Werkzeuge fuer Programmieraufgaben hinzu:

  wissen_suchen        Wissensbasis dieser Anlage (vec_*-Tabellen in wagodb,
                       hybrid aus Vektor- und Volltextsuche)
  db_frage             lesende SQL-Abfrage an wagodb, mit dem Benutzer des
                       MCP-Servers
  datei_schreiben      legt eine Datei in der Werkstatt ab
  datei_aendern        ersetzt eine Textstelle in einer Werkstattdatei
  test_lauf            fuehrt sie eingezaeunt aus (bubblewrap, ohne Netz) und
                       meldet Rueckgabewert und Ausgabe im Wortlaut
  werkstatt_liste      zeigt, was der Auftrag bisher abgelegt hat

Gelesen wird weiterhin im ganzen Quellbaum, geschrieben ausschliesslich in
den Ablage- und den Werkstattordner. Der Quelltext, der den Auftrag gerade
ausfuehrt, bleibt damit unantastbar.

Die Adressgrenze aus netz_werkzeug bleibt aktiv: oeffentliche Adressen ja,
das eigene Heimnetz nein. Der Poller laeuft auf dem Dell mitten im LAN, eine
Adresse aus einem Auftragstext koennte sonst auf 192.168.x zielen.
"""

import json
import os
import sys
import time
import urllib.parse
import urllib.request

sys.path.insert(0, "/home/gh")
import netz_werkzeug as nw
from wissenschaft import wissenschaft_suchen

# 40 statt 8 Runden (18.09.2026). Acht Runden reichten fuer "nachschlagen
# und dann antworten". Programmieren ist dagegen eine Schleife - schreiben,
# laufen lassen, Fehlermeldung lesen, berichtigen - und jeder dieser Schritte
# kostet eine Runde. Mit acht Runden war nach zwei Berichtigungen Schluss,
# unabhaengig davon, wieviel Zeit man dem Auftrag zugestand.
MAX_RUNDEN = 40
MAX_ERGEBNIS = 6000

# Damit 40 Runden nicht am Kontext scheitern: der Auftragsserver auf Port 8082
# laeuft mit --ctx-size 65536, davon gehen 4000 Token fuer die Antwort ab.
# 40 Werkzeugergebnisse zu je 6000 Zeichen waeren allein rund 68000 Token -
# der Server bricht die Anfrage dann ab. Oberhalb der Grenze werden alte
# Ergebnisse gekuerzt, die letzten FRISCHE_RUNDEN bleiben vollstaendig.
KONTEXT_GRENZE = 45000
FRISCHE_RUNDEN = 4

# Frist je Anfrage, Budget fuer den ganzen Auftrag. Das Budget ist die
# eigentliche Bremse: 40 Runden zu 900 s waeren zehn Stunden, und der
# Auftragsserver hat nur einen Slot (--parallel 1) - solange rechnet dort
# nichts anderes, und der Poller haelt waehrenddessen seine Sperre. Vier
# Stunden sind der Vorgabewert; POLLER_ZEITBUDGET ueberschreibt ihn.
ANFRAGE_FRIST = 900
ZEITBUDGET_S = int(os.environ.get("POLLER_ZEITBUDGET") or 4 * 3600)

PRUEF_ZEIT_S = 120      # Obergrenze je Testlauf
PRUEF_AUSGABE = 3000    # Zeichen je Kanal, die zurueckgemeldet werden

# Wiederholbremse. Ein Werkzeugaufruf, der schon einmal genau so gestellt
# wurde, liefert genau dasselbe - ihn erneut auszufuehren kostet nur Zeit.
# Nach WIEDERHOLUNGEN aufeinanderfolgenden Wiederholungen endet die
# Werkzeugphase und das Modell muss aus dem Gelesenen antworten.
WIEDERHOLUNGEN = 3

ZEITUNG_API = "https://web2.heissa.de/zeitung/api.php"

HINWEIS = """Du kannst nachschlagen, bevor du antwortest.

wissen_suchen        die Wissensbasis dieses Hauses: Quelltexte, Notizen,
                     Host- und Schemabeschreibungen der eigenen Anlage. Das
                     ist derselbe Bestand, den der MariaDB-MCP als
                     Vektorspeicher anbietet. Erste Wahl bei allem, was
                     diese Anlage betrifft - Geraete, Skripte, Tabellen,
                     Adressen, Heizung, Wechselrichter, LoRa, Kameras.
db_frage             eine lesende SQL-Abfrage an wagodb. Zahlen, Listen und
                     Zeitreihen kommen von hier, nicht aus dem Gedaechtnis.
                     Die Wissensbasis beantwortet das Wie und Wo, die
                     Datenbank das Wieviel und Wann. Fragen wie "welche
                     Tabellen", "wie viele", "seit wann" uebersetzt du in
                     SQL und stellst sie hier.
suche_web            allgemeine Suche ueber DuckDuckGo
hole_seite           holt eine Adresse und liefert den Text; ist er
                     abgeschnitten, mit ab= an derselben Adresse weiterlesen
wissenschaft_suchen  Lehrbuecher und Fachliteratur (K10plus, Crossref,
                     OpenAlex, Europe PMC, arXiv, DOAJ). Deutsche Begriffe
                     werden automatisch ins Englische uebersetzt, denn
                     Fachliteratur ist englisch.
zeitung_suchen       Volltext des Toelzer Kurier, 161 Ausgaben vom 14.02.2026
                     bis 28.08.2026 - erste Wahl bei allem mit Ortsbezug
                     (Bad Toelz, Lenggries, Wolfratshausen, Geretsried).

So gehst du vor: Geht es um diese Anlage, frage zuerst wissen_suchen und,
wenn es um Zahlen geht, db_frage. Was dort steht, gilt fuer diese Anlage;
was im Netz steht, gilt allgemein - und Allgemeines ueberstimmt hier nie das
Eigene. Dann pruefen, ob du es ohnehin weisst - Algorithmen,
Mathematik, Programmierung, Lehrbuchwissen beantwortest du direkt. Musst du
nachschlagen, waehle anhand der Textauszuege die eine passende Quelle und lies
sie ganz, statt zwischen halb gelesenen Seiten zu springen. Meldet hole_seite
"[nichts zu holen]", war die Seite leer - sie zaehlt nicht als Beleg.
Hoechstens zwei Suchlaeufe.

datei_speichern      laedt eine Adresse vollstaendig herunter und legt sie
                     als Datei ab. Fuer "beschaffe", "lade herunter",
                     "sichere" ist das das richtige Werkzeug - hole_seite
                     liefert nur die ersten Zeichen. Gib immer "erwartet" mit:
                     eine Wortfolge, die im richtigen Werk stehen muss. Das
                     Werkzeug prueft sie und widerspricht dir, wenn du die
                     falsche Datei erwischt hast. Waehle als "erwartet" eine
                     Wendung aus dem Inneren des Werks, nicht den Titel: der
                     Titel steht auch auf jeder Katalogseite und beweist
                     darum nichts.

datei_lesen          liest Quelltext unterhalb von /home/gh
diagramm_erstellen   uebersetzt Graphviz-Quelltext (digraph { ... }) in ein
                     PDF im Webordner. Sollst du einen Ablauf zeichnen, lies
                     erst den Quelltext mit datei_lesen und zeichne dann, was
                     wirklich dort steht.

Programmieraufgaben loest du nicht durch Hinschreiben, sondern durch
Ausprobieren:

datei_schreiben      legt eine Datei in der Werkstatt ab. Nur dort darfst du
                     schreiben, der uebrige Quellbaum ist nur zum Lesen.
datei_aendern        ersetzt eine Textstelle in einer Werkstattdatei. Gib den
                     Wortlaut genau so an, wie datei_lesen ihn zeigt, und so
                     viel Zusammenhang, dass die Stelle nur einmal vorkommt.
test_lauf            fuehrt eine Werkstattdatei aus, ohne Netz und in einer
                     Einzaeunung. art="python" fuer ein Skript,
                     art="unittest" fuer Testdateien (test*.py),
                     art="syntax" nur zum Uebersetzen, art="shell" fuer ein
                     Shell-Skript.
werkstatt_liste      zeigt, was du bisher abgelegt hast.

Die Reihenfolge ist: schreiben, test_lauf, Fehlermeldung lesen, mit
datei_aendern berichtigen, wieder test_lauf - so lange, bis der
Rueckgabewert 0 ist. Melde niemals, dass etwas laeuft, solange test_lauf es
nicht bestaetigt hat; der Rueckgabewert steht im Wortlaut in der Antwort.
Schreibe dir ruhig eine eigene Testdatei mit unittest - pytest ist auf
diesem Rechner nicht installiert, python3 und die Standardbibliothek sind es.
Du hast viele Runden. Nutze sie fuer Versuche, nicht fuer Ankuendigungen.

Rate niemals eine Adresse. Kennnummern von Archiven wie Projekt Gutenberg
kannst du nicht auswendig - suche sie, bevor du laedst.

Erfinde niemals einen Abruf. Hast du nichts nachgeschlagen, sag es. Und nenne
keine Zeichenzahl, Dateigroesse oder Seitenzahl, die dir kein Werkzeug
zurueckgegeben hat - lieber "unbekannt" als eine plausible Zahl."""


def zeitung_suchen(begriff: str, von: str = "", bis: str = "") -> str:
    p = {"view": "suche", "q": begriff, "format": "md",
         "limit": 6, "treffer": 2, "kontext": 400}
    if von:
        p["von"] = von
    if bis:
        p["bis"] = bis
    try:
        return nw._roh_holen(ZEITUNG_API + "?" + urllib.parse.urlencode(p))[:MAX_ERGEBNIS]
    except Exception as e:
        return f"Zeitungssuche fehlgeschlagen: {e}"


ABLAGE = "/home/gh/downloads"


def datei_speichern(url: str, name: str = "", erwartet: str = "") -> str:
    """Laedt eine Adresse vollstaendig in eine Datei und meldet, was wirklich
    ankam.

    Anlass: ein Auftrag "beschaffe Faust I" endete damit, dass das Modell
    103826 Zeichen meldete. Die Seite hat 160804, das Lesewerkzeug liefert
    hoechstens 6000 - die Zahl war frei erfunden. Herunterladen ist eben keine
    Leseoperation: ein Werkzeug, das Text in den Kontext schaufelt, kann ein
    ganzes Buch gar nicht liefern und lockt zum Raten. Hier wird die Datei
    abgelegt, und die Groesse stammt vom Dateisystem."""
    import hashlib
    import os
    import re as _re

    nw._pruefe_ziel(url)
    os.makedirs(ABLAGE, exist_ok=True)
    if not name:
        name = urllib.parse.unquote(
            urllib.parse.urlsplit(url).path.rstrip("/").split("/")[-1]) or "download"
    name = _re.sub(r"[^\w.\-]+", "_", name)[:120]
    if "." not in name:
        name += ".txt"
    ziel = os.path.join(ABLAGE, name)
    if os.path.realpath(ziel).rsplit("/", 1)[0] != os.path.realpath(ABLAGE):
        return f"Abgelehnt: {name} zeigt aus {ABLAGE} heraus."

    try:
        roh = nw._roh_holen(url, grenze=40_000_000)
    except Exception as e:
        return f"[nichts geladen] {url}: {e}"

    art = "html" if roh.lstrip()[:1] == "<" else "text"
    text = nw._entschaerfe_html(roh) if art == "html" else roh
    with open(ziel, "w") as f:
        f.write(text)
    groesse = os.path.getsize(ziel)
    pruef = hashlib.sha256(text.encode()).hexdigest()[:16]

    # Identitaetspruefung. Anlass: ein Auftrag "lade Faust I" endete damit,
    # dass das Modell eine Gutenberg-Nummer erfand (54701 = ein Buch ueber
    # Canterbury Cathedral), die Datei herunterlud und sie als Faust meldete.
    # Der Beleg stand in den ersten Zeilen der Rueckgabe und wurde ignoriert.
    # Darum wird jetzt maschinell geprueft statt darum gebeten.
    # Umfangspruefung. Anlass: der naechste Anlauf desselben Auftrags lud die
    # Gutenberg-Uebersichtsseite statt der Textdatei - 2654 Bytes, und die
    # Titelzeile stand auch dort, also ging die Inhaltspruefung durch. Ein
    # ganzes Werk ist nie so kurz.
    warnung = ""
    if len(text) < 12000:
        warnung = (f"\nACHTUNG: nur {len(text)} Zeichen. Das ist zu wenig fuer "
                   f"ein Buch oder ein Drama - vermutlich hast du eine "
                   f"Uebersichts- oder Katalogseite erwischt statt der "
                   f"eigentlichen Datei. Solche Seiten verweisen auf die "
                   f"Textdatei (oft mit der Endung .txt); lade diese.")

    urteil = ""
    if erwartet:
        gefunden = erwartet.lower() in text.lower()
        urteil = (f"\nPRUEFUNG: {erwartet!r} kommt im Text "
                  + ("vor - die Datei passt zum Auftrag."
                     if gefunden else
                     "NICHT vor. Das ist hoechstwahrscheinlich das falsche "
                     "Werk. Melde es nicht als Erfolg, sondern suche die "
                     "richtige Quelle und lade erneut."))
    else:
        urteil = ("\nPRUEFUNG: nicht durchgefuehrt - du hast keinen "
                  "Erwartungsbegriff angegeben. Pruefe den Textanfang selbst, "
                  "bevor du meldest, dass du das Richtige geladen hast.")

    return (f"Gespeichert: {ziel}\n"
            f"Groesse: {groesse} Bytes, {len(text)} Zeichen "
            f"(Quelle war {art}, {len(roh)} Zeichen roh)\n"
            f"SHA256 (Anfang): {pruef}\n"
            f"Anfang des Textes:\n{text[:600]}"
            f"{warnung}{urteil}\n\n"
            f"Diese Zahlen stammen vom Dateisystem. Nenne keine anderen.")


QUELLEN = "/home/gh"
DIAGRAMME = "/var/www/html/api/batch"


def datei_lesen(pfad: str, ab: int = 0, zeichen: int = 60000) -> str:
    """Liest eine Datei unterhalb von /home/gh. Nur lesend.

    Damit kann das Modell den Quelltext betrachten, ueber den es berichten
    soll, statt sich den Ablauf auszudenken.

    Die Obergrenze lag anfangs bei 12000 Zeichen und erzwang ein Stueckeln.
    Am 29.08.2026 las das Modell daraufhin die ersten 12000 Zeichen von
    batch-poller.py, sprang dann versehentlich hinter das Dateiende und
    zeichnete ein Ablaufdiagramm, in dem alles Gelesene stimmte und alles
    Uebersprungene erfunden war - ein "provider"-Feld, das der Auftrag gar
    nicht hat, und eine Wiederholschleife, die es nicht gibt. Eine Quelldatei
    von 33000 Zeichen sind rund 9000 Token und passen laengst in einen Slot;
    das Stueckeln war eine kuenstliche Huerde. Jetzt kommt sie am Stueck."""
    import os
    ziel = os.path.realpath(os.path.join(QUELLEN, pfad.lstrip("/")))
    wurzel = os.path.realpath(QUELLEN)
    if ziel != wurzel and not ziel.startswith(wurzel + os.sep):
        return f"Abgelehnt: {pfad} liegt ausserhalb von {QUELLEN}."
    if not os.path.isfile(ziel):
        return f"{pfad} gibt es nicht."
    if os.path.getsize(ziel) > 4_000_000:
        return f"{pfad} ist zu gross zum Lesen."
    try:
        with open(ziel, errors="replace") as f:
            roh = f.read()
    except Exception as e:
        return f"{pfad} nicht lesbar: {e}"
    ab = max(0, int(ab))
    zeichen = max(500, min(120000, int(zeichen)))
    stueck = roh[ab:ab + zeichen]
    rest = len(roh) - (ab + len(stueck))
    weiter = ab + len(stueck)
    if rest > 0:
        # Deutlich und mit genau EINER Zahl: die frueher mitgelieferte
        # Gesamtlaenge wurde als naechster Offset missverstanden.
        kopf = (f"[{ziel} - ACHTUNG, DIESER TEXT IST UNVOLLSTAENDIG. "
                f"Es fehlen noch {rest} Zeichen. Rufe datei_lesen erneut auf "
                f"mit ab={weiter} und urteile erst danach ueber die Datei.]\n")
        stueck += (f"\n\n[Hier bricht der Auszug ab. Es fehlen {rest} Zeichen. "
                   f"Weiterlesen mit ab={weiter}. Berichte nichts ueber Teile, "
                   f"die du nicht gelesen hast.]")
    else:
        # Bewusst ohne Zahlenangabe: die frueher genannte Gesamtlaenge wurde
        # zweimal als naechster Offset missverstanden, worauf das Modell hinter
        # das Dateiende sprang.
        kopf = (f"[{ziel} - VOLLSTAENDIG. Die Datei ist hier ganz enthalten, "
                f"von der ersten bis zur letzten Zeile. Rufe datei_lesen fuer "
                f"diese Datei NICHT noch einmal auf.]\n")
    return kopf + stueck


def diagramm_erstellen(dot: str, name: str = "flowchart.pdf") -> str:
    """Rendert Graphviz-Quelltext zu PDF und legt es im Webordner ab.

    Der Rueckgabewert enthaelt die Fehlermeldung von dot im Wortlaut, falls
    der Quelltext nicht uebersetzt - dann kann das Modell ihn selbst
    berichtigen, statt zu behaupten, es habe geklappt."""
    import os
    import re as _re
    import subprocess
    import tempfile

    name = _re.sub(r"[^\w.\-]+", "_", name or "flowchart.pdf")[:80]
    if not name.endswith(".pdf"):
        name += ".pdf"
    ziel = os.path.join(DIAGRAMME, name)
    if os.path.realpath(ziel).rsplit("/", 1)[0] != os.path.realpath(DIAGRAMME):
        return f"Abgelehnt: {name} zeigt aus {DIAGRAMME} heraus."
    if not dot or "{" not in dot:
        return "Abgelehnt: das sieht nicht nach Graphviz-Quelltext aus."

    with tempfile.NamedTemporaryFile("w", suffix=".dot", delete=False) as f:
        f.write(dot)
        quelle = f.name
    try:
        r = subprocess.run(["dot", "-Tpdf", "-o", ziel, quelle],
                           capture_output=True, text=True, timeout=120)
    except Exception as e:
        os.unlink(quelle)
        return f"dot nicht ausfuehrbar: {e}"
    os.unlink(quelle)

    if r.returncode != 0:
        return (f"Graphviz meldet einen Fehler, es wurde NICHTS erzeugt:\n"
                f"{(r.stderr or '').strip()[:800]}\n"
                f"Berichtige den Quelltext und rufe erneut auf.")
    if not os.path.exists(ziel) or os.path.getsize(ziel) < 500:
        return "dot lief durch, aber die Datei ist leer oder fehlt."

    seiten = ""
    try:
        i = subprocess.run(["pdfinfo", ziel], capture_output=True, text=True,
                           timeout=30)
        m = _re.search(r"Pages:\s+(\d+)", i.stdout or "")
        if m:
            seiten = f", {m.group(1)} Seite(n)"
    except Exception:
        pass
    return (f"Erstellt: {ziel}\n"
            f"Groesse: {os.path.getsize(ziel)} Bytes{seiten}\n"
            f"Abrufbar unter: http://192.168.5.23/api/batch/{name}\n"
            f"Diese Angaben stammen vom Dateisystem.")


# ── Wissensbasis und Datenbank: das eigene Haus zuerst fragen ─────────────
#
# Neu am 18.09.2026. Die Modelle hatten Websuche, Fachliteratur und
# Zeitungsarchiv - also ausschliesslich Fremdes -, aber keinen Zugang zum
# eigenen Wissen. Dabei liegt genau das griffbereit: der MariaDB-MCP-Server
# auf diesem Rechner bietet den Vektorspeicher vec_mcp_wissen und lesenden
# SQL-Zugriff auf wagodb. MCP selbst ist ein Protokoll fuer Claude-Clients,
# ein llama-server kann es nicht sprechen; dieselben zwei Faehigkeiten gibt
# es darum hier als gewoehnliche Werkzeuge.
#
# Gesucht wird nicht im Spiegel vec_mcp_wissen, sondern in dessen Quelle
# (vec_chunk + vec_embedding) ueber das erprobte vec_suche.py: derselbe
# Inhalt, aber zusaetzlich die Volltextsuche. Die findet exakte Bezeichner
# wie ttyUSB33 oder FB_Heizung, an denen Embeddings regelmaessig scheitern.
# Eine Einbettung kostet 0,04 s, die Suche selbst Millisekunden - dieses
# Nachschlagen ist billiger als jede Websuche und muss darum zuerst kommen.
WISSEN_PFAD = "/home/gh/python"
MCP_ENV = "/home/gh/mcp/mariadb/.env"
WISSEN_AUSZUG = 700      # Zeichen je Treffer
DB_ZEILEN = 200          # Obergrenze je Abfrage
DB_FRIST_S = 15          # max_statement_time, damit kein Auftrag die DB haelt
DB_ERLAUBT = ("select", "show", "describe", "desc", "explain", "with")


def wissen_suchen(frage: str, n: int = 5, quelle: str = "") -> str:
    """Durchsucht die Wissensbasis dieses Hauses.

    Hybrid wie vec_suche.py: Vektorsuche fuer Sinnverwandtes, Volltextsuche
    fuer exakte Bezeichner, zusammengefuehrt per RRF. Faellt der
    Einbettungsdienst aus, bleibt die Volltextsuche - und die Antwort sagt
    es, statt stillschweigend weniger zu finden."""
    if not frage:
        return "Abgelehnt: keine Frage angegeben."
    # Angehaengt, nicht vorangestellt: in /home/gh/python liegen hunderte
    # Skripte, von denen manche wie Standardmodule heissen koennten.
    if WISSEN_PFAD not in sys.path:
        sys.path.append(WISSEN_PFAD)
    try:
        import vec_db as V
        import vec_suche as VS
    except Exception as e:
        return f"Wissensbasis nicht erreichbar: {e}"

    n = max(1, min(10, int(n or 5)))
    nachsatz = ""
    try:
        vektor = V.embed([frage])[0]
    except Exception as e:
        vektor = None
        nachsatz = (f"\n(Die Vektorsuche fiel aus: {e}. Durchsucht wurde nur "
                    f"der Volltext - es kann etwas fehlen.)")
    try:
        verb = V.verbindung()
    except Exception as e:
        return f"wagodb nicht erreichbar: {e}"
    try:
        with verb.cursor() as z:
            listen = []
            if vektor is not None:
                listen.append(VS.vektortreffer(z, vektor, 40))
            listen.append(VS.volltexttreffer(z, frage, 40))
            rang, _ = VS.verschmelze(*listen)
            if not rang:
                return f"Kein Treffer in der Wissensbasis zu {frage!r}.{nachsatz}"
            ids = [cid for cid, _p in rang][:40]
            platz = ",".join(["%s"] * len(ids))
            z.execute(f"SELECT chunk_id, pfad, quelle, ueberschrift, text "
                      f"FROM vec_treffer WHERE chunk_id IN ({platz})",
                      tuple(ids))
            zeilen = {r[0]: r for r in z.fetchall()}
    except Exception as e:
        return f"Suche fehlgeschlagen: {e}"
    finally:
        verb.close()

    raus = []
    for cid, _punkte in rang:
        r = zeilen.get(cid)
        if not r:
            continue
        _, pfad, qn, kopf, text = r
        if quelle and quelle not in (qn or ""):
            continue
        raus.append(f"[{len(raus)+1}] {pfad}  ({qn})"
                    + (f"\n    > {kopf}" if kopf else "")
                    + "\n    " + " ".join((text or "").split())[:WISSEN_AUSZUG])
        if len(raus) >= n:
            break
    if not raus:
        return f"Kein Treffer in der Wissensbasis zu {frage!r}.{nachsatz}"
    return (f"{len(raus)} Treffer aus der Wissensbasis dieses Hauses. Sie "
            f"beschreibt diese Anlage und geht Netzfunden vor:\n"
            + "\n".join(raus) + nachsatz)


def _mcp_zugang() -> dict:
    """Liest die Zugangsdaten aus der .env des MCP-Servers.

    Bewusst keine zweite Kopie des Passworts im Quelltext: der MCP-Server
    laeuft mit einem rein lesenden Benutzer, und genau der soll auch hier
    gelten. Wird das Recht dort geaendert, aendert es sich hier mit."""
    werte = {}
    with open(MCP_ENV, errors="replace") as f:
        for zeile in f:
            zeile = zeile.strip()
            if zeile.startswith("#") or "=" not in zeile:
                continue
            k, _, v = zeile.partition("=")
            werte[k.strip()] = v.strip().strip('"').strip("'")
    if not werte.get("DB_USER"):
        raise RuntimeError(f"in {MCP_ENV} steht kein DB_USER")
    return dict(host=werte.get("DB_HOST") or "127.0.0.1",
                port=int(werte.get("DB_PORT") or 3306),
                user=werte["DB_USER"],
                password=werte.get("DB_PASSWORD") or "",
                database=werte.get("DB_NAME") or "wagodb",
                charset="utf8mb4")


def db_frage(sql: str) -> str:
    """Stellt eine lesende Abfrage an wagodb und gibt das Ergebnis als
    Tabelle zurueck.

    Eine Anweisung je Aufruf, nur lesend, mit Zeit- und Zeilengrenze. Das
    Recht dazu kommt vom lesenden Benutzer des MCP-Servers - die Pruefungen
    hier sind der zweite Riegel und vor allem eine verstaendliche
    Fehlermeldung an das Modell."""
    import pymysql

    sql = (sql or "").strip().rstrip(";").strip()
    if not sql:
        return "Abgelehnt: keine Abfrage angegeben."
    if ";" in sql:
        return ("Abgelehnt: nur eine Anweisung je Aufruf. Stelle die zweite "
                "Frage in einem weiteren Aufruf.")
    if sql.split(None, 1)[0].lower() not in DB_ERLAUBT:
        return (f"Abgelehnt: nur lesende Abfragen ({', '.join(DB_ERLAUBT)}). "
                f"Geschrieben wird von hier aus nicht.")
    try:
        verb = pymysql.connect(**_mcp_zugang())
    except Exception as e:
        return f"wagodb nicht erreichbar: {e}"
    try:
        with verb.cursor() as z:
            z.execute(f"SET max_statement_time={DB_FRIST_S}")
            z.execute(sql)
            spalten = [b[0] for b in (z.description or [])]
            reihen = z.fetchmany(DB_ZEILEN + 1)
    except Exception as e:
        return (f"Abfrage fehlgeschlagen: {e}\n"
                f"Die Tabellen und Spalten kannst du mit SHOW TABLES und "
                f"DESCRIBE <tabelle> nachsehen, statt zu raten.")
    finally:
        verb.close()

    if not spalten:
        return "Die Abfrage lief, liefert aber keine Tabelle."
    mehr = len(reihen) > DB_ZEILEN
    reihen = reihen[:DB_ZEILEN]
    kopf = " | ".join(spalten)
    text = "\n".join(" | ".join(("" if w is None else str(w))[:80] for w in r)
                     for r in reihen)
    return (f"{len(reihen)} Zeile(n)"
            + (f" (bei {DB_ZEILEN} abgeschnitten - grenze die Abfrage ein "
               f"oder zaehle mit COUNT(*))" if mehr else "") + ":\n"
            + kopf + "\n" + "-" * min(len(kopf), 100) + "\n" + text
            + "\nDiese Werte stammen aus der Datenbank. Nenne keine anderen.")


# ── Werkstatt: schreiben, aendern, ausprobieren ───────────────────────────
#
# Neu am 18.09.2026. Bis dahin waren alle Werkzeuge lesend, und damit war das
# Modell bei Programmieraufgaben blind: es konnte Code ausgeben, ihn aber
# nicht ausprobieren. Ohne Ausprobieren ist der zweite Versuch nicht besser
# als der erste - daran haengt, ob lange Bedenkzeit ueberhaupt etwas
# einbringt. Auftrag #33 ("mache das neue .zip Projekt lauffaehig") lieferte
# darum 279 Token Vermutung statt eines laufenden Programms.
#
# Geschrieben wird nur in die Werkstatt, gelesen weiterhin im ganzen
# Quellbaum: vorhandenen Code als Vorlage lesen ja, veraendern nein.
# /home/gh/batch-poller.py ist das Programm, das den Auftrag gerade
# ausfuehrt; ein Schreibrecht darauf waere Umbau am eigenen Fahrwerk
# waehrend der Fahrt.
WERKSTATT = "/home/gh/werkstatt"
_auftragsordner = None      # je Auftrag von mit_werkzeugen gesetzt
BWRAP = "/usr/bin/bwrap"


def werkstatt() -> str:
    """Der Ordner, in dem der laufende Auftrag schreiben darf.

    Je Auftrag ein eigener Unterordner: zwei Auftraege sollen sich nicht
    gegenseitig die Dateien umschreiben, und hinterher soll nachvollziehbar
    bleiben, welcher Auftrag was erzeugt hat."""
    p = os.path.join(WERKSTATT, _auftragsordner) if _auftragsordner else WERKSTATT
    os.makedirs(p, exist_ok=True)
    return p


def _werkstatt_ziel(pfad: str) -> tuple[str, str]:
    """Prueft, dass ein Pfad in der Werkstatt bleibt. Der zweite Rueckgabewert
    ist die Begruendung, falls nicht - realpath faengt dabei auch den
    Umweg ueber ".." und ueber einen Verweis nach draussen."""
    w = os.path.realpath(werkstatt())
    ziel = os.path.realpath(os.path.join(w, (pfad or "").lstrip("/")))
    if ziel != w and not ziel.startswith(w + os.sep):
        return "", (f"Abgelehnt: {pfad} zeigt aus der Werkstatt heraus. "
                    f"Schreiben darfst du nur unterhalb von {w}.")
    if ziel == w:
        return "", "Abgelehnt: das ist der Ordner selbst, kein Dateiname."
    return ziel, ""


def _syntaxurteil(pfad: str, inhalt: str) -> str:
    """Uebersetzt Python-Quelltext probeweise, ohne ihn auszufuehren.

    compile() fuehrt nichts aus, kostet Millisekunden und faengt den
    haeufigsten Fehler sofort ab - die fehlende Klammer, die sonst erst der
    Testlauf Minuten spaeter meldet."""
    if not pfad.endswith(".py"):
        return ""
    try:
        compile(inhalt, pfad, "exec")
        return "\nSyntax: uebersetzt fehlerfrei."
    except SyntaxError as e:
        return (f"\nSYNTAXFEHLER in Zeile {e.lineno}: {e.msg}\n"
                f"Die Datei ist geschrieben, aber so nicht lauffaehig. "
                f"Berichtige sie mit datei_aendern.")
    except ValueError as e:
        return f"\nNicht uebersetzbar: {e}"


def werkstatt_liste() -> str:
    """Zaehlt auf, was in der Werkstatt liegt - mit Groesse aus dem
    Dateisystem, damit keine Datei behauptet wird, die es nicht gibt."""
    w = os.path.realpath(werkstatt())
    zeilen = []
    for wurzel, _, dateien in os.walk(w):
        for d in sorted(dateien):
            p = os.path.join(wurzel, d)
            try:
                zeilen.append(f"{os.path.relpath(p, w)}  "
                              f"{os.path.getsize(p)} Bytes")
            except OSError:
                pass
    if not zeilen:
        return f"Die Werkstatt {w} ist leer - du hast noch nichts abgelegt."
    return (f"In {w} liegen {len(zeilen)} Datei(en):\n"
            + "\n".join(sorted(zeilen)[:200]))


def datei_schreiben(pfad: str, inhalt: str) -> str:
    """Legt eine Datei in der Werkstatt ab und meldet, was wirklich drinsteht.

    Zeilen und Bytes kommen aus dem Dateisystem, nicht aus dem Auftrag -
    derselbe Grund wie bei datei_speichern: ein Werkzeug, das nur "ok" sagt,
    verleitet zu Erfolgsmeldungen ohne Deckung."""
    if not inhalt:
        return ("Abgelehnt: kein Inhalt uebergeben. Soll die Datei wirklich "
                "leer sein, schreibe eine Kommentarzeile hinein.")
    if len(inhalt) > 400_000:
        return f"Abgelehnt: {len(inhalt)} Zeichen sind zu viel fuer eine Datei."
    ziel, fehler = _werkstatt_ziel(pfad)
    if fehler:
        return fehler
    try:
        os.makedirs(os.path.dirname(ziel), exist_ok=True)
        with open(ziel, "w") as f:
            f.write(inhalt)
    except OSError as e:
        return f"Nicht geschrieben: {e}"
    kurz = os.path.relpath(ziel, os.path.realpath(QUELLEN))
    zeilen = inhalt.count("\n") + 1
    return (f"Geschrieben: {ziel}\n"
            f"{os.path.getsize(ziel)} Bytes, {zeilen} Zeilen\n"
            f'Wieder einlesen mit datei_lesen(pfad="{kurz}"), ausprobieren '
            f'mit test_lauf(datei="{os.path.relpath(ziel, os.path.realpath(werkstatt()))}").'
            f"{_syntaxurteil(ziel, inhalt)}")


def datei_aendern(pfad: str, suchen: str, ersetzen: str = "",
                  alle: bool = False) -> str:
    """Ersetzt eine Textstelle in einer Werkstattdatei.

    Genaue Zeichenkette statt Zeilennummer oder Diff: ein 30B-Modell zaehlt
    Zeilen unzuverlaessig, und ein unified diff, der um eine Zeile verrutscht,
    ist stillschweigend falsch. Kommt die Stelle nicht genau einmal vor,
    passiert nichts und das Werkzeug sagt warum - ein ehrliches "nicht
    eindeutig" ist besser als eine Ersetzung an der falschen Stelle."""
    if not suchen:
        return ("Abgelehnt: ohne 'suchen' weiss ich nicht, was ersetzt werden "
                "soll. Fuer eine neue Datei nimm datei_schreiben.")
    ziel, fehler = _werkstatt_ziel(pfad)
    if fehler:
        return fehler
    if not os.path.isfile(ziel):
        return f"{pfad} gibt es in der Werkstatt nicht. {werkstatt_liste()}"
    try:
        with open(ziel, errors="replace") as f:
            alt = f.read()
    except OSError as e:
        return f"{pfad} nicht lesbar: {e}"

    n = alt.count(suchen)
    if n == 0:
        return (f"Nicht geaendert: die Stelle kommt in {pfad} nicht vor. Lies "
                f"die Datei mit datei_lesen und nimm den Wortlaut von dort - "
                f"auf Leerzeichen und Einrueckung kommt es an.")
    if n > 1 and not alle:
        return (f"Nicht geaendert: die Stelle kommt {n} mal vor. Gib mehr "
                f"Zusammenhang mit, damit sie eindeutig ist, oder setze "
                f"alle=true, wenn wirklich alle {n} Stellen gemeint sind.")
    neu = (alt.replace(suchen, ersetzen) if alle
           else alt.replace(suchen, ersetzen, 1))
    try:
        with open(ziel, "w") as f:
            f.write(neu)
    except OSError as e:
        return f"Nicht geschrieben: {e}"

    stelle = neu.find(ersetzen) if ersetzen else max(0, alt.find(suchen))
    auszug = neu[max(0, stelle - 200):stelle + len(ersetzen) + 200]
    return (f"Geaendert: {ziel}, {n if alle else 1} Stelle(n), jetzt "
            f"{os.path.getsize(ziel)} Bytes.\n"
            f"Umgebung der Aenderung:\n...{auszug}..."
            f"{_syntaxurteil(ziel, neu)}")


# Nur diese Arten sind moeglich. Eine freie Befehlszeile waere ein Fernstart
# beliebiger Befehle: der Auftragstext kommt ueber eine offene
# HTTP-Schnittstelle herein. pytest steht bewusst dabei, obwohl es fehlt -
# das Modell greift danach, und die Antwort soll es ehrlich weiterschicken
# statt das Werkzeug wortlos zu verweigern.
PRUEFARTEN = {
    "python":   lambda d, a: ["python3", d, *a],
    "unittest": lambda d, a: ["python3", "-m", "unittest", "discover", "-v",
                              "-s", ".", "-p", d or "test*.py"],
    "pytest":   lambda d, a: ["python3", "-m", "pytest", "-q"] + ([d] if d else []),
    "syntax":   lambda d, a: ["python3", "-m", "py_compile", d],
    "shell":    lambda d, a: ["bash", d, *a],
}


def _einzaeunung(argv: list) -> list:
    """Baut den bubblewrap-Aufruf: eigener Namensraum, kein Netz, nur die
    Werkstatt beschreibbar.

    --unshare-all nimmt auch das Netz weg: ein Testlauf soll rechnen, nicht
    nachladen und nicht hinaustelefonieren. /usr liegt nur lesend drin, /tmp
    ist ein leerer tmpfs, beschreibbar ist allein /werk. --die-with-parent
    sorgt dafuer, dass beim Zeitabbruch auch die Kindprozesse gehen, und
    --new-session verhindert das Zurueckschreiben in das Terminal des
    Pollers."""
    return [BWRAP,
            "--unshare-all", "--die-with-parent", "--new-session",
            "--ro-bind", "/usr", "/usr",
            "--symlink", "usr/lib", "/lib",
            "--symlink", "usr/lib64", "/lib64",
            "--symlink", "usr/bin", "/bin",
            "--symlink", "usr/sbin", "/sbin",
            "--ro-bind-try", "/etc/alternatives", "/etc/alternatives",
            "--ro-bind-try", "/etc/localtime", "/etc/localtime",
            "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
            "--bind", werkstatt(), "/werk", "--chdir", "/werk",
            "--setenv", "HOME", "/werk",
            "--setenv", "PATH", "/usr/bin:/bin",
            "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
            "--setenv", "LC_ALL", "C.UTF-8",
            "--"] + argv


def test_lauf(datei: str = "", art: str = "python", argumente: str = "",
              zeitgrenze: int = 0) -> str:
    """Fuehrt eine Werkstattdatei eingezaeunt aus und meldet Rueckgabewert und
    Ausgabe im Wortlaut.

    Das ist das Gegenstueck zum Schreiben: erst hier entscheidet sich, ob der
    Code laeuft. Der Rueckgabewert steht ungeschminkt in der Antwort, damit
    ein Fehlschlag nicht als Erfolg gemeldet werden kann. Von Ausgabe und
    Fehlerkanal kommt das Ende zurueck, nicht der Anfang: dort steht die
    Fehlermeldung, waehrend am Anfang oft nur Fortschrittszeilen stehen."""
    import shlex
    import subprocess

    if art not in PRUEFARTEN:
        return (f"Unbekannte Art {art!r}. Moeglich: "
                f"{', '.join(sorted(PRUEFARTEN))}.")
    if not os.path.exists(BWRAP):
        return ("Kein Testlauf: bubblewrap fehlt auf diesem Rechner. Ohne "
                "Einzaeunung wird hier nichts ausgefuehrt.")
    if art in ("python", "syntax", "shell") and not datei:
        return (f"Fuer art={art} brauche ich eine Datei aus der Werkstatt. "
                f"{werkstatt_liste()}")
    if datei:
        ziel, fehler = _werkstatt_ziel(datei)
        if fehler:
            return fehler
        if art != "unittest" and not os.path.isfile(ziel):
            return f"{datei} gibt es nicht. {werkstatt_liste()}"
        datei = os.path.relpath(ziel, os.path.realpath(werkstatt()))
    try:
        zusatz = shlex.split(argumente or "")
    except ValueError as e:
        return f"Argumente nicht lesbar: {e}"
    grenze = max(5, min(PRUEF_ZEIT_S, int(zeitgrenze or PRUEF_ZEIT_S)))

    innen = PRUEFARTEN[art](datei, zusatz)
    t0 = time.time()
    abbruch = ""
    try:
        p = subprocess.run(_einzaeunung(innen), capture_output=True, text=True,
                           timeout=grenze, start_new_session=True)
        rc, aus, err = p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired as e:
        rc = None
        aus = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        err = e.stderr.decode(errors="replace") if isinstance(e.stderr, bytes) else (e.stderr or "")
        abbruch = (f"\nABGEBROCHEN nach {grenze} s. Entweder rechnet der Code "
                   f"zu lange, oder er wartet auf eine Eingabe, die es in der "
                   f"Einzaeunung nicht gibt.")
    except Exception as e:
        return f"Testlauf nicht moeglich: {e}"

    urteil = ("laeuft durch, Rueckgabewert 0" if rc == 0 else
              "ABGEBROCHEN, kein Rueckgabewert" if rc is None else
              f"FEHLGESCHLAGEN, Rueckgabewert {rc}")
    hinweis = ""
    if "No module named pytest" in (err or ""):
        hinweis = ('\nHinweis: pytest ist hier nicht installiert. Nimm '
                   'art="unittest" - das gehoert zur Standardbibliothek.')
    return (f"{' '.join(innen)} - eingezaeunt, ohne Netz, {time.time()-t0:.1f} s: "
            f"{urteil}\n"
            f"--- Ausgabe ---\n{(aus or '')[-PRUEF_AUSGABE:] or '(leer)'}\n"
            f"--- Fehlerkanal ---\n{(err or '')[-PRUEF_AUSGABE:] or '(leer)'}"
            f"{abbruch}{hinweis}\n"
            f"Rueckgabewert und Ausgabe stammen vom Betriebssystem. Ist er "
            f"nicht 0, ist der Code nicht fertig: berichtige ihn und lauf "
            f"erneut, statt den Fehler nur zu beschreiben.")


WERKZEUGE = nw.WERKZEUGE + [
    {"type": "function", "function": {
        "name": "wissen_suchen",
        "description": "Durchsucht die Wissensbasis dieser Anlage "
                       "(Quelltexte, Notizen, Host- und Schemabeschreibungen) "
                       "- derselbe Bestand wie im Vektorspeicher des lokalen "
                       "MCP-Servers. Erste Wahl bei allem, was dieses Haus "
                       "betrifft, noch vor jeder Websuche.",
        "parameters": {"type": "object", "properties": {
            "frage": {"type": "string",
                      "description": "Frage in eigenen Worten, z. B. 'wie "
                                     "wird die Heizung ausgelesen'"},
            "n": {"type": "integer", "description": "Anzahl Treffer, 1 bis 10"},
            "quelle": {"type": "string",
                       "description": "nur diese Quelle, z. B. notizen"}},
            "required": ["frage"]}}},
    {"type": "function", "function": {
        "name": "db_frage",
        "description": "Stellt eine lesende SQL-Abfrage an wagodb (nur "
                       "SELECT/SHOW/DESCRIBE, eine Anweisung, hoechstens 200 "
                       "Zeilen). Fuer Zahlen, Listen und Zeitreihen. Mit SHOW "
                       "TABLES und DESCRIBE findest du das Schema.",
        "parameters": {"type": "object", "properties": {
            "sql": {"type": "string", "description": "die Abfrage"}},
            "required": ["sql"]}}},
    {"type": "function", "function": {
        "name": "datei_lesen",
        "description": "Liest eine Datei unterhalb von /home/gh, z. B. "
                       "batch-poller.py. Ist der Text abgeschnitten, mit ab= "
                       "weiterlesen.",
        "parameters": {"type": "object", "properties": {
            "pfad": {"type": "string", "description": "z. B. batch-poller.py"},
            "ab": {"type": "integer", "description": "Zeichenposition"}},
            "required": ["pfad"]}}},
    {"type": "function", "function": {
        "name": "diagramm_erstellen",
        "description": "Rendert Graphviz-Quelltext (digraph { ... }) zu einer "
                       "PDF-Datei im Webordner. Meldet Uebersetzungsfehler im "
                       "Wortlaut zurueck.",
        "parameters": {"type": "object", "properties": {
            "dot": {"type": "string",
                    "description": "vollstaendiger Graphviz-Quelltext"},
            "name": {"type": "string", "description": "Dateiname, z. B. flowchart.pdf"}},
            "required": ["dot"]}}},
    {"type": "function", "function": {
        "name": "datei_speichern",
        "description": "Laedt eine Adresse vollstaendig herunter und legt sie "
                       "als Datei ab. Nimm das fuer Auftraege wie "
                       "'beschaffe', 'lade herunter', 'sichere' - hole_seite "
                       "liefert nur einen Ausschnitt und taugt dafuer nicht.",
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string"},
            "name": {"type": "string", "description": "Dateiname, optional"},
            "erwartet": {"type": "string",
                         "description": "Wortfolge, die im richtigen Werk "
                                        "vorkommen muss - z. B. ein Titel oder "
                                        "eine bekannte Zeile. Das Werkzeug "
                                        "prueft es und sagt dir, ob es passt."}},
            "required": ["url", "erwartet"]}}},
    {"type": "function", "function": {
        "name": "wissenschaft_suchen",
        "description": "Sucht in Lehrbuechern und Fachliteratur statt im "
                       "offenen Netz. Deutsche Begriffe werden vor der Suche "
                       "ins Englische uebersetzt.",
        "parameters": {"type": "object", "properties": {
            "begriff": {"type": "string"},
            "art": {"type": "string",
                    "description": "alles | buecher | studien | medizin | preprints"}},
            "required": ["begriff"]}}},
    {"type": "function", "function": {
        "name": "zeitung_suchen",
        "description": "Durchsucht den Volltext aller Ausgaben des Toelzer "
                       "Kurier (14.02.2026 bis 28.08.2026). Erste Wahl bei "
                       "regionalem Bezug.",
        "parameters": {"type": "object", "properties": {
            "begriff": {"type": "string"},
            "von": {"type": "string", "description": "ab YYYY-MM-DD"},
            "bis": {"type": "string", "description": "bis YYYY-MM-DD"}},
            "required": ["begriff"]}}},
    {"type": "function", "function": {
        "name": "datei_schreiben",
        "description": "Legt eine Datei in der Werkstatt ab - der einzige "
                       "Ort, an dem du schreiben darfst. Meldet Zeilen, "
                       "Bytes und bei .py das Urteil des Uebersetzers.",
        "parameters": {"type": "object", "properties": {
            "pfad": {"type": "string",
                     "description": "Name in der Werkstatt, z. B. loesung.py"},
            "inhalt": {"type": "string",
                       "description": "vollstaendiger Dateiinhalt"}},
            "required": ["pfad", "inhalt"]}}},
    {"type": "function", "function": {
        "name": "datei_aendern",
        "description": "Ersetzt eine Textstelle in einer Werkstattdatei. "
                       "Die Stelle muss genau einmal vorkommen, sonst "
                       "passiert nichts und du erfaehrst warum.",
        "parameters": {"type": "object", "properties": {
            "pfad": {"type": "string"},
            "suchen": {"type": "string",
                       "description": "Wortlaut wie in der Datei, mit "
                                      "Einrueckung"},
            "ersetzen": {"type": "string",
                         "description": "neuer Wortlaut; leer loescht die "
                                        "Stelle"},
            "alle": {"type": "boolean",
                     "description": "true ersetzt jedes Vorkommen"}},
            "required": ["pfad", "suchen"]}}},
    {"type": "function", "function": {
        "name": "test_lauf",
        "description": "Fuehrt eine Werkstattdatei eingezaeunt und ohne Netz "
                       "aus und liefert Rueckgabewert, Ausgabe und "
                       "Fehlerkanal. Erst das beweist, dass der Code laeuft.",
        "parameters": {"type": "object", "properties": {
            "datei": {"type": "string",
                      "description": "Datei in der Werkstatt, z. B. loesung.py"},
            "art": {"type": "string",
                    "description": "python | unittest | syntax | shell "
                                   "(pytest ist nicht installiert)"},
            "argumente": {"type": "string",
                          "description": "Befehlszeilenargumente, optional"},
            "zeitgrenze": {"type": "integer",
                           "description": "Sekunden, hoechstens 120"}},
            "required": []}}},
    {"type": "function", "function": {
        "name": "werkstatt_liste",
        "description": "Zeigt, welche Dateien in der Werkstatt liegen.",
        "parameters": {"type": "object", "properties": {}, "required": []}}},
]

AUSFUEHRUNG = {
    "datei_lesen": lambda a: datei_lesen(a.get("pfad", ""),
                                         int(a.get("ab") or 0)),
    "diagramm_erstellen": lambda a: diagramm_erstellen(a.get("dot", ""),
                                                       a.get("name", "flowchart.pdf")),
    "datei_speichern": lambda a: datei_speichern(a.get("url", ""),
                                                 a.get("name", ""),
                                                 a.get("erwartet", "")),
    "suche_web": lambda a: nw.suche_web(a.get("begriff", "")),
    "hole_seite": lambda a: nw.hole_seite(a.get("url", ""),
                                          ab=int(a.get("ab") or 0)),
    "wissenschaft_suchen": lambda a: wissenschaft_suchen(a.get("begriff", ""),
                                                         a.get("art", "alles")),
    "zeitung_suchen": lambda a: zeitung_suchen(a.get("begriff", ""),
                                               a.get("von", ""), a.get("bis", "")),
    "datei_schreiben": lambda a: datei_schreiben(a.get("pfad", ""),
                                                 a.get("inhalt", "")),
    "datei_aendern": lambda a: datei_aendern(a.get("pfad", ""),
                                             a.get("suchen", ""),
                                             a.get("ersetzen", "") or "",
                                             bool(a.get("alle"))),
    "test_lauf": lambda a: test_lauf(a.get("datei", "") or "",
                                     a.get("art", "python") or "python",
                                     a.get("argumente", "") or "",
                                     int(a.get("zeitgrenze") or 0)),
    "werkstatt_liste": lambda a: werkstatt_liste(),
    "wissen_suchen": lambda a: wissen_suchen(a.get("frage", ""),
                                             int(a.get("n") or 5),
                                             a.get("quelle", "") or ""),
    "db_frage": lambda a: db_frage(a.get("sql", "")),
}


def _geschaetzte_token(nachrichten: list) -> int:
    """Groben Umfang schaetzen, ohne den Tokenizer zu bemuehen: rund 3,5
    Zeichen je Token bei deutschem Text und Quelltext. Die Schaetzung darf
    danebenliegen, sie entscheidet nur, wann gekuerzt wird."""
    z = 0
    for m in nachrichten:
        z += len(str(m.get("content") or ""))
        for a in (m.get("tool_calls") or []):
            z += len(str(a.get("function", {}).get("arguments") or ""))
    return int(z / 3.5)


def _kontext_kuerzen(nachrichten: list, notiz) -> list:
    """Verkuerzt alte Werkzeugergebnisse, wenn der Kontext zu voll wird.

    Gekuerzt wird erst an der Grenze und nicht in jeder Runde: jede Aenderung
    an bereits gesendeten Nachrichten wirft den Prefix-Cache des llama-server
    weg, und alles neu einlesen kostet bei rund 40 Token/s Promptdurchsatz
    Minuten. Die letzten FRISCHE_RUNDEN Ergebnisse bleiben vollstaendig - an
    denen wird gerade gearbeitet; alles Aeltere schrumpft auf eine Zeile, die
    sagt, was dort stand."""
    if _geschaetzte_token(nachrichten) <= KONTEXT_GRENZE:
        return nachrichten
    stellen = [i for i, m in enumerate(nachrichten) if m.get("role") == "tool"]
    frisch = set(stellen[-FRISCHE_RUNDEN:])
    gekuerzt = 0
    for i in stellen:
        if i in frisch:
            continue
        inhalt = nachrichten[i].get("content") or ""
        if inhalt.startswith("[gekuerzt:"):
            continue
        nachrichten[i]["content"] = (
            f"[gekuerzt: {nachrichten[i].get('name', '?')} lieferte "
            f"{len(inhalt)} Zeichen, der Platz war gebraucht. Anfang: "
            f"{inhalt[:200]} ...]")
        gekuerzt += 1
    if gekuerzt:
        notiz(f"Kontext gekuerzt: {gekuerzt} aeltere Werkzeugergebnisse auf "
              f"je eine Zeile, jetzt rund {_geschaetzte_token(nachrichten)} "
              f"Token")
    return nachrichten


def mit_werkzeugen(prompt_text: str, system_prompt: str, url: str,
                   model_id: str, protokoll=None, job_id=None) -> dict:
    """Fuehrt einen Auftrag aus und laesst das Modell dabei nachschlagen.

    Gibt dieselbe Struktur zurueck wie run_local im Poller, damit der Aufrufer
    nichts weiter wissen muss. protokoll(text) wird je Werkzeugaufruf gerufen -
    der Poller haengt das an das Ergebnis, damit im Job sichtbar bleibt, worauf
    sich die Antwort stuetzt."""
    def notiz(t: str) -> None:
        if protokoll:
            protokoll(t)

    # Eigener Werkstattordner je Auftrag, sofern der Poller die Nummer
    # mitgibt. Ohne Nummer schreiben alle in denselben Ordner - das ist der
    # Stand von vorher und bleibt zulaessig, damit ein alter Aufruf nicht
    # scheitert.
    global _auftragsordner
    _auftragsordner = f"job{job_id}" if job_id else None

    nachrichten = [
        {"role": "system", "content": (system_prompt or "") + "\n\n" + HINWEIS},
        {"role": "user", "content": prompt_text},
    ]
    ein = aus = 0
    beginn = time.time()
    grund = f"{MAX_RUNDEN} Runden aufgebraucht"
    # Was schon gefragt wurde, mit der Runde, in der es gefragt wurde.
    gefragt = {}
    leerlauf = 0

    for runde in range(MAX_RUNDEN):
        # Die Zeit ist die eigentliche Grenze, nicht die Rundenzahl. Bleibt
        # weniger als eine Minute, lohnt keine weitere Runde - dann lieber
        # ordentlich abschliessen als mitten im Werkzeugaufruf auslaufen.
        rest = ZEITBUDGET_S - (time.time() - beginn)
        if rest < 60:
            grund = (f"Zeitbudget von {ZEITBUDGET_S} s nach {runde} Runden "
                     f"erschoepft")
            notiz(grund)
            break
        antwort, i, o = _anfragen(nachrichten, url, model_id, mit_tools=True,
                                  frist=min(ANFRAGE_FRIST, int(rest)))
        ein += i
        aus += o
        if antwort is None:
            return {"result": "(Modell nicht erreichbar)", "in_tok": ein,
                    "out_tok": aus, "cache_tok": 0, "cost": 0.0}

        aufrufe = antwort.get("tool_calls") or []
        if not aufrufe:
            return {"result": (antwort.get("content") or "").strip(),
                    "in_tok": ein, "out_tok": aus, "cache_tok": 0, "cost": 0.0}

        nachrichten.append({k: v for k, v in antwort.items()
                            if k in ("role", "content", "tool_calls")})
        for aufruf in aufrufe:
            name = aufruf.get("function", {}).get("name", "?")
            try:
                args = json.loads(aufruf["function"].get("arguments") or "{}")
            except (json.JSONDecodeError, KeyError):
                args = {}
            # Dieselbe Frage zweimal: nicht ausfuehren, sondern
            # widersprechen. Ein Werkzeug ist keine Wuenschelrute - wer
            # zehnmal dasselbe fragt, bekommt zehnmal dasselbe. Ausgenommen
            # sind die Werkzeuge, bei denen eine Wiederholung sinnvoll ist:
            # nach einer Aenderung ist derselbe Testlauf eine neue Frage.
            unterschrift = (name, json.dumps(args, sort_keys=True,
                                             ensure_ascii=False)[:2000])
            wieder = gefragt.get(unterschrift)
            if wieder is not None and name not in ("test_lauf",
                                                   "werkstatt_liste",
                                                   "datei_lesen"):
                leerlauf += 1
                ergebnis = (
                    f"Diesen Aufruf hattest du in Runde {wieder} schon, "
                    f"Wort fuer Wort - das Ergebnis ist dasselbe und steht "
                    f"weiter oben. Frage etwas anderes, oder antworte jetzt "
                    f"aus dem, was du hast. Sagt die Quelle nichts dazu, "
                    f"dann ist das die Antwort: sie sagt nichts dazu.")
                notiz(f"[{runde+1}] {name} - Wiederholung von Runde {wieder}, "
                      f"nicht ausgefuehrt ({leerlauf}. in Folge)")
                nachrichten.append({"role": "tool",
                                    "tool_call_id": aufruf.get("id", name),
                                    "name": name,
                                    "content": ergebnis})
                continue
            gefragt[unterschrift] = runde + 1
            leerlauf = 0

            t0 = time.time()
            try:
                ergebnis = str(AUSFUEHRUNG[name](args))
            except nw.Verweigert as e:
                ergebnis = f"Abruf nicht ausgefuehrt: {e}"
            except KeyError:
                ergebnis = f"unbekanntes Werkzeug {name}"
            except Exception as e:
                ergebnis = f"fehlgeschlagen: {e}"
            kurz = ", ".join(f"{k}={str(v)[:70]}" for k, v in args.items())
            notiz(f"[{runde+1}] {name}({kurz}) -> {len(ergebnis)} Zeichen "
                  f"in {time.time()-t0:.1f} s")
            nachrichten.append({"role": "tool",
                                "tool_call_id": aufruf.get("id", name),
                                "name": name,
                                "content": ergebnis[:MAX_ERGEBNIS]})

        if leerlauf >= WIEDERHOLUNGEN:
            grund = (f"{leerlauf} Wiederholungen in Folge nach {runde+1} "
                     f"Runden - kein Fortschritt mehr")
            notiz(grund)
            break

        nachrichten = _kontext_kuerzen(nachrichten, notiz)

    # Runden oder Zeit aufgebraucht: Werkzeuge wegnehmen und antworten lassen,
    # statt den Auftrag ohne Ergebnis zurueckzugeben.
    notiz(f"Schluss - {grund}. Antwort aus dem bisher Erarbeiteten")
    nachrichten.append({"role": "user", "content":
                        "Genug nachgeschlagen. Antworte jetzt aus dem, was du "
                        "gelesen hast, und sage offen, was offen blieb. Hast "
                        "du an Code gearbeitet, nenne den Pfad in der "
                        "Werkstatt und den letzten Rueckgabewert von "
                        "test_lauf - auch wenn er nicht 0 war."})
    letzte, i, o = _anfragen(nachrichten, url, model_id, mit_tools=False)
    return {"result": ((letzte or {}).get("content") or "(keine Antwort)").strip(),
            "in_tok": ein + i, "out_tok": aus + o, "cache_tok": 0, "cost": 0.0}


# Ein llama-server im eigenen Netz braucht keine Anmeldung, eine gemietete
# GPU sehr wohl: sie steht oeffentlich im Netz und laeuft darum mit
# --api-key. Damit dieselbe Zeile in llm_models beide Faelle bedienen kann,
# geht der Token immer mit, wenn es ihn gibt - ein lokaler Server ignoriert
# ihn einfach.
TOKENDATEI = "/home/gh/.config/llm_fern/api_key"


def _kopfzeilen() -> dict:
    kopf = {"Content-Type": "application/json"}
    try:
        t = open(TOKENDATEI).read().strip()
        if t:
            kopf["Authorization"] = f"Bearer {t}"
    except OSError:
        pass
    return kopf


def _anfragen(nachrichten: list, url: str, model_id: str,
              mit_tools: bool, frist: int = 0) -> tuple[dict | None, int, int]:
    # 4000 statt 1200: ein vollstaendiges Graphviz-Diagramm als Aufrufargument
    # braucht mehr. Am 29.08.2026 brach die Erzeugung bei 1262 Token ab, das
    # JSON des Werkzeugaufrufs blieb unvollstaendig und kam leer an.
    koerper = {"model": model_id, "messages": nachrichten,
               "temperature": 0.3, "max_tokens": 4000}
    if mit_tools:
        koerper["tools"] = WERKZEUGE
        koerper["tool_choice"] = "auto"
    req = urllib.request.Request(url, data=json.dumps(koerper).encode(),
                                 headers=_kopfzeilen(), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=frist or ANFRAGE_FRIST) as r:
            d = json.load(r)
    except Exception as e:
        print(f"llama-server: {e}", file=sys.stderr)
        return None, 0, 0
    u = d.get("usage", {})
    return (d["choices"][0]["message"], u.get("prompt_tokens", 0),
            u.get("completion_tokens", 0))
