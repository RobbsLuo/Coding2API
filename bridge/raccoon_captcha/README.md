# 小浣熊每日积分领取侧车（宿主机原生运行）

上游 2026-12 起把每日积分改成「网页端手动领取」，并且把**阿里云滑块验证与领取
写死在官方前端的同一个回调里**。主服务只有 token，走不通这条路；这个侧车用
手机号 + 密码登录官方网页、点真实的「领取积分」按钮、必要时拖滑块，把上游的
领取结果交回主服务。

## 为什么不能自己注入 SDK

2026-12-10 真号实测（`045920` / `055920` / `6203`，各 +300）：侧车自己注入
`initAliyunCaptcha` 取参数、再让主服务拿参数去 `daily-claim`，**永远回
`400 1000201 captcha_invalid`**。原因是官方回调内部直接调
`claimDailyPoints({claim_token, captcha_param})`——验证与领取必须同一次回调里完成。
把两者拆开后，阿里云在本地就判轨迹不合格（只发 `Log3` 设备日志，**根本不发
验证请求**）。

同样无效的还有「只注入 cookie 进页面」：`xhx_token` / `raccoon_token` /
`user_id` 都补齐了，页面依然显示「注册/登录」，拿不到领取卡片。**必须真登录**。

## 必须跑在有真实 GPU 的宿主机

容器里 Chromium 走 SwiftShader 软件渲染（`ANGLE ... SwiftShader driver`），
阿里云设备指纹会静默拒绝。侧车因此默认**有头**运行
（`RACCOON_CAPTCHA_HEADLESS=1` 可切无头，但实测有头 + 浏览器自带 UA 才稳定过），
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

未配置 = 不再自动试领：签到发现可领取时直接提示「需在网页端手动领取」并推
次日，不会向 `daily-claim` 发必败的裸领。侧车只在凭证**存了手机号与密码**
（管理台 `PUT /api/credentials/{id}/login-secret`）时才会被调用。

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
- `POST /claim` `{phone, password, timeout?}`
  → 200 `{ok:true, status:"claimed", already, granted_points, available_points, expire_at}`
  / 400 入参缺失 / 502 领取失败 / 504 超时
  失败体统一为 `{ok:false, kind, code, error}`：`kind=login_rejected` 主服务当天
  停手，`busy` / `captcha_failed` / `expired` 走上游业务码退避，`unavailable` /
  `internal` / `timeout` 走本地指数退避。

## 已知限制

- 上游登录页会改版：2026-12-11 起默认停在「微信扫码」页签、密码表单初始 `inert`
  隐藏，`browser.login()` 按 **同意并继续 → 手机号登录 → 切换为密码登录** 自适应
  点击（入口不存在时自动跳过），再等密码框可见后填写。
- 点「领取积分」后上游可能先回一次 `1000201`（无 `captcha_param`）再弹滑块：
  `_run_claim` 只在确认已领取时提前收口，否则清掉这次失败、拖完滑块以最终响应为准。
- 通过率取决于上游反爬强度，不保证每次都过；验证码失败时主服务提示手动领取
  并推到次日，浏览器/网络临时失败走 10m 起的指数退避（同一天最多 3 次尝试）。
- 单次约 30–60 秒（登录 + 加载首页 + 点按钮 + 拖滑块）。
- 阿里云会按账号对异常验证频率做限制，签到失败后走指数退避，不建议高频重试。
- 侧车需要明文手机号与密码（与主服务按需登录同一份凭据）；`/claim` 无鉴权，
  默认只监听回环，不要直接暴露到公网。
