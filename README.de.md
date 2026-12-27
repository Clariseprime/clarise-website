<div align="center">

# ☁️ Cloud Cottage · Clarise's Personal Website

Die digitale Hütte einer Person: Homepage + Cluster-Panel + Nachrichtenbrett, in einer einzigen Python-Datei

[简体中文](https://github.com/Clariseprime/clarise-website/blob/main/README.md#readme) · [English](https://github.com/Clariseprime/clarise-website/blob/main/README.en.md#readme) · [Español](https://github.com/Clariseprime/clarise-website/blob/main/README.es.md#readme) · [Português](https://github.com/Clariseprime/clarise-website/blob/main/README.pt.md#readme) · [Русский](https://github.com/Clariseprime/clarise-website/blob/main/README.ru.md#readme) · [Deutsch](https://github.com/Clariseprime/clarise-website/blob/main/README.de.md#readme) · [日本語](https://github.com/Clariseprime/clarise-website/blob/main/README.ja.md#readme) · [Français](https://github.com/Clariseprime/clarise-website/blob/main/README.fr.md#readme)

[**⬇️ Releases**](https://github.com/Clariseprime/clarise-website/releases/latest)

</div>

---

## ✨ Was ist das?

Der komplette Quellcode von Clarises persönlicher Website. Keine Frameworks, keine Abhängigkeiten: nur Python-Standardbibliothek. Zugleich das Panel seiner 8 Server weltweit.

## 🚀 Funktionen

- **Startseite** — Magazin-Collage, Wasserspiegelung, Mondkalender
- **Server** — 3D-Globus, Zustand, Topologie, Traffic
- **Nachrichtenbrett**
- **Doppelmodus** — Gast (redigiert) / Besitzer (Passwort)
- **Liquid Glass** — ziehbare Kapsel-Navigation

## 🧭 Architektur

```mermaid
flowchart LR
    A[collect.py<br/>alle 60 s] -->|status.json per SSH| B[Webserver]
    B --> C[panel_api.py<br/>Render + API]
    C --> D[panel_tls.py<br/>TLS + Auth]
    D --> E[Gast / Besitzer]
```

- `panel_api.py` — Kern: Render, API und gesamtes eingebettetes Frontend
- `panel_tls.py` — TLS-Einstieg: Sitzung, Gast-Redaktion
- `collect.py` — Sammler für Maschinenzustände

## 🚀 Ausführen

```bash
python3 panel_tls.py
```

> Öffentliche Ausgabe: Adressen, Tokens und private Daten sind Platzhalter.

## ❓ FAQ

<details>
<summary><b>Warum kein Framework?</b></summary>

Wenig Traffic, wechselnde Umgebungen: Nur Standardbibliothek heißt, jede Maschine mit Python läuft es — heute und in zehn Jahren.
</details>

<details>
<summary><b>Gast vs. Besitzer?</b></summary>

Gäste ohne Login sehen Startseite und redigierten Globus; Besitzer mit Passwort alles. Redaktion serverseitig.
</details>

## 🗺 Roadmap

- [x] Startseiten-Collage und Spiegelung
- [x] Globus und Server-Panel
- [x] Doppelmodus
- [ ] Mehr Gast-Bereiche
- [ ] Mobile Gesten
- [ ] Jahresrückblick
