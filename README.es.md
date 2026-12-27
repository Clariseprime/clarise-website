<div align="center">

# ☁️ Cloud Cottage · Clarise's Personal Website

La cabaña digital de una persona: página personal + panel de clúster + tablón, en un solo archivo Python

[简体中文](https://github.com/Clariseprime/clarise-website/blob/main/README.md#readme) · [English](https://github.com/Clariseprime/clarise-website/blob/main/README.en.md#readme) · [Español](https://github.com/Clariseprime/clarise-website/blob/main/README.es.md#readme) · [Português](https://github.com/Clariseprime/clarise-website/blob/main/README.pt.md#readme) · [Русский](https://github.com/Clariseprime/clarise-website/blob/main/README.ru.md#readme) · [Deutsch](https://github.com/Clariseprime/clarise-website/blob/main/README.de.md#readme) · [日本語](https://github.com/Clariseprime/clarise-website/blob/main/README.ja.md#readme) · [Français](https://github.com/Clariseprime/clarise-website/blob/main/README.fr.md#readme)

[**⬇️ Versiones**](https://github.com/Clariseprime/clarise-website/releases/latest)

</div>

---

## ✨ ¿Qué es esto?

Código completo del sitio personal de Clarise. Sin frameworks ni dependencias: solo la biblioteca estándar de Python. También es el panel de sus 8 servidores por el mundo.

## 🚀 Funciones

- **Inicio** — collage de revista, reflejo en el agua, calendario lunar
- **Servidores** — globo 3D, salud, topología, tráfico
- **Tablón** de mensajes
- **Doble modo** — invitado (redactado) / dueño (contraseña)
- **Cristal líquido** — navegación cápsula arrastrable

## 🧭 Arquitectura

```mermaid
flowchart LR
    A[collect.py<br/>cada 60 s] -->|status.json por SSH| B[Servidor web]
    B --> C[panel_api.py<br/>render + API]
    C --> D[panel_tls.py<br/>TLS + auth]
    D --> E[Invitado / Dueño]
```

- `panel_api.py` — núcleo: render, API y todo el frontend incrustado
- `panel_tls.py` — entrada TLS: sesión, redacción para invitados
- `collect.py` — recolector de estado de máquinas

## 🚀 Ejecutar

```bash
python3 panel_tls.py
```

> Edición pública: direcciones, tokens y datos privados son marcadores.

## ❓ Preguntas frecuentes

<details>
<summary><b>¿Por qué sin framework?</b></summary>

Tráfico pequeño y entornos cambiantes: solo biblioteca estándar significa que cualquier máquina con Python lo ejecuta, hoy y en diez años.
</details>

<details>
<summary><b>¿Invitado vs dueño?</b></summary>

Invitado sin login ve inicio y globo redactado; dueño con contraseña ve todo. La redacción es en el servidor.
</details>

## 🗺 Hoja de ruta

- [x] Inicio collage y reflejo
- [x] Globo y panel de servidores
- [x] Doble modo
- [ ] Más secciones para invitados
- [ ] Gestos móviles
- [ ] Página de resumen anual
