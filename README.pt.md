<div align="center">

# ☁️ Cloud Cottage · Clarise's Personal Website

A cabana digital de uma pessoa: página pessoal + painel de cluster + mural, em um único arquivo Python

[简体中文](https://github.com/Clariseprime/clarise-website/blob/main/README.md#readme) · [English](https://github.com/Clariseprime/clarise-website/blob/main/README.en.md#readme) · [Español](https://github.com/Clariseprime/clarise-website/blob/main/README.es.md#readme) · [Português](https://github.com/Clariseprime/clarise-website/blob/main/README.pt.md#readme) · [Русский](https://github.com/Clariseprime/clarise-website/blob/main/README.ru.md#readme) · [Deutsch](https://github.com/Clariseprime/clarise-website/blob/main/README.de.md#readme) · [日本語](https://github.com/Clariseprime/clarise-website/blob/main/README.ja.md#readme) · [Français](https://github.com/Clariseprime/clarise-website/blob/main/README.fr.md#readme)

[**⬇️ Versões**](https://github.com/Clariseprime/clarise-website/releases/latest)

</div>

---

## ✨ O que é isto?

Código completo do site pessoal de Clarise. Sem frameworks nem dependências: só a biblioteca padrão do Python. Também é o painel dos seus 8 servidores pelo mundo.

## 🚀 Recursos

- **Início** — colagem de revista, reflexo na água, calendário lunar
- **Servidores** — globo 3D, saúde, topologia, tráfego
- **Mural** de mensagens
- **Modo duplo** — convidado (redigido) / dono (senha)
- **Vidro líquido** — navegação cápsula arrastável

## 🧭 Arquitetura

```mermaid
flowchart LR
    A[collect.py<br/>a cada 60 s] -->|status.json via SSH| B[Servidor web]
    B --> C[panel_api.py<br/>render + API]
    C --> D[panel_tls.py<br/>TLS + auth]
    D --> E[Convidado / Dono]
```

- `panel_api.py` — núcleo: render, API e todo o frontend embutido
- `panel_tls.py` — entrada TLS: sessão, redação para convidados
- `collect.py` — coletor de estado das máquinas

## 🚀 Executar

```bash
python3 panel_tls.py
```

> Edição pública: endereços, tokens e dados privados são placeholders.

## ❓ Perguntas frequentes

<details>
<summary><b>Por que sem framework?</b></summary>

Tráfego pequeno e ambientes mutáveis: só biblioteca padrão significa que qualquer máquina com Python roda, hoje e daqui a dez anos.
</details>

<details>
<summary><b>Convidado vs dono?</b></summary>

Convidado sem login vê início e globo redigido; dono com senha vê tudo. A redação é no servidor.
</details>

## 🗺 Roteiro

- [x] Início colagem e reflexo
- [x] Globo e painel de servidores
- [x] Modo duplo
- [ ] Mais seções para convidados
- [ ] Gestos móveis
- [ ] Página de retrospectiva anual
