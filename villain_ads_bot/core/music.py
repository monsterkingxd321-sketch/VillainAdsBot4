"""
Music gateway configuration.

`villain_ads_bot/services/youtube.py` is kept EXACTLY as the API owner
publishes it - this module is the only place that pushes a runtime
configuration (API key / gateway url) into it.

The values configured in the admin panel win over the `.env` defaults.
"""

import asyncio
import logging

logger = logging.getLogger(__name__)

# The youtube module holds the gateway url/key as module globals, so two
# concurrent downloads would clobber each other. Serialise the switch+call.
_gateway_lock = asyncio.Lock()


def get_configured_credentials() -> tuple:
    """
    Returns the (url, key, backup_url) that should be used.

    Priority: admin panel (MongoDB) -> .env / environment -> config defaults.
    NOTE: all secrets live in ONE place (config.py, sourced from the
    environment) so they are never duplicated across the code base.
    """
    from villain_ads_bot import config

    url = config.SHRUTI_API_URL
    key = config.SHRUTI_API_KEY
    backup = config.MEOW_API_URL

    try:
        from villain_ads_bot.data import database
        settings = database.get_global_settings() or {}
        db_url = (settings.get("music_api_url") or "").strip()
        db_key = (settings.get("music_api_key") or "").strip()
        # Only adopt db_url if it is NOT the dead yukiapi endpoint
        if db_url and "yuki" not in db_url.lower():
            url = db_url
        if db_key and (not url.startswith("https://api.shrutibots.in") or db_key.startswith("ShrutiBots")):
            key = db_key
        backup = (settings.get("music_backup_api_url") or backup).strip()
    except Exception as e:
        logger.debug(f"Could not read the music settings: {e}")

    if "shrutibots" in url.lower() and (not key or not key.startswith("ShrutiBots")):
        key = config.SHRUTI_API_KEY

    return url.rstrip("/"), key, backup.rstrip("/")


def apply_configured_credentials() -> tuple:
    """
    Pushes the configured credentials into the youtube module.

    Returns the (url, key, backup_url) that are now in use.
    """
    url, key, backup = get_configured_credentials()
    try:
        from villain_ads_bot.services import youtube as yt
        if url:
            yt.API_URL = url
        if key:
            yt.API_KEY = key
    except Exception as e:
        logger.warning(f"Could not apply the music credentials: {e}")
    return url, key, backup


def mask_key(key) -> str:
    """Masks a key for display purposes (only the last 4 chars are shown)."""
    if not key:
        return "Not set"
    key = str(key)
    if len(key) <= 4:
        return "•" * len(key)
    return f"{'•' * 8}{key[-4:]}"


async def download_with_failover(kind: str, link: str) -> str:
    """
    Downloads a track from the music gateway.

    The primary gateway is tried first, then the backup gateway (high
    availability). The `youtube` module itself is never modified - only the
    gateway url and key that it reads are switched for the duration of the call.
    """
    import os

    from villain_ads_bot import config

    primary, _key, backup = apply_configured_credentials()
    gateways = [(primary, _key)]
    if backup and backup != primary and "yuki" not in backup.lower():
        backup_key = (config.MEOW_API_KEY or "").strip()
        if backup_key:
            gateways.append((backup, backup_key))

    try:
        from villain_ads_bot.services import youtube as yt
    except Exception:
        return None

    fn = yt.download_video if kind == "video" else yt.download_song

    async with _gateway_lock:
        for gateway_url, gateway_key in gateways:
            try:
                yt.API_URL = gateway_url
                yt.API_KEY = gateway_key
                result = await fn(link)
                if result and os.path.exists(result):
                    return result
            except Exception as e:
                logger.warning(f"Music gateway {gateway_url} failed: {e}")

        # Always restore the primary gateway credentials.
        try:
            yt.API_URL = primary
            yt.API_KEY = _key
        except Exception:
            pass
        return None
