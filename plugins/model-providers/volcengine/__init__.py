"""Volcengine Ark provider profile (#176).

Standard OpenAI-compatible Ark endpoint (the documented default in
``hermes_cli/config_defaults.py``: https://ark.cn-beijing.volces.com/api/v3).
"""

from providers import register_provider
from providers.base import ProviderProfile

volcengine = ProviderProfile(
    name="volcengine",
    aliases=("ark", "volcengine-ark"),
    display_name="Volcengine Ark",
    description="Volcengine Ark (火山方舟) — OpenAI-compatible endpoint",
    signup_url="https://www.volcengine.com/docs/82379",
    env_vars=("ARK_API_KEY",),
    base_url="https://ark.cn-beijing.volces.com/api/v3",
    default_aux_model="doubao-seed-2.0-mini",
)

register_provider(volcengine)
