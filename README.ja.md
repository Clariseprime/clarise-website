<div align="center">

# ☁️ Cloud Cottage · Clarise's Personal Website

一人のデジタル小屋：個人ページ＋サーバークラスターパネル＋伝言板、Python ファイル1つに全部入り

[简体中文](https://github.com/Clariseprime/clarise-website/blob/main/README.md#readme) · [English](https://github.com/Clariseprime/clarise-website/blob/main/README.en.md#readme) · [Español](https://github.com/Clariseprime/clarise-website/blob/main/README.es.md#readme) · [Português](https://github.com/Clariseprime/clarise-website/blob/main/README.pt.md#readme) · [Русский](https://github.com/Clariseprime/clarise-website/blob/main/README.ru.md#readme) · [Deutsch](https://github.com/Clariseprime/clarise-website/blob/main/README.de.md#readme) · [日本語](https://github.com/Clariseprime/clarise-website/blob/main/README.ja.md#readme) · [Français](https://github.com/Clariseprime/clarise-website/blob/main/README.fr.md#readme)

[**⬇️ リリース**](https://github.com/Clariseprime/clarise-website/releases/latest)

</div>

---

## ✨ これは何？

Clarise の個人サイトの全ソース。フレームワークも依存関係もなし、Python 標準ライブラリのみ。世界中の8台のサーバーのパネルでもあります。

## 🚀 機能

- **ホーム** — 雑誌コラージュ、水面反射、旧暦
- **サーバー** — 3D地球儀、状態、トポロジー、トラフィック
- **伝言板**
- **デュアルモード** — ゲスト（秘匿）/ オーナー（パスワード）
- **リキッドグラス** — ドラッグ可能なカプセル

## 🧭 アーキテクチャ

```mermaid
flowchart LR
    A[collect.py<br/>60秒ごと] -->|SSHで status.json| B[Webサーバー]
    B --> C[panel_api.py<br/>レンダリング + API]
    C --> D[panel_tls.py<br/>TLS + 認証]
    D --> E[ゲスト / オーナー]
```

- `panel_api.py` — コア：レンダリング、API、埋め込みフロントエンド全部
- `panel_tls.py` — TLS入口：セッション、ゲスト秘匿
- `collect.py` — マシン状態コレクター

## 🚀 実行

```bash
python3 panel_tls.py
```

> 公開版：アドレス・トークン・個人データはプレースホルダーです。

## ❓ よくある質問

<details>
<summary><b>なぜフレームワークなし？</b></summary>

小規模トラフィックと変わる環境では、標準ライブラリのみが最強です。Python のあるマシンなら今日も10年後も動きます。
</details>

<details>
<summary><b>ゲストとオーナーの違い？</b></summary>

ゲストはログインなしでホームと秘匿地球儀のみ、オーナーはパスワードで全部。秘匿はサーバー側です。
</details>

## 🗺 ロードマップ

- [x] ホームコラージュと反射
- [x] 地球儀とサーバーパネル
- [x] デュアルモード
- [ ] ゲスト向けセクション拡充
- [ ] モバイルジェスチャー
- [ ] 年間レビュー
