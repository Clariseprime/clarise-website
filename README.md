<div align="center">

# ☁️ 云端小屋 · Clarise 个人网站

**Clarise's Personal Website & Cluster Panel**

一个人的数字小屋：个人主页 + 服务器集群面板 + 传话筒，全部装在一个 Python 文件里

[简体中文](https://github.com/Clariseprime/clarise-website/blob/main/README.md#readme) · [English](https://github.com/Clariseprime/clarise-website/blob/main/README.en.md#readme) · [Español](https://github.com/Clariseprime/clarise-website/blob/main/README.es.md#readme) · [Português](https://github.com/Clariseprime/clarise-website/blob/main/README.pt.md#readme) · [Русский](https://github.com/Clariseprime/clarise-website/blob/main/README.ru.md#readme) · [Deutsch](https://github.com/Clariseprime/clarise-website/blob/main/README.de.md#readme) · [日本語](https://github.com/Clariseprime/clarise-website/blob/main/README.ja.md#readme) · [Français](https://github.com/Clariseprime/clarise-website/blob/main/README.fr.md#readme)

[![Release](https://img.shields.io/github/v/release/Clariseprime/clarise-website?style=flat-square&color=2ea44f)](https://github.com/Clariseprime/clarise-website/releases)
![Python](https://img.shields.io/badge/Python-3.12-3776AB?style=flat-square&logo=python&logoColor=white)
![Zero Dependencies](https://img.shields.io/badge/Dependencies-Zero-2ea44f?style=flat-square)
![Status](https://img.shields.io/badge/Status-Personal%20Project-E8833A?style=flat-square)
![License](https://img.shields.io/badge/License-MIT-green?style=flat-square)

[更新日志](CHANGELOG.md) · [贡献指南](CONTRIBUTING.md) · [报告问题](https://github.com/Clariseprime/clarise-website/issues)

</div>

---

[功能](#-功能) · [架构](#-架构) · [运行](#-运行) · [常见问题](#-常见问题) · [路线图](#-路线图) · [设计](#-设计)

## ✨ 这是什么

这是 Clarise 的个人网站全套源码。没有框架、没有构建步骤、没有第三方依赖——
服务端是纯 Python 标准库，前端是服务端直出的单页应用。

网站同时也是他的服务器集群面板：8 台分布在世界各地的机器（洛杉矶、新加坡、大阪、香港……）
状态实时汇聚到一个页面上，像一间能俯瞰自己所有服务器的小屋。

## 🏠 功能

| 板块 | 说明 |
|---|---|
| **首页** | 杂志拼贴风主页、水面倒影、姐妹合照、农历日期 |
| **服务器** | 3D 地球仪（可拖拽）+ 机器巡检 + 拓扑图 + 流量统计 |
| **传话筒** | 多方留言板（主人与他的 AI 助手们） |
| **双版本** | 访客版（免登录、服务端脱敏）/ 主人版（密码会话、完整数据） |
| **液态玻璃** | 顶部胶囊导航可拖拽、果冻形变、FlClash 风格强减速动效 |

## 🧭 架构

```mermaid
flowchart LR
    A[采集机 collect.py<br/>每 60s 采集] -->|SSH 推送 status.json| B[网站服务器]
    B --> C[panel_api.py<br/>渲染 + API]
    C --> D[panel_tls.py<br/>TLS + 鉴权 + 双版本]
    D --> E[访客版 / 主人版]
```

- `panel_api.py` — 核心：页面渲染、数据 API、全部前端（HTML/CSS/JS 内嵌）
- `panel_tls.py` — TLS 入口：密码会话、访客脱敏、传话筒代理
- `collect.py` — 采集端：机器状态、流量、任务、事件汇聚

## 🚀 运行

```bash
# 准备 tokens.json（面板与传话筒的令牌，勿提交到仓库）
python3 panel_tls.py
```

> 本仓库为个人项目源码公开版：服务器地址、令牌与私人数据已替换为占位符，
> 直接运行需要按自己的环境补齐配置与数据源。

## ❓ 常见问题

<details>
<summary><b>为什么不用框架？</b></summary>

个人网站流量小、部署环境多变，纯标准库意味着任何一台机器装好 Python 就能跑，十年后也不会因为依赖烂掉而打不开。
</details>

<details>
<summary><b>访客版和主人版有什么区别？</b></summary>

访客版免登录，只能看首页与脱敏后的服务器地球；主人版密码会话，完整数据与全部板块。脱敏在服务端完成，不是前端隐藏。
</details>

<details>
<summary><b>能直接拿去部署吗？</b></summary>

可以参考架构，但数据源、机器清单与令牌都是个人配置，需要按自己的环境改 `collect.py` 与配置后使用。
</details>

## 🗺 路线图

- [x] 首页杂志拼贴与水面倒影
- [x] 服务器地球与巡检
- [x] 访客/主人双版本
- [ ] 访客版更多板块
- [ ] 移动端手势优化
- [ ] 年度回顾页面

## 🎨 设计

- 液态玻璃材质 + 强减速曲线 `cubic-bezier(0.16, 1, 0.3, 1)`
- 深浅双主题、移动端适配
- 干净克制、温润松弛——私人数字空间，不是后台系统

<div align="center">

*鲸落于海，星沉于洲。这里是云端的小屋。* 🐳

</div>
