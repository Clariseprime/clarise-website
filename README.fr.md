<div align="center">

# ☁️ Cloud Cottage · Clarise's Personal Website

La cabane numérique d'une personne : page perso + panneau de cluster + babillard, dans un seul fichier Python

[简体中文](https://github.com/Clariseprime/clarise-website/blob/main/README.md#readme) · [English](https://github.com/Clariseprime/clarise-website/blob/main/README.en.md#readme) · [Español](https://github.com/Clariseprime/clarise-website/blob/main/README.es.md#readme) · [Português](https://github.com/Clariseprime/clarise-website/blob/main/README.pt.md#readme) · [Русский](https://github.com/Clariseprime/clarise-website/blob/main/README.ru.md#readme) · [Deutsch](https://github.com/Clariseprime/clarise-website/blob/main/README.de.md#readme) · [日本語](https://github.com/Clariseprime/clarise-website/blob/main/README.ja.md#readme) · [Français](https://github.com/Clariseprime/clarise-website/blob/main/README.fr.md#readme)

[**⬇️ Versions**](https://github.com/Clariseprime/clarise-website/releases/latest)

</div>

---

## ✨ Qu'est-ce que c'est ?

Le code complet du site personnel de Clarise. Aucun framework ni dépendance : bibliothèque standard Python uniquement. C'est aussi le panneau de ses 8 serveurs dans le monde.

## 🚀 Fonctionnalités

- **Accueil** — collage magazine, reflet sur l'eau, calendrier lunaire
- **Serveurs** — globe 3D, santé, topologie, trafic
- **Babillard**
- **Double mode** — invité (expurgé) / propriétaire (mot de passe)
- **Verre liquide** — capsule déplaçable

## 🧭 Architecture

```mermaid
flowchart LR
    A[collect.py<br/>toutes les 60 s] -->|status.json via SSH| B[Serveur web]
    B --> C[panel_api.py<br/>rendu + API]
    C --> D[panel_tls.py<br/>TLS + auth]
    D --> E[Invité / Propriétaire]
```

- `panel_api.py` — cœur : rendu, API et tout le frontend intégré
- `panel_tls.py` — entrée TLS : session, expurgation invité
- `collect.py` — collecteur d'état des machines

## 🚀 Exécuter

```bash
python3 panel_tls.py
```

> Édition publique : adresses, jetons et données privées sont des placeholders.

## ❓ FAQ

<details>
<summary><b>Pourquoi sans framework ?</b></summary>

Petit trafic, environnements changeants : la bibliothèque standard seule tourne sur toute machine avec Python, aujourd'hui et dans dix ans.
</details>

<details>
<summary><b>Invité vs propriétaire ?</b></summary>

L'invité sans connexion voit l'accueil et le globe expurgé ; le propriétaire avec mot de passe voit tout. Expurgation côté serveur.
</details>

## 🗺 Feuille de route

- [x] Collage d'accueil et reflet
- [x] Globe et panneau serveurs
- [x] Double mode
- [ ] Plus de sections invité
- [ ] Gestes mobiles
- [ ] Bilan annuel
