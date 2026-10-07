# web/ —— 演示前端

答辩与演示视频用的网页界面，视觉参考方太官网（黑白留白、深红点缀、香槟金辅助）。
纯静态页面 + 一个标准库小服务，不改后端任何代码，也不参与评测。

## 启动

```bash
# 1. 起后端（二选一）
python -m api.app --host 127.0.0.1 --port 8000
python api/mock_server.py --host 127.0.0.1 --port 8000

# 2. 起前端，浏览器打开 http://127.0.0.1:8080
python web/serve.py
python web/serve.py --api http://<公网IP>:8000   # 直接连线上服务演示
```

## 文件

| 文件 | 作用 |
|---|---|
| `index.html` / `styles.css` / `app.js` | 页面本体，无构建步骤 |
| `assets/hero.jpg` / `hero-m.jpg` | 首屏背景（桌面 / 手机），Unsplash 实拍图（[原图](https://unsplash.com/photos/noodles-served-on-black-bowl-on-table-71qSwepk8cs)，Unsplash License，免费可商用、无需署名），已水平镜像 |
| `serve.py` | 托管静态页面；把 `/healthz`、`/v1/*` 同源转发给后端（免 CORS，流式逐块转发）；提供 `/web-api/recipes`、`/web-api/profiles`、`/web-api/cases` 三个只读接口 |

## 页面做了什么

- 调用 `/v1/chat/completions`（默认流式），每个对话带固定 `session_id`，可选 `profile_id`。
- 把回复按 `api/pipeline.render()` 的格式解析成菜品卡片，菜名到 `data/processed/recipe_cards.json` 查食材与做法。
  **`render()` 的文本格式改了，这里的 `HEAD_RE` / `DISH_RE` 要跟着改。**
- 快捷提问来自官方 20 组用例，多轮用例点一下会按顺序自动发完。
- 首字延迟按首个含 `content` 的块计时（与契约 §5.1 口径一致），含本机转发开销，只作演示参考，不能替代 `deploy/bench/` 的压测数据。
