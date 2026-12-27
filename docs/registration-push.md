# Roxy 注册、Remail 采购和账号推送

默认 `REGISTER_PUSH_ONLY=true`、`PLATFORM_OAUTH_ENABLED=false`。
`PLATFORM_OAUTH_ENABLED=true` 表示需要 platform OAuth RT：注册取得账号后，
不退出当前登录会话，直接在同一会话里继续发起 platform OAuth（PKCE），最终拿到
platform access token、refresh token 和 id token，再关闭本轮创建的浏览器环境并
同步推送到接收服务。不提交密码、不重新登录，也不设置强制重登的 `max_age=0`。
如果 OAuth 阶段要求邮箱验证码，会自动从本次任务邮箱获取新验证码并继续授权。
成功取得 OAuth AT/RT 后使用 OAuth 令牌；OAuth 超时或网络传输失败时自动回退并推送
websession AT，身份或回调安全校验失败时不推送。关闭该开关时保持旧逻辑，只取 websession AT。无论开关状态，
都跳过 Codex 自动授权、注册后停留和后台套餐查询。新账号会保存到本地账号库和
账号页，包括注册密码、邮箱来源、邮箱取件恢复材料及 AT/RT/TOTP；任务记录不保存
这些凭证。已有账号数据不做自动删除。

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

开启 `PLATFORM_OAUTH_ENABLED` 且 OAuth 成功时，`access_token` 为 platform OAuth
返回的 AT，`refresh_token` 用于接收端后续刷新，`id_token` 在服务端返回时一并推送。
OAuth 超时或网络传输失败时自动回退为只推送 websession AT，不携带 OAuth 的 RT/ID Token。
非 Remail 来源为 `source_type=web`。`PUSH_API_INCLUDE_PROXY` 默认 `true`，
兼容原有行为：注册代理存在时增加 `proxy` 字段。设为 `false`，或在
WebUI“账号推送”关闭“推送携带代理”，推送时会完全省略 `proxy` 字段，
包括代理地址和认证信息。此开关不改变注册浏览器的代理配置或当前代理池。
也支持 `REGISTER_PUSH_API_INCLUDE_PROXY` 环境变量；同时配置时该别名优先。
任务列表分别显示任务结果和推送结果。推送失败时不会重新注册同一邮箱；
账号和重新登录所需恢复材料仍保留在账号库中，可在账号页点击“重新授权”再次登录、
完成 platform OAuth 并推送。
未配置有效 URL 时直接拒绝开始注册，不消耗邮箱订单。
`REGISTER_PUSH_ONLY=false` 可恢复旧版 Codex 自动授权行为；无论开关状态，账号都会保存。

## 账号重新授权

账号页的“重新授权”会在后台使用该账号保存的邮箱、注册密码、TOTP 密钥和邮箱来源
重新登录。平台要求邮箱验证码时会自动从**原账号邮箱**取新码；Remail 只恢复该邮箱
原先保存的订单取件上下文（进程缓存丢失时按账号里的原订单信息恢复），不会调用
领取或购买新邮箱的逻辑。原邮箱来源或原订单取件上下文无法恢复时任务直接失败，
不会猜测来源、换邮箱或购买新订单。

开启 `PLATFORM_OAUTH_ENABLED` 时必须成功取得新的 platform AT/RT 才会推送；失败时
不会用旧的 Web Session Token 覆盖接收端账号。推送成功后会把新令牌和授权元数据
写回本地账号；若 OAuth 已成功但推送失败，新令牌仍写回本地供再次尝试，同时账号行
显示失败原因。重新授权期间该账号的查活、换绑和 2FA 设置会暂时被阻止，避免争用
同一邮箱验证码。旧版未保存到账号页的账号无法补出注册密码。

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
