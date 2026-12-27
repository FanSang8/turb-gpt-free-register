# Roxy 注册、Remail 采购和账号推送

默认 `REGISTER_PUSH_ONLY=true`、`PLATFORM_OAUTH_ENABLED=false`。
`PLATFORM_OAUTH_ENABLED=true` 表示需要 platform OAuth RT。注册取得账号后，当前项目
调用接收端 `POST /api/accounts/oauth/start` 获取带 PKCE/state 的授权链接，在当前
注册浏览器中打开并完成页面要求的重新认证（注册密码、TOTP 或原邮箱验证码），然后
把完整回调地址提交给 `POST /api/accounts/oauth/finish`。接收端保存 `code_verifier`、
校验 state、兑换 platform AT/RT/ID Token，并把账号导入号池。当前项目不再自行兑换
或推送 platform OAuth token，OAuth 流程失败时任务标记失败，不回退为 Web Session AT。
关闭该开关时保持旧逻辑，只取 websession AT 并推送到 `/api/accounts`。无论开关状态，
都跳过 Codex 自动授权、注册后停留和后台套餐查询。新账号的 AT、RT、TOTP 不进入
本地账号库或任务记录；已有账号数据不做自动删除。

在 WebUI 的“账号推送”中配置：

```dotenv
PUSH_API_URL=https://your-chatgpt2api.example
PUSH_API_TOKEN=your-admin-key
PUSH_API_TIMEOUT=15
PUSH_API_VERIFY_TLS=true
PUSH_API_INCLUDE_PROXY=false
PLATFORM_OAUTH_ENABLED=false
PLATFORM_OAUTH_TIMEOUT=90
```

URL 可填写根地址或完整 `/api/accounts` 地址。兼容参考项目的
`REGISTER_PUSH_API_URL`、`REGISTER_PUSH_API_TOKEN` 等环境变量，
推送地址和密钥同时存在时带 REGISTER 前缀的值优先。
OAuth 开关例外：页面保存的 PLATFORM_OAUTH_ENABLED 优先，未配置时兼容
REGISTER_PLATFORM_OAUTH_ENABLED。修改开关只影响新批次；同批排队和运行中的任务
沿用创建时的值，手动新建的重试任务按新批次处理。

推送使用 `Authorization: Bearer <Key>`，JSON 格式：

```json
{"accounts":[{
  "email":"example@outlook.com",
  "access_token":"...",
  "refresh_token":"...",
  "id_token":"...",
  "type":"free",
  "source_type":"outlook_external"
}]}
```

开启 `PLATFORM_OAUTH_ENABLED` 时，账号由接收端的 `oauth/finish` 接口直接导入，
当前项目不再调用 `/api/accounts` 对同一账号做第二次推送。接收端返回的
`added/skipped/refreshed/errors` 沿用与普通导入相同的判定：已导入但后续检查产生
`errors` 时按成功加警告处理。关闭该开关时，才使用上面的 `/api/accounts` JSON 推送。
非 Remail 来源为 `source_type=web`。`PUSH_API_INCLUDE_PROXY` 默认 `true`，
兼容原有行为：注册代理存在时增加 `proxy` 字段。设为 `false`，或在
WebUI“账号推送”关闭“推送携带代理”，推送时会完全省略 `proxy` 字段，
包括代理地址和认证信息。此开关不改变注册浏览器的代理配置或当前代理池。
也支持 `REGISTER_PUSH_API_INCLUDE_PROXY` 环境变量；同时配置时该别名优先。
任务列表分别显示任务结果和推送结果。推送失败时不会重新注册同一邮箱，
也不将凭证写入失败队列；本次凭证在请求结束后释放，无法跨进程重推。
未配置有效 URL 时直接拒绝开始注册，不消耗邮箱订单。
`REGISTER_PUSH_ONLY=false` 可恢复旧版账号保存和 Codex 自动授权行为。

## Remail

```dotenv
USE_EMAIL_SERVICE=true
EMAIL_SOURCE=remail
REMAIL_ENABLED=true
REMAIL_API_BASE=https://remail.aishop6.com
REMAIL_API_KEY=rk-your-key
REMAIL_PROJECT_ID=2
REMAIL_EMAIL_SUFFIX=outlook.com
REMAIL_SERVICE_MODE=purchase
REMAIL_PURCHASE_BATCH_SIZE=4
REMAIL_MAX_PURCHASE_PER_ROUND=8
```

采购和分配管理来自 `register-deploy`：

- 按项目和后缀、公开库存长效购买，不要求 productId。
- 默认不足时至少补 4 个主邮箱，单轮最多 8 个；这些设置指邮箱采购数量。
- 每个主邮箱包含一个主地址和一个随机 `+se...` 子地址；主地址任务结束后
  子地址才可领用。Roxy 找到邮箱输入框后才分配地址并按需补货。
- 先保存采购意图，再提交订单。超时使用相同幂等键重试，并按订单时间、
  API Key ID 和下单前快照恢复订单，避免普通重试重复扣费。
- 服务重启后恢复尚未完成的采购意图；已经开始注册的地址保守地按已使用
  处理，避免重复注册。
- 余额不超过 200 积分时告警，默认间隔 600 秒；低余额本身不暂停采购。
- `remail_state.json` 只保存付费邮箱订单、分配状态和必要的取码凭证；
  一个订单的主、子地址均结束后删除该订单的取码 token，不保存注册账号
  的 access token、密码或 TOTP。尚未使用的付费邮箱继续保留。

`GET /api/remail/status` 只读本地状态，不采购且不返回取码凭证。
重新保存开启采购管理或调用 `POST /api/remail/reset-circuit` 可解除采购熔断。
沿用 WebUI 的登录鉴权。

当前采购管理固定使用公开库存；旧 `REMAIL_SUPPLY_POLICY` 和
`REMAIL_ORDER_WAIT_SECONDS` 只供旧单笔客户端兼容，不控制自动采购管理。
请使用 `purchase + outlook.com` 对齐参考项目；其他后缀的子地址兼容性未经验证。
