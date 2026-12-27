"""Successful registration delivery settings."""
from config.batch_policy import configured_oauth_enabled
from config.env_loader import env_value

REGISTER_PUSH_ONLY = True
PLATFORM_OAUTH_TIMEOUT = 180
PUSH_API_URL = ""
PUSH_API_TOKEN = ""
PUSH_API_TIMEOUT = 15
PUSH_API_VERIFY_TLS = True
PUSH_API_INCLUDE_PROXY = True
PUSH_INSTANCE_LABEL = ""
FEISHU_WEBHOOK_URL = ""

# Resolve the switch once, without exposing a temporary default during reload.
PLATFORM_OAUTH_ENABLED = configured_oauth_enabled()
for _key in ("REGISTER_PUSH_ONLY", "PUSH_INSTANCE_LABEL", "FEISHU_WEBHOOK_URL"):
    globals()[_key] = env_value(_key, globals()[_key])
for _key in (
    "PLATFORM_OAUTH_TIMEOUT",
    "PUSH_API_URL",
    "PUSH_API_TOKEN",
    "PUSH_API_TIMEOUT",
    "PUSH_API_VERIFY_TLS",
    "PUSH_API_INCLUDE_PROXY",
):
    globals()[_key] = env_value("REGISTER_" + _key, env_value(_key, globals()[_key]))
