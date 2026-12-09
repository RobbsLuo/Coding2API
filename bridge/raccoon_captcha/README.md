# 小浣熊领取验证码侧车（宿主机原生运行）

Playwright 需要一个**真实的浏览器渲染栈**：阿里云设备指纹对软件渲染
（容器里 Chromium 的 SwiftShader）会静默拒绝，滑块回调根本不触发，
表现为 `captcha callback did not arrive`。所以这个侧车**跑在宿主机上**，
容器里的主服务通过 `host.docker.internal` 调它。

## 安装

```bash
cd bridge/raccoon_captcha
uv venv .venv
uv pip install --python .venv/bin/python -r requirements.txt
.venv/bin/playwright install chromium
```

## 启动

```bash
.venv/bin/uvicorn server:app --host 127.0.0.1 --port 8791
```

`/healthz` 返回 `ok` 即就绪。默认只监听回环；容器访问本机端口由
`host.docker.internal` 走网关。

## 主服务接入

`.env` 加一行后重启主服务：

```bash
RACCOON_CAPTCHA_URL=http://host.docker.internal:8791
```

未配置 = 行为不变（自动试领失败即提示网页端手动领取）。

## 开机自启（macOS launchd，可选）

写入 `~/Library/LaunchAgents/com.robbs.raccoon-captcha.plist` 后
`launchctl load ~/Library/LaunchAgents/com.robbs.raccoon-captcha.plist`：

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.robbs.raccoon-captcha</string>
  <key>ProgramArguments</key><array>
    <string>/绝对路径/bridge/raccoon_captcha/.venv/bin/uvicorn</string>
    <string>server:app</string>
    <string>--host</string><string>127.0.0.1</string>
    <string>--port</string><string>8791</string>
  </array>
  <key>WorkingDirectory</key>
  <string>/绝对路径/bridge/raccoon_captcha</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>/tmp/raccoon-captcha.log</string>
  <key>StandardErrorPath</key><string>/tmp/raccoon-captcha.err</string>
</dict></plist>
```

## 接口

- `GET /healthz` → `ok`（未装 Playwright 时 503）
- `POST /solve` `{access_token, claim_token, timeout?}`
  → 200 `{captcha_param}` / 400 入参缺失 / 502 求解失败 / 504 超时

## 已知限制

- 通过率取决于上游反爬强度，不保证每次都过；失败时主服务回落手动提示。
- 单次求解约 10–25 秒（开浏览器 + 拖滑块）。
- 阿里云会对同一账号的异常验证频率做限制，不建议高频重试。
