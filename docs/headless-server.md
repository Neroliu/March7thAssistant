# March7thAssistant Headless 云游戏 HTTP 服务使用指南

本插件以 **零侵入方式** 为 `March7thAssistant` 提供 Headless 无头云游戏 HTTP API、内置 Web 控制台、独立 Docker 部署以及对 `CloudGameManager` 共享无头浏览器中心（CDP）的原生支持，**不修改任何上游代码与原版 Docker 文件**，不影响日常自动同步上游 `main`。

## 1. 核心特性

- **零侵入共享 Chromium CDP 接入**：设置 `M7A_CDP_URL`（或 `CGM_BROWSER_CDP_URL`）时，运行时自动 Hook `CloudGameController`，通过 Selenium `debugger_address` 附着共享 Chromium 并强制 1920×1080 视口；任务结束或停止时自动跳转 `about:blank` 释放云游戏挂机并仅退出 `chromedriver`，绝不杀死共享浏览器。
- **多账号登录态隔离**：通过 `M7A_PROFILE_ROOT` + `account_tag` 为每个账号维护独立浏览器 Profile。
- **隔离 Worker 子进程 + 协作停止/暂停**：任务执行在隔离 `main_headless.py --worker` 子进程中运行，复用 M7A 原生 `MARCH7TH_CONTROL_FILE` 暂停/继续/停止协议，结束后 100% 释放 OCR/ONNX 内存。
- **米游社扫码登录 + 网页交互**：支持 SRA 对齐的 `/api/cloudgame/qrcode` 一键扫码登录，同时提供实时 CDP 画面预览、鼠标点击/拖拽转发与手机号验证码分步接口。
- **对齐 OK-WW & SRAServer 的外部 HTTP API**：统一信封 `{"success": true, "message": "...", "data": ...}`、Bearer / `X-Access-Token` 鉴权、SSE 实时日志流与 `/openapi.json`。

---

## 2. 快速启动

### 2.1 Docker Compose 一键部署（独立运行）

```bash
# 修改 docker-compose.headless.yml 中的 M7A_ACCESS_TOKEN 后启动
docker compose -f docker-compose.headless.yml up -d --build

# 查看日志
docker compose -f docker-compose.headless.yml logs -f
```

启动后访问 `http://<服务器IP>:5075`，点击「一键拉起米游社二维码」完成扫码即可。

### 2.2 本机直接运行

```bash
# 安装无头服务端依赖
pip install -r plugins/headless_server/requirements.txt
python -m tools.i18n compile

# 启动 HTTP 服务与 Web 控制台（默认 5075）
M7A_ACCESS_TOKEN="change-me" python main_headless.py --serve --host 0.0.0.0 --port 5075

# 单次无头执行任务并退出
python main_headless.py --task daily --exit
```

### 2.3 接入 CloudGameManager

在 `CloudGameManager` 网页后台「游戏商店」中直接选择 **March7th Assistant (`m7a`)** 点击安装（支持 Git 仓库在线安装与关联本地源码目录），即可享受共享 Chromium CDP、全局串行任务队列、`/api/games/m7a/*` 统一网关与 `/ui/m7a/` 单端口原生控制台反代。

---

## 3. 常用 HTTP API 示例

```bash
BASE=http://127.0.0.1:5075
TOKEN=change-me

# 健康检查（免鉴权）
curl "$BASE/api/health"

# 查看云游戏支持的任务列表
curl -H "Authorization: Bearer $TOKEN" "$BASE/api/tasks"

# 启动米游社二维码登录并下载二维码 PNG
curl -X POST -H "Authorization: Bearer $TOKEN" "$BASE/api/cloudgame/login/qrcode/start"
curl -H "Authorization: Bearer $TOKEN" "$BASE/api/cloudgame/qrcode" -o qrcode.png

# 运行完整每日任务（或单任务 daily / power / currencywars）
curl -X POST "$BASE/api/task/run" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"tasks": ["main"], "account_tag": "default", "exit_browser_after": true}'

# 查询任务状态 / 暂停 / 继续 / 停止
curl -H "Authorization: Bearer $TOKEN" "$BASE/api/task/status"
curl -X POST -H "Authorization: Bearer $TOKEN" "$BASE/api/task/pause"
curl -X POST -H "Authorization: Bearer $TOKEN" "$BASE/api/task/resume"
curl -X POST -H "Authorization: Bearer $TOKEN" "$BASE/api/task/stop"
```
