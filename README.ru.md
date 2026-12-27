<div align="center">

# ☁️ Cloud Cottage · Clarise's Personal Website

Цифровой домик одного человека: личная страница + панель кластера + доска сообщений, в одном файле Python

[简体中文](https://github.com/Clariseprime/clarise-website/blob/main/README.md#readme) · [English](https://github.com/Clariseprime/clarise-website/blob/main/README.en.md#readme) · [Español](https://github.com/Clariseprime/clarise-website/blob/main/README.es.md#readme) · [Português](https://github.com/Clariseprime/clarise-website/blob/main/README.pt.md#readme) · [Русский](https://github.com/Clariseprime/clarise-website/blob/main/README.ru.md#readme) · [Deutsch](https://github.com/Clariseprime/clarise-website/blob/main/README.de.md#readme) · [日本語](https://github.com/Clariseprime/clarise-website/blob/main/README.ja.md#readme) · [Français](https://github.com/Clariseprime/clarise-website/blob/main/README.fr.md#readme)

[**⬇️ Релизы**](https://github.com/Clariseprime/clarise-website/releases/latest)

</div>

---

## ✨ Что это?

Полный исходник личного сайта Clarise. Без фреймворков и зависимостей: только стандартная библиотека Python. Это также панель его 8 серверов по всему миру.

## 🚀 Возможности

- **Главная** — журнальный коллаж, отражение в воде, лунный календарь
- **Серверы** — 3D-глобус, здоровье, топология, трафик
- **Доска сообщений**
- **Два режима** — гость (скрыто) / владелец (пароль)
- **Жидкое стекло** — перетаскиваемая капсула

## 🧭 Архитектура

```mermaid
flowchart LR
    A[collect.py<br/>каждые 60 с] -->|status.json по SSH| B[Веб-сервер]
    B --> C[panel_api.py<br/>рендер + API]
    C --> D[panel_tls.py<br/>TLS + авторизация]
    D --> E[Гость / Владелец]
```

- `panel_api.py` — ядро: рендер, API и весь встроенный фронтенд
- `panel_tls.py` — TLS-вход: сессия, скрытие для гостей
- `collect.py` — сборщик состояния машин

## 🚀 Запуск

```bash
python3 panel_tls.py
```

> Публичная версия: адреса, токены и личные данные — плейсхолдеры.

## ❓ Вопросы

<details>
<summary><b>Почему без фреймворка?</b></summary>

Малый трафик и меняющиеся среды: только стандартная библиотека — любая машина с Python запустит это и сегодня, и через десять лет.
</details>

<details>
<summary><b>Гость и владелец?</b></summary>

Гость без входа видит главную и скрытый глобус; владелец по паролю — всё. Скрытие на сервере.
</details>

## 🗺 Планы

- [x] Главная коллаж и отражение
- [x] Глобус и панель серверов
- [x] Два режима
- [ ] Больше разделов для гостей
- [ ] Мобильные жесты
- [ ] Годовой обзор
