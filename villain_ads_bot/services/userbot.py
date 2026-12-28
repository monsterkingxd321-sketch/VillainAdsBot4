from villain_ads_bot.core.fast_download import fast_download_media
import os
import asyncio
import logging
import time
import urllib.request
import urllib.error
import json
import random
import sys
from typing import Optional, Set

# Global semaphores to prevent Railway OOM crashes and Telegram TimeoutError storms
_dialog_fetch_semaphore = asyncio.Semaphore(2)
_join_channel_semaphore = asyncio.Semaphore(2)
_vc_rejoin_semaphore = asyncio.Semaphore(2)

# Negative cache for invalid / unreachable target IDs & usernames (6h TTL, bounded size)
_INVALID_TARGET_TTL = 6 * 3600
_INVALID_TARGET_MAX = 2000
_invalid_target_cache: dict = {}

class _LightGroup:
    """Memory-minimal group descriptor replacing full Telethon Dialog objects (~100x less RAM)."""
    __slots__ = ("id", "title", "name", "is_group", "is_channel", "is_user", "entity")

    def __init__(self, chat_id: int, title: str, entity):
        self.id = chat_id
        self.title = title or f"Chat {chat_id}"
        self.name = self.title
        self.is_group = True
        self.is_channel = False
        self.is_user = False
        self.entity = entity


def _make_light_group(d) -> _LightGroup:
    ent = d.entity
    cid = d.id
    title = d.title or getattr(ent, "title", None) or f"Chat {cid}"
    # Replace full Channel/Chat entity with compact InputPeer (no photos, restrictions, or messages)
    try:
        from telethon.tl.types import InputPeerChannel, InputPeerChat, Channel
        if isinstance(ent, Channel) and getattr(ent, "access_hash", None) is not None:
            light_ent = InputPeerChannel(ent.id, ent.access_hash)
        elif hasattr(ent, "id") and not hasattr(ent, "access_hash"):
            light_ent = InputPeerChat(ent.id)
        else:
            light_ent = cid
    except Exception:
        light_ent = cid
    # Detach heavy message/entity objects immediately
    try:
        d.message = None
    except Exception:
        pass
    return _LightGroup(cid, title, light_ent)


def _is_target_cached_invalid(key: str) -> bool:
    if not key:
        return False
    norm = str(key).strip().lower()
    exp = _invalid_target_cache.get(norm)
    if exp is not None:
        if time.time() < exp:
            return True
        _invalid_target_cache.pop(norm, None)
    # Fall back to persistent MongoDB negative cache (survives restarts)
    try:
        if database.is_invalid_entity_db(norm):
            _invalid_target_cache[norm] = time.time() + _INVALID_TARGET_TTL
            return True
    except Exception:
        pass
    return False

def _mark_target_invalid(key: str, ttl: int = _INVALID_TARGET_TTL):
    if not key:
        return
    now_ts = time.time()
    if len(_invalid_target_cache) >= _INVALID_TARGET_MAX:
        expired = [k for k, v in _invalid_target_cache.items() if now_ts >= v]
        for k in expired:
            _invalid_target_cache.pop(k, None)
        if len(_invalid_target_cache) >= _INVALID_TARGET_MAX:
            for k in list(_invalid_target_cache.keys())[:250]:
                _invalid_target_cache.pop(k, None)
    norm = str(key).strip().lower()
    _invalid_target_cache[norm] = now_ts + ttl
    try:
        database.mark_invalid_entity_db(norm, ttl_seconds=max(ttl, 86400))
    except Exception:
        pass

# Auto-detect and append NodeJS to PATH on Windows if missing
if sys.platform == "win32":
    paths_to_add = [
        r"C:\Program Files\nodejs",
        r"C:\Program Files (x86)\nodejs",
        os.path.expandvars(r"%APPDATA%\npm")
    ]
    current_path = os.environ.get("PATH", "")
    for p in paths_to_add:
        if os.path.exists(p) and p not in current_path:
            os.environ["PATH"] = p + os.pathsep + os.environ["PATH"]

from telethon import TelegramClient, events, functions, types
from telethon.errors import (
    PeerFloodError,
    FloodWaitError,
    UserBannedInChannelError,
    ChatWriteForbiddenError,
    ChannelPrivateError,
    SlowModeWaitError,
    ChannelInvalidError,
    ChatIdInvalidError,
    UserNotParticipantError,
    UserDeactivatedError,
    AuthKeyUnregisteredError
)
try:
    from telethon.errors import SessionRevokedError
except ImportError:
    SessionRevokedError = None
try:
    from telethon.errors import SessionExpiredError
except ImportError:
    SessionExpiredError = None
try:
    from telethon.errors import MessageEntityParsingError
except ImportError:
    class MessageEntityParsingError(Exception):
        """Fallback when the telethon version does not know this error."""
        pass
from villain_ads_bot import config
from villain_ads_bot.core import antispam
from villain_ads_bot.core import antispam_guard
from villain_ads_bot.core import session_lock
from villain_ads_bot.data import database
from villain_ads_bot.core import utils

logger = logging.getLogger(__name__)

# Bounded negative cache for chats where a userbot cannot write (muted/read-only)
_write_forbidden_chats: Dict[tuple, float] = {}
_WRITE_FORBIDDEN_TTL_SEC = 6 * 3600
_WRITE_FORBIDDEN_MAX = 2000


def _is_write_forbidden(session_id: str, chat_id) -> bool:
    if not chat_id:
        return False
    key = (str(session_id), int(chat_id))
    exp = _write_forbidden_chats.get(key)
    if exp is None:
        return False
    if exp <= time.time():
        _write_forbidden_chats.pop(key, None)
        return False
    return True


def _mark_write_forbidden(session_id: str, chat_id) -> None:
    if not chat_id:
        return
    now = time.time()
    if len(_write_forbidden_chats) >= _WRITE_FORBIDDEN_MAX:
        # Evict expired first, then oldest entries
        expired = [k for k, v in _write_forbidden_chats.items() if v <= now]
        for k in expired:
            _write_forbidden_chats.pop(k, None)
        if len(_write_forbidden_chats) >= _WRITE_FORBIDDEN_MAX:
            for k in list(_write_forbidden_chats.keys())[: _WRITE_FORBIDDEN_MAX // 4]:
                _write_forbidden_chats.pop(k, None)
    _write_forbidden_chats[(str(session_id), int(chat_id))] = now + _WRITE_FORBIDDEN_TTL_SEC


async def _safe_disconnect(client, timeout: float = 5.0) -> None:
    """Safely awaits client.disconnect() with a timeout so recv_loop tasks do not leak."""
    if client is None:
        return
    try:
        await asyncio.wait_for(client.disconnect(), timeout=timeout)
    except Exception:
        pass

# --- Pytgcalls Telethon Update AttributeError Monkey-Patch ---
try:
    from pytgcalls.mtproto.telethon_client import TelethonClient
    from telethon.events import Raw
    
    original_init = TelethonClient.__init__
    
    def patched_init(self, cache_duration, client):
        original_add = client.add_event_handler
        
        def patched_add(callback, event=None):
            if isinstance(event, Raw) or (event and event.__class__.__name__ == 'Raw'):
                original_callback = callback
                async def wrapped_callback(evt):
                    try:
                        await original_callback(evt)
                    except (AttributeError, ValueError) as err:
                        err_str = str(err)
                        if "UpdateGroupCall" in err_str or "chat_id" in err_str:
                            pass
                        else:
                            raise err
                    except Exception as e:
                        err_str = str(e)
                        if "UpdateGroupCall" in err_str or "chat_id" in err_str:
                            pass
                        else:
                            raise e
                callback = wrapped_callback
            return original_add(callback, event)
            
        client.add_event_handler = patched_add
        try:
            original_init(self, cache_duration, client)
        finally:
            client.add_event_handler = original_add
            
    TelethonClient.__init__ = patched_init
    logger.info("Successfully applied PyTgCalls TelethonClient monkey-patch.")
except Exception as patch_err:
    logger.error(f"Failed to apply PyTgCalls monkey-patch: {patch_err}")

import asyncio
import os
import re
from typing import Union
import yt_dlp
try:
    from youtubesearchpython import VideosSearch, Playlist
except ImportError:  # pragma: no cover - optional legacy search backend
    VideosSearch = None
    Playlist = None
import aiohttp
try:
    from pytgcalls import PyTgCalls
    from pytgcalls.types import MediaStream, VideoQuality
    PYTGCALLS_AVAILABLE = True
except Exception as e:
    PyTgCalls = None
    MediaStream = None
    VideoQuality = None
    PYTGCALLS_AVAILABLE = False
    logger.warning(f"PyTgCalls is not available: {e}")

# The placeholder that ships with a new session. It is NOT a real message.
DEFAULT_BROADCAST_MESSAGE = "Hello! This is an automated broadcast message."

from villain_ads_bot.services.youtube import (
    YouTube,
    YouTubeAPI,
    download_song,
    download_video,
    time_to_seconds,
    DOWNLOAD_DIR,
    API_URL,
    API_KEY,
    _get_cookie_file,
)


# YouTubeAPI and YouTube instance are imported from youtube.py



async def download_media(query: str, download_type: str = "audio") -> tuple:
    """
    Downloads audio/video for voice call using YouTube API search & Meow/Yuki API stream.
    Returns (file_path: str, title: str, duration: int, thumbnail: str)
    """
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    try:
        title = "YouTube Video"
        vidid = None
        duration_sec = 0
        thumb = None
        query_str = (query or "").strip()
        
        # 0. Check if query is a direct YouTube URL or 11-char Video ID
        if "youtube.com" in query_str or "youtu.be" in query_str or re.match(r"^[a-zA-Z0-9_-]{11}$", query_str):
            url_match = re.search(r"(?:v=|\/|vi\/|youtu\.be\/|\/v\/|\/embed\/|\/shorts\/|^)([a-zA-Z0-9_-]{11})", query_str)
            if url_match:
                vidid = url_match.group(1)

        # Fetch metadata if vidid was extracted from URL directly
        if vidid:
            try:
                track_details, _ = await YouTube.track(f"https://www.youtube.com/watch?v={vidid}")
                if track_details:
                    title = track_details.get("title") or title
                    thumb = track_details.get("thumb")
                    dur_min = track_details.get("duration_min")
                    duration_sec = int(time_to_seconds(dur_min)) if dur_min else 0
            except Exception:
                pass

        # 1. Search YouTube using py_yt if vidid not yet resolved
        if not vidid:
            try:
                track_details, vidid = await YouTube.track(query_str)
                if vidid:
                    title = track_details.get("title") or title
                    thumb = track_details.get("thumb")
                    dur_min = track_details.get("duration_min")
                    duration_sec = int(time_to_seconds(dur_min)) if dur_min else 0
            except Exception as yt_err:
                logger.warning(f"YouTube.track extraction error: {yt_err}")

        # Fallback search with yt_dlp if py_yt didn't find video id
        if not vidid:
            def _search_sync():
                cookie_file = _get_cookie_file()
                ydl_opts = {
                    'quiet': True,
                    'no_warnings': True,
                    'extract_flat': 'in_playlist',
                    'skip_download': True,
                    'geo_bypass': True,
                    'nocheckcertificate': True,
                    'extractor_args': {'youtube': {'player_client': ['android', 'tv_embedded', 'android_creator']}},
                }
                if cookie_file:
                    ydl_opts['cookiefile'] = cookie_file
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    search_query = query_str if query_str.startswith("http") else f"ytsearch1:{query_str}"
                    try:
                        res = ydl.extract_info(search_query, download=False)
                        if not res:
                            return None
                        if 'entries' in res:
                            entries = res.get('entries') or []
                            if not entries or not entries[0]:
                                return None
                            return entries[0]
                        return res
                    except Exception as e:
                        logger.error(f"yt-dlp search extraction failed: {e}")
                        return None

            loop = asyncio.get_running_loop()
            entry = await loop.run_in_executor(None, _search_sync)
            if entry:
                title = entry.get("title") or title
                vidid = entry.get("id")
                duration_sec = int(entry.get("duration") or 0)
                thumb = entry.get("thumbnail") or f"https://img.youtube.com/vi/{vidid}/0.jpg"

        if not vidid:
            return None, None, None, None

        thumb_url = thumb or f"https://img.youtube.com/vi/{vidid}/0.jpg"
        youtube_url = f"https://www.youtube.com/watch?v={vidid}"

        # Ensure thumbnail is downloaded locally
        local_thumb_path = os.path.join(DOWNLOAD_DIR, f"{vidid}_thumb.jpg")
        if not os.path.exists(local_thumb_path) or os.path.getsize(local_thumb_path) < 1000:
            thumb_candidates = [
                thumb_url,
                f"https://img.youtube.com/vi/{vidid}/hqdefault.jpg",
                f"https://img.youtube.com/vi/{vidid}/0.jpg"
            ]
            for t_url in thumb_candidates:
                if not t_url:
                    continue
                try:
                    import urllib.request
                    await asyncio.to_thread(urllib.request.urlretrieve, t_url, local_thumb_path)
                    if os.path.exists(local_thumb_path) and os.path.getsize(local_thumb_path) > 1000:
                        break
                except Exception:
                    pass
        
        final_thumb = local_thumb_path if (os.path.exists(local_thumb_path) and os.path.getsize(local_thumb_path) > 1000) else thumb_url
        try:
            from villain_ads_bot.thumb_gen import gen_thumb
            generated_banner = await gen_thumb(vidid)
            if generated_banner and os.path.exists(generated_banner) and os.path.getsize(generated_banner) > 1000:
                final_thumb = generated_banner
        except Exception as gt_err:
            logger.debug(f"gen_thumb fallback to raw thumbnail: {gt_err}")

        def _has_valid_video_stream(fpath: str) -> bool:
            try:
                import subprocess
                cmd = ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_type,width,height", "-of", "csv=s=x:p=0", fpath]
                res = subprocess.check_output(cmd, stderr=subprocess.DEVNULL, timeout=5).decode().strip()
                return ("video" in res or "x" in res) and len(res) > 0
            except Exception:
                return True

        # 2. Check if file already exists in downloads
        prefix = "audio" if download_type == "audio" else "video"
        ext = "mp3" if download_type == "audio" else "mp4"
        cached_file = os.path.join(DOWNLOAD_DIR, f"{vidid}_{prefix}.{ext}")
        if os.path.exists(cached_file) and os.path.getsize(cached_file) > 10000:
            if download_type != "video" or await asyncio.to_thread(_has_valid_video_stream, cached_file):
                logger.info(f"Using cached file: {cached_file}")
                return cached_file, title, duration_sec, final_thumb

        # The youtube module caches as "<video_id>.mp3" / "<video_id>.mp4"
        plain_cached = os.path.join(DOWNLOAD_DIR, f"{vidid}.{ext}")
        if os.path.exists(plain_cached) and os.path.getsize(plain_cached) > 10000:
            if download_type != "video" or await asyncio.to_thread(_has_valid_video_stream, plain_cached):
                logger.info(f"Using cached file: {plain_cached}")
                return plain_cached, title, duration_sec, final_thumb

        # Also check any file starting with vidid_prefix
        for fname in os.listdir(DOWNLOAD_DIR):
            if fname.startswith(f"{vidid}_{prefix}") and not fname.endswith(".jpg"):
                full_p = os.path.join(DOWNLOAD_DIR, fname)
                if os.path.getsize(full_p) > 10000:
                    if download_type != "video" or await asyncio.to_thread(_has_valid_video_stream, full_p):
                        logger.info(f"Using cached file matching prefix: {full_p}")
                        return full_p, title, duration_sec, final_thumb

        # 3. Primary Fast Direct Stream via ShrutiAPI (with gateway failover)
        logger.info(f"Downloading {download_type} directly via ShrutiAPI for: {title} ({vidid})...")
        downloaded_file = None
        try:
            from villain_ads_bot.core import music as _music
            downloaded_file = await _music.download_with_failover(download_type, youtube_url)
        except Exception as api_err:
            logger.warning(f"ShrutiAPI primary download error: {api_err}")

        # Fallback Strategy: Fast local download via yt-dlp if API stream was unavailable or invalid
        need_fallback = (
            not downloaded_file or 
            not os.path.exists(downloaded_file) or 
            os.path.getsize(downloaded_file) < 5000 or
            (download_type == "video" and not _has_valid_video_stream(downloaded_file))
        )
        if need_fallback:
            logger.info(f"ShrutiAPI stream missed or missing video track, falling back to yt-dlp engine for: {title} ({vidid})...")
            def _dl_sync():
                cookie_file = _get_cookie_file()
                # Strategy 1: android + tv_embedded + android_creator
                try:
                    if download_type == "audio":
                        ydl_opts = {
                            'format': 'bestaudio/ba/b',
                            'outtmpl': os.path.join(DOWNLOAD_DIR, f"{vidid}_audio.%(ext)s"),
                            'quiet': True,
                            'no_warnings': True,
                            'nocheckcertificate': True,
                            'geo_bypass': True,
                            'extractor_args': {'youtube': {'player_client': ['android', 'tv_embedded', 'android_creator']}},
                        }
                    else:
                        ydl_opts = {
                            'format': 'best[height<=720]/bestvideo[height<=720]+bestaudio/best',
                            'outtmpl': os.path.join(DOWNLOAD_DIR, f"{vidid}_video.%(ext)s"),
                            'merge_output_format': 'mp4',
                            'quiet': True,
                            'no_warnings': True,
                            'nocheckcertificate': True,
                            'geo_bypass': True,
                            'extractor_args': {'youtube': {'player_client': ['android', 'tv_embedded', 'android_creator']}},
                        }
                    if cookie_file:
                        ydl_opts['cookiefile'] = cookie_file
                    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                        ydl.download([youtube_url])
                            
                    for fname in os.listdir(DOWNLOAD_DIR):
                        if fname.startswith(f"{vidid}_{prefix}") and not fname.endswith(".jpg"):
                            full_p = os.path.join(DOWNLOAD_DIR, fname)
                            if os.path.getsize(full_p) > 5000:
                                return full_p
                except Exception as dl_ex:
                    logger.error(f"yt-dlp strategy 1 exception: {dl_ex}")
                
                # Strategy 2: fallback format ba/b / b[height<=720]
                try:
                    fb_opts = {
                        'format': 'ba/b' if download_type == "audio" else 'b[height<=720]/b',
                        'outtmpl': os.path.join(DOWNLOAD_DIR, f"{vidid}_{prefix}.%(ext)s"),
                        'quiet': True,
                        'no_warnings': True,
                        'nocheckcertificate': True,
                        'geo_bypass': True,
                        'extractor_args': {'youtube': {'player_client': ['android_creator', 'android', 'tv_embedded']}},
                    }
                    if cookie_file:
                        fb_opts['cookiefile'] = cookie_file
                    with yt_dlp.YoutubeDL(fb_opts) as ydl:
                        ydl.download([youtube_url])
                    for fname in os.listdir(DOWNLOAD_DIR):
                        if fname.startswith(f"{vidid}_{prefix}") and not fname.endswith(".jpg"):
                            full_p = os.path.join(DOWNLOAD_DIR, fname)
                            if os.path.getsize(full_p) > 5000:
                                return full_p
                except Exception as fb_err:
                    logger.error(f"yt-dlp strategy 2 exception: {fb_err}")

                # Strategy 3: Standard yt-dlp without player_client restrictions
                try:
                    std_opts = {
                        'format': 'bestaudio/ba/b' if download_type == "audio" else 'best[height<=720]/bestvideo[height<=720]+bestaudio/best',
                        'outtmpl': os.path.join(DOWNLOAD_DIR, f"{vidid}_{prefix}.%(ext)s"),
                        'quiet': True,
                        'no_warnings': True,
                        'nocheckcertificate': True,
                        'geo_bypass': True,
                    }
                    if cookie_file:
                        std_opts['cookiefile'] = cookie_file
                    with yt_dlp.YoutubeDL(std_opts) as ydl:
                        ydl.download([youtube_url])
                    for fname in os.listdir(DOWNLOAD_DIR):
                        if fname.startswith(f"{vidid}_{prefix}") and not fname.endswith(".jpg"):
                            full_p = os.path.join(DOWNLOAD_DIR, fname)
                            if os.path.getsize(full_p) > 5000:
                                return full_p
                except Exception as std_err:
                    logger.error(f"yt-dlp strategy 3 exception: {std_err}")
                return None

            loop = asyncio.get_running_loop()
            downloaded_file = await loop.run_in_executor(None, _dl_sync)

        if downloaded_file and os.path.exists(downloaded_file) and os.path.getsize(downloaded_file) > 5000:
            logger.info(f"Successfully obtained {download_type} file: {downloaded_file}")
            return downloaded_file, title, duration_sec, final_thumb
        else:
            logger.error(f"All download methods failed for query: {query_str} (vidid: {vidid}).")
            return None, None, None, None
    except Exception as e:
        logger.error(f"Download media exception: {e}")
        return None, None, None, None


async def get_local_thumbnail(thumb_source: Optional[str] = None, videoid: Optional[str] = None) -> Optional[str]:
    """
    Guarantees a local, valid image file path on disk for Telethon message/inline sending.
    Downloads remote HTTP/HTTPS thumbnails or generates banner if missing.
    """
    if not thumb_source and not videoid:
        return None

    # 1. Check if thumb_source is an existing local file
    if thumb_source and not str(thumb_source).startswith("http"):
        p = str(thumb_source).strip()
        if os.path.exists(p) and os.path.getsize(p) > 1000:
            return os.path.abspath(p)

    os.makedirs("cache", exist_ok=True)
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)

    if not videoid and thumb_source:
        m = re.search(r"(?:vi\/|v=|\/embed\/|\/shorts\/)([a-zA-Z0-9_-]{11})", str(thumb_source))
        if m:
            videoid = m.group(1)

    # 2. Check if cache or downloads already has a final banner or thumb
    if videoid:
        final_banner = os.path.join("cache", f"{videoid}_final.png")
        if os.path.exists(final_banner) and os.path.getsize(final_banner) > 1000:
            return os.path.abspath(final_banner)
        raw_thumb = os.path.join(DOWNLOAD_DIR, f"{videoid}_thumb.jpg")
        if os.path.exists(raw_thumb) and os.path.getsize(raw_thumb) > 1000:
            return os.path.abspath(raw_thumb)

    # 3. Try generating rich banner via thumb_gen with timeout
    if videoid:
        try:
            from villain_ads_bot.thumb_gen import gen_thumb
            gen_path = await asyncio.wait_for(gen_thumb(videoid), timeout=3.5)
            if gen_path and os.path.exists(gen_path) and os.path.getsize(gen_path) > 1000:
                return os.path.abspath(gen_path)
        except Exception as e:
            logger.debug(f"gen_thumb note in get_local_thumbnail: {e}")

    # 4. Download remote thumbnail URL with browser User-Agent
    urls_to_try = []
    if thumb_source and str(thumb_source).startswith("http"):
        urls_to_try.append(str(thumb_source))
    if videoid:
        urls_to_try.extend([
            f"https://img.youtube.com/vi/{videoid}/hqdefault.jpg",
            f"https://img.youtube.com/vi/{videoid}/mqdefault.jpg",
            f"https://img.youtube.com/vi/{videoid}/0.jpg"
        ])

    target_name = f"{videoid}_thumb.jpg" if videoid else f"thumb_{int(time.time())}.jpg"
    dest_path = os.path.join(DOWNLOAD_DIR, target_name)

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }

    import aiohttp
    async with aiohttp.ClientSession(headers=headers) as session:
        for url in urls_to_try:
            try:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                    if resp.status == 200:
                        content = await resp.read()
                        if len(content) > 1000:
                            with open(dest_path, "wb") as f:
                                f.write(content)
                            return os.path.abspath(dest_path)
            except Exception:
                continue

    return None


async def call_gpt_api(api_key: str, user_message: str) -> str:
    """
    Calls OpenAI GPT-3.5 API using standard urllib to prevent external library issues.
    """
    url = "https://api.openai.com/v1/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}"
    }
    data = {
        "model": "gpt-3.5-turbo",
        "messages": [
            {"role": "system", "content": "You are a helpful automated assistant."},
            {"role": "user", "content": user_message}
        ],
        "max_tokens": 150
    }
    
    def _send():
        req = urllib.request.Request(
            url, 
            data=json.dumps(data).encode("utf-8"), 
            headers=headers, 
            method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                res = json.loads(response.read().decode("utf-8"))
                return res["choices"][0]["message"]["content"].strip()
        except Exception as err:
            logger.error(f"GPT API request error: {err}")
            return "⚠️ GPT Assistant temporarily unavailable."

    return await asyncio.to_thread(_send)

async def join_vc(client: TelegramClient, peer_id: int) -> bool:
    """
    Attempts to join the active voice call of a group/channel using native MTProto JoinGroupCallRequest.
    """
    try:
        from telethon.tl.functions.channels import GetFullChannelRequest
        from telethon.tl.functions.messages import GetFullChatRequest
        from telethon.tl.functions.phone import JoinGroupCallRequest
        from telethon.tl.types import InputGroupCall, DataJSON, Channel, GroupCallDiscarded
        import random
        
        entity = await client.get_entity(peer_id)
        if isinstance(entity, Channel):
            full = await client(GetFullChannelRequest(entity))
        else:
            full = await client(GetFullChatRequest(entity.id))
            
        group_call = full.full_chat.call
        if group_call and not isinstance(group_call, GroupCallDiscarded):
            for attempt in range(5):
                random_ssrc = random.randint(100000, 999999999)
                try:
                    params_json = f'{{"transport":{{"webrtc":true}},"muted":true,"video_stopped":true,"ssrc":{random_ssrc}}}'
                    await client(JoinGroupCallRequest(
                        call=InputGroupCall(
                            id=group_call.id,
                            access_hash=group_call.access_hash
                        ),
                        join_as=await client.get_input_entity('me'),
                        params=DataJSON(data=params_json),
                        muted=True
                    ))
                    logger.info(f"Successfully joined VC for peer {peer_id} with SSRC {random_ssrc}")
                    return True
                except Exception as j_err:
                    err_s = str(j_err).lower()
                    if "ssrc" in err_s or "duplicate" in err_s:
                        await asyncio.sleep(0.5)
                        continue
                    elif "already" in err_s or "participant" in err_s:
                        return True
                    else:
                        logger.warning(f"Native join VC error on attempt {attempt}: {j_err}")
                        break
        else:
            logger.debug(f"No active VC found for peer {peer_id}")
    except Exception as e:
        logger.warning(f"Could not join VC for peer {peer_id}: {e}")
    return False


async def get_peer_from_link(client: TelegramClient, link: str):
    """
    Resolves a group/channel link or username to a chat entity,
    joining the channel/group if the userbot is not already a member.
    Robustly supports private invite links (+hash, joinchat/hash), usernames, and numeric IDs.
    """
    if not link:
        return None
        
    link_clean = str(link).strip().strip('\'"`()[]{}<> \t\n\r')
    if not link_clean:
        return None
        
    from telethon.tl.functions.messages import CheckChatInviteRequest, ImportChatInviteRequest
    from telethon.tl.functions.channels import JoinChannelRequest
    from telethon.tl.types import ChatInviteAlready, ChatInvite, Channel, Chat
    from telethon.errors import (
        UserAlreadyParticipantError,
        InviteRequestSentError,
        InviteHashExpiredError,
        InviteHashInvalidError
    )
    
    # 1. Check if link is a numeric ID (e.g. -100123456789 or 123456789)
    if link_clean.lstrip("-").isdigit():
        c_id = int(link_clean)
        for candidate in (c_id, int(f"-100{abs(c_id)}")):
            try:
                ent = await asyncio.wait_for(client.get_entity(candidate), timeout=15.0)
                if ent:
                    return ent
            except Exception:
                pass
        try:
            async def _scan_num():
                async for dialog in client.iter_dialogs(limit=200):
                    if dialog.id in (c_id, int(f"-100{abs(c_id)}")):
                        return dialog.entity
                return None
            found = await asyncio.wait_for(_scan_num(), timeout=15.0)
            if found:
                return found
        except Exception:
            pass

    # 2. Internal channel links (e.g. t.me/c/123456789/123 or t.me/c/123456789)
    c_match = re.search(r'(?:t\.me|telegram\.(?:me|dog|org))/c/(\d+)', link_clean, re.IGNORECASE)
    if c_match:
        raw_cid = int(c_match.group(1))
        for candidate in (int(f"-100{raw_cid}"), raw_cid, -raw_cid):
            try:
                ent = await asyncio.wait_for(client.get_entity(candidate), timeout=15.0)
                if ent:
                    return ent
            except Exception:
                pass
        try:
            async def _scan_internal():
                async for dialog in client.iter_dialogs(limit=200):
                    if dialog.id in (int(f"-100{raw_cid}"), raw_cid, -raw_cid):
                        return dialog.entity
                return None
            found = await asyncio.wait_for(_scan_internal(), timeout=15.0)
            if found:
                return found
        except Exception:
            pass

    # 3. Extract private invite hash if link is an invite link
    # Matches t.me/+hash, t.me/joinchat/hash, telegram.me/+hash, tg://join?invite=hash, +hash, etc.
    hash_match = re.search(r'(?:(?:t\.me|telegram\.(?:me|dog|org))/(?:joinchat/|\+)|tg://join\?invite=|^[+]|^joinchat/)([a-zA-Z0-9_-]+)', link_clean, re.IGNORECASE)
    hash_val = None
    if hash_match:
        hash_val = hash_match.group(1).strip()
    elif link_clean.startswith("+"):
        hash_val = link_clean[1:].split('/')[0].split('?')[0].strip()
    elif "joinchat/" in link_clean:
        hash_val = link_clean.split("joinchat/")[-1].split('/')[0].split('?')[0].strip()
    elif "+" in link_clean and "t.me" in link_clean:
        hash_val = link_clean.split("+")[-1].split('/')[0].split('?')[0].strip()

    if hash_val:
        invite_info = None
        # First, check the invite
        try:
            invite_info = await asyncio.wait_for(client(CheckChatInviteRequest(hash_val)), timeout=15.0)
            if isinstance(invite_info, ChatInviteAlready):
                try:
                    return await asyncio.wait_for(client.get_entity(invite_info.chat), timeout=15.0)
                except Exception:
                    return invite_info.chat
        except UserAlreadyParticipantError:
            pass
        except (InviteHashExpiredError, InviteHashInvalidError) as e_chk:
            logger.debug(f"Invite link unusable for hash {hash_val}: {e_chk}")
            return None
        except Exception as e_chk:
            if _flood_wait_seconds(e_chk):
                logger.warning(f"FloodWait checking invite {hash_val}: {e_chk}")
                return None
            logger.warning(f"CheckChatInviteRequest error for hash {hash_val}: {e_chk}")

        # If not already returned, try importing/joining the invite
        try:
            updates = await asyncio.wait_for(client(ImportChatInviteRequest(hash_val)), timeout=15.0)
            if updates and hasattr(updates, 'chats') and updates.chats:
                try:
                    return await asyncio.wait_for(client.get_entity(updates.chats[0]), timeout=15.0)
                except Exception:
                    return updates.chats[0]
        except UserAlreadyParticipantError:
            logger.info(f"User is already a participant of {hash_val}")
        except InviteRequestSentError:
            logger.info(f"Join request sent for {hash_val}")
        except (InviteHashExpiredError, InviteHashInvalidError) as e_imp:
            logger.debug(f"Invite link unusable for hash {hash_val}: {e_imp}")
            return None
        except Exception as e_imp:
            if _flood_wait_seconds(e_imp):
                logger.warning(f"FloodWait importing invite {hash_val}: {e_imp}")
                return None
            logger.warning(f"ImportChatInviteRequest error for hash {hash_val}: {e_imp}")

        # Re-check if invite now returns ChatInviteAlready or ChatInvite with title
        try:
            recheck = await asyncio.wait_for(client(CheckChatInviteRequest(hash_val)), timeout=15.0)
            if isinstance(recheck, ChatInviteAlready):
                try:
                    return await asyncio.wait_for(client.get_entity(recheck.chat), timeout=15.0)
                except Exception:
                    return recheck.chat
            elif not invite_info and hasattr(recheck, "title"):
                invite_info = recheck
        except Exception:
            pass

        # If we have title from invite_info, search dialogs for exact match
        target_title = getattr(invite_info, "title", None) if invite_info else None
        if target_title:
            target_norm = target_title.strip().lower()
            try:
                async def _scan_title():
                    async for dialog in client.iter_dialogs(limit=200):
                        d_name = (dialog.name or getattr(dialog.entity, "title", "") or "").strip().lower()
                        if d_name and d_name == target_norm:
                            return dialog.entity
                    return None
                found = await asyncio.wait_for(_scan_title(), timeout=15.0)
                if found:
                    return found
            except Exception:
                pass

        return None

    # 4. Public username or link (e.g. @groupname or https://t.me/groupname?videochat)
    clean_target = link_clean.split('?')[0].rstrip('/')
    username_match = re.search(r'(?:t\.me|telegram\.(?:me|dog|org))/([a-zA-Z0-9_]+)', clean_target, re.IGNORECASE)
    if username_match:
        username = username_match.group(1).strip()
    else:
        username = clean_target.replace('@', '').strip()

    if username and username.lower() not in ("joinchat", "c", "addstickers", "share"):
        if _is_target_cached_invalid(username):
            return None
        try:
            # Resolve first if already accessible, only join if needed
            try:
                return await asyncio.wait_for(client.get_entity(username), timeout=15.0)
            except Exception as e_first:
                if _flood_wait_seconds(e_first):
                    logger.warning(f"FloodWait resolving public target {username}: {e_first}")
                    return None
            async with _join_channel_semaphore:
                try:
                    await asyncio.wait_for(client(JoinChannelRequest(username)), timeout=15.0)
                except Exception as e_join:
                    if _flood_wait_seconds(e_join):
                        logger.warning(f"FloodWait joining public target {username}: {e_join}")
                        return None
            return await asyncio.wait_for(client.get_entity(username), timeout=15.0)
        except Exception as e:
            _mark_target_invalid(username)
            logger.warning(f"Failed to get entity for public target {username}: {e}")

    return None

async def join_vc_by_link(client: TelegramClient, link: str) -> tuple:

    """
    Joins a channel/group from a link and joins its active voice chat.
    Returns (success: bool, message: str)
    """
    try:
        entity = await get_peer_from_link(client, link)
        if not entity:
            return False, "Could not resolve or join the group/channel."
            
        # Try to join VC
        from telethon.tl.functions.channels import GetFullChannelRequest
        from telethon.tl.functions.messages import GetFullChatRequest
        from telethon.tl.functions.phone import JoinGroupCallRequest
        from telethon.tl.types import InputGroupCall, DataJSON, Channel, GroupCallDiscarded
        
        if isinstance(entity, Channel):
            full = await client(GetFullChannelRequest(entity))
        else:
            full = await client(GetFullChatRequest(entity.id))
            
        group_call = full.full_chat.call
        if group_call and not isinstance(group_call, GroupCallDiscarded):
            import random
            max_retries = 5
            last_err = None
            for attempt in range(max_retries):
                random_ssrc = random.randint(100000, 999999999)
                params_json = (
                    f'{{"transport":{{"webrtc":true}},"muted":true,'
                    f'"video_stopped":true,"ssrc":{random_ssrc}}}'
                )
                try:
                    my_input_peer = None
                    try:
                        me = await client.get_me()
                        my_input_peer = await client.get_input_entity(me)
                    except Exception:
                        try:
                            my_input_peer = await client.get_input_entity('me')
                        except Exception:
                            pass
                    await client(JoinGroupCallRequest(
                        call=InputGroupCall(
                            id=group_call.id,
                            access_hash=group_call.access_hash
                        ),
                        join_as=my_input_peer or await client.get_input_entity('me'),
                        params=DataJSON(data=params_json),
                        muted=True
                    ))
                    logger.info(f"Successfully joined VC for peer {entity.id} with SSRC {random_ssrc}")
                    chat_title = getattr(entity, 'title', 'Group')
                    return True, f"Successfully joined VC of {chat_title}!", {"group_call": group_call, "ssrc": random_ssrc, "chat_id": entity.id}
                except Exception as join_err:
                    err_str = str(join_err).lower()
                    last_err = join_err
                    if "ssrc" in err_str or "duplicate" in err_str:
                        logger.warning(f"SSRC collision on attempt {attempt + 1}, retrying with new SSRC... Error: {join_err}")
                        await asyncio.sleep(0.5)
                        continue
                    else:
                        break
            raise last_err if last_err else Exception("Failed to join call")
        else:
            chat_title = getattr(entity, 'title', 'Group')
            return False, f"No active voice chat (VC) found in {chat_title}.", None
    except Exception as e:
        logger.warning(f"Error joining VC by link {link}: {e}")
        return False, f"Error: {e}", None


async def generate_silence() -> str:
    """
    Generates a pure-Python silent audio WAV file in the downloads folder.
    Requires zero external FFmpeg commands and never fails.
    """
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    file_path = os.path.abspath(os.path.join(DOWNLOAD_DIR, "silence.wav"))
    if os.path.exists(file_path) and os.path.getsize(file_path) > 100000:
        return file_path
    try:
        import wave
        with wave.open(file_path, "wb") as f:
            f.setnchannels(1)
            f.setsampwidth(2)
            f.setframerate(48000)
            # 60 seconds of silent audio frames (48000 * 2 * 60 bytes)
            f.writeframes(b'\x00' * (48000 * 2 * 60))
        logger.info(f"Generated silence.wav successfully at {file_path}")
    except Exception as e:
        logger.error(f"Failed to generate silence.wav: {e}")
    return file_path


def extract_media_info(msg):
    """
    Extracts media object, title, and duration from a message containing audio/voice/video/video_note/document.
    """
    if not msg:
        return None, None, 30

    media = (
        getattr(msg, "audio", None) or
        getattr(msg, "voice", None) or
        getattr(msg, "video", None) or
        getattr(msg, "video_note", None) or
        getattr(msg, "gif", None)
    )
    if not media and getattr(msg, "document", None):
        doc = msg.document
        mime = (getattr(doc, "mime_type", "") or "").lower()
        file_name = (getattr(getattr(msg, "file", None), "name", "") or "").lower()
        ext = os.path.splitext(file_name)[1].lower() if file_name else ""
        media_exts = {
            ".mp3", ".ogg", ".opus", ".m4a", ".wav", ".flac", ".aac", ".wma",
            ".mp4", ".mkv", ".webm", ".avi", ".mov", ".flv", ".3gp", ".ts", ".m4v"
        }
        if mime.startswith("audio/") or mime.startswith("video/") or ext in media_exts:
            media = doc

    if not media and getattr(msg, "media", None):
        med = msg.media
        if hasattr(med, "document"):
            media = med.document
        elif hasattr(med, "video"):
            media = med.video
            
    if not media:
        return None, None, 30
        
    title = "Uploaded Media"
    duration = 30
    
    # Extract title
    file_name = getattr(getattr(msg, "file", None), "name", None)
    if getattr(msg, "voice", None):
        title = "Voice Message Recording"
    elif getattr(msg, "video_note", None):
        title = "Video Note Recording"
    elif file_name:
        title = file_name
    elif getattr(msg, "video", None):
        title = "Video File"
    elif getattr(msg, "audio", None):
        title = None
        for attr in getattr(media, "attributes", []):
            if hasattr(attr, "title") and attr.title:
                performer = getattr(attr, "performer", "")
                title = f"{performer} - {attr.title}" if performer else attr.title
                break
        title = title or "Audio File"
    elif getattr(msg, "document", None):
        title = getattr(msg.document, "file_name", None) or "Document Media"
        
    # Extract duration
    for attr in getattr(media, "attributes", []):
        if hasattr(attr, "duration") and attr.duration:
            try:
                duration = int(float(attr.duration))
                break
            except Exception:
                pass
            
    return media, title, duration


async def get_group_call_info(client: TelegramClient, link_or_id: str):

    """
    Resolves link/ID/username to the Telegram entity and its active call details.
    """
    entity = await get_peer_from_link(client, link_or_id)
    if not entity:
        return None, None
        
    from telethon.tl.functions.channels import GetFullChannelRequest
    from telethon.tl.functions.messages import GetFullChatRequest
    from telethon.tl.types import Channel, GroupCallDiscarded
    
    try:
        if isinstance(entity, Channel):
            full = await client(GetFullChannelRequest(entity))
        else:
            full = await client(GetFullChatRequest(entity.id))
            
        group_call = full.full_chat.call
        if group_call and not isinstance(group_call, GroupCallDiscarded):
            return entity, group_call
    except Exception as e:
        logger.error(f"Error getting group call info for {link_or_id}: {e}")
    return entity, None



def _flood_wait_seconds(exc) -> int:
    """
    Returns the number of seconds of a flood wait exception (0 if it is not
    a flood wait). Used to let the caller wait instead of silently failing.
    """
    for attr in ("seconds", "timeout"):
        value = getattr(exc, attr, None)
        if isinstance(value, (int, float)) and value > 0:
            return int(value)
    text = str(exc).lower()
    if "floodwait" in text or "flood wait" in text or "wait of" in text:
        import re
        match = re.search(r"wait of (\d+) second", text)
        if match:
            return int(match.group(1))
    return 0


async def join_channel_detailed(client: TelegramClient, ch: str, extract_addlist: bool = False) -> tuple:
    """
    Attempts to join a single channel or group by invite link or username.
    When extract_addlist=True and `ch` is an addlist folder link, joins the chats
    and immediately removes the folder while keeping all joined groups.
    Returns (success: bool, reason: str).
    """
    from telethon.tl.functions.channels import JoinChannelRequest
    from telethon.tl.functions.messages import ImportChatInviteRequest
    import re
    
    if not ch:
        return False, "Empty link or username"
        
    ch_clean = re.sub(r'<[^>]+>', '', str(ch)).strip()
    ch_clean = ch_clean.strip('\'"`()[]{}<> \t\n\r')
    if not ch_clean:
        return False, "Invalid link format"

    if _is_target_cached_invalid(ch_clean):
        return False, "Target cached as invalid/unreachable"

    if not client:
        return False, "Userbot client not connected"

    prev_flood_thresh = getattr(client, "flood_sleep_threshold", 60)
    try:
        # Disable Telethon's silent internal flood sleep so FloodWaitError is
        # surfaced immediately to the caller/joiner instead of appearing hung.
        try:
            client.flood_sleep_threshold = 0
        except Exception:
            pass

        if hasattr(client, "is_connected") and not client.is_connected():
            await asyncio.wait_for(client.connect(), timeout=15.0)

        addlist_match = re.search(
            r'(?:(?:t\.me|telegram\.(?:me|dog|org))/addlist/|tg://addlist\?slug=)([a-zA-Z0-9_-]+)',
            ch_clean,
            re.IGNORECASE,
        )
        if addlist_match:
            from telethon.tl.functions.chatlists import (
                CheckChatlistInviteRequest,
                JoinChatlistInviteRequest,
                LeaveChatlistRequest,
            )
            from telethon.tl.types.chatlists import ChatlistInvite, ChatlistInviteAlready
            from telethon.tl.types import (
                PeerChannel, PeerChat, PeerUser,
                InputPeerChannel, InputPeerChat, InputPeerUser,
                InputChatlistDialogFilter,
            )

            async def _delete_folder_keep_chats(fid: int) -> bool:
                if not fid:
                    return False
                try:
                    await asyncio.wait_for(
                        client(LeaveChatlistRequest(chatlist=InputChatlistDialogFilter(filter_id=fid), peers=[])),
                        timeout=15.0,
                    )
                    return True
                except Exception as lf_err:
                    logger.warning(f"Could not delete folder {fid} while keeping chats: {lf_err}")
                    return False

            slug = addlist_match.group(1).strip()
            invite_res = await asyncio.wait_for(
                client(CheckChatlistInviteRequest(slug=slug)),
                timeout=20.0,
            )

            already_filter_id = None

            async def _unarchive_peers(peers_list):
                if not peers_list:
                    return
                from telethon.tl.functions.folders import EditPeerFoldersRequest
                from telethon.tl.types import InputFolderPeer
                try:
                    fp = [InputFolderPeer(peer=p, folder_id=0) for p in peers_list]
                    await asyncio.wait_for(client(EditPeerFoldersRequest(folder_peers=fp)), timeout=15.0)
                except Exception:
                    for p in peers_list:
                        try:
                            await asyncio.wait_for(
                                client(EditPeerFoldersRequest(folder_peers=[InputFolderPeer(peer=p, folder_id=0)])),
                                timeout=8.0,
                            )
                        except Exception:
                            pass

            if isinstance(invite_res, ChatlistInviteAlready):
                already_filter_id = getattr(invite_res, "filter_id", None)
                raw_peers = list(getattr(invite_res, "missing_peers", None) or [])
                if not raw_peers:
                    if extract_addlist and already_filter_id:
                        removed = await _delete_folder_keep_chats(already_filter_id)
                        # Unarchive any already_peers so they appear in main chat list
                        already_raw = list(getattr(invite_res, "already_peers", None) or [])
                        chat_map_a = {c.id: c for c in (getattr(invite_res, "chats", None) or [])}
                        unarch_ips = []
                        for ap in already_raw:
                            if isinstance(ap, PeerChannel) and ap.channel_id in chat_map_a:
                                ah = getattr(chat_map_a[ap.channel_id], "access_hash", None)
                                if ah is not None:
                                    unarch_ips.append(InputPeerChannel(ap.channel_id, ah))
                            elif isinstance(ap, PeerChat):
                                unarch_ips.append(InputPeerChat(ap.chat_id))
                        await _unarchive_peers(unarch_ips)
                        if removed:
                            return True, "Extracted groups & deleted folder (unarchived)"
                    return True, "Already joined all chats in addlist"
            elif isinstance(invite_res, ChatlistInvite):
                raw_peers = list(getattr(invite_res, "peers", None) or [])
            else:
                raw_peers = []

            chat_map = {c.id: c for c in (getattr(invite_res, "chats", None) or [])}
            user_map = {u.id: u for u in (getattr(invite_res, "users", None) or [])}

            input_peers = []
            channel_peers = []
            for p in raw_peers:
                if isinstance(p, PeerChannel) and p.channel_id in chat_map:
                    c = chat_map[p.channel_id]
                    ah = getattr(c, "access_hash", None)
                    if ah is not None:
                        ip = InputPeerChannel(c.id, ah)
                        input_peers.append(ip)
                        channel_peers.append(ip)
                elif isinstance(p, PeerChat) and p.chat_id in chat_map:
                    input_peers.append(InputPeerChat(p.chat_id))
                elif isinstance(p, PeerUser) and p.user_id in user_map:
                    u = user_map[p.user_id]
                    ah = getattr(u, "access_hash", None)
                    if ah is not None:
                        input_peers.append(InputPeerUser(u.id, ah))

            if not input_peers:
                return False, "No joinable chats found in addlist"

            try:
                upd_res = await asyncio.wait_for(
                    client(JoinChatlistInviteRequest(slug=slug, peers=input_peers)),
                    timeout=25.0,
                )
                if extract_addlist:
                    await asyncio.sleep(1.0)
                    fid = already_filter_id
                    if not fid:
                        for upd in (getattr(upd_res, "updates", None) or []):
                            if type(upd).__name__ == "UpdateDialogFilter" and getattr(upd, "id", None):
                                fid = upd.id
                                break
                    if not fid:
                        try:
                            recheck = await asyncio.wait_for(
                                client(CheckChatlistInviteRequest(slug=slug)),
                                timeout=15.0,
                            )
                            if isinstance(recheck, ChatlistInviteAlready):
                                fid = getattr(recheck, "filter_id", None)
                        except Exception:
                            pass
                    removed = await _delete_folder_keep_chats(fid) if fid else False
                    await _unarchive_peers(input_peers)
                    logger.info(f"Joined addlist {slug} & deleted folder={removed} (kept & unarchived {len(input_peers)} chats)")
                    return True, (
                        f"Joined {len(input_peers)} chats & deleted folder (kept in main list)"
                        if removed else f"Joined {len(input_peers)} chats from addlist"
                    )
                logger.info(f"Successfully joined addlist {slug} ({len(input_peers)} chats)")
                return True, f"Joined addlist ({len(input_peers)} chats)"
            except Exception as e_addlist:
                if _flood_wait_seconds(e_addlist):
                    raise
                # Non-premium accounts often hit CHATLISTS_TOO_REACHED (max 2 folders);
                # fall back to joining each channel/group individually.
                if channel_peers:
                    joined_cnt = 0
                    for ip in channel_peers:
                        try:
                            await asyncio.wait_for(client(JoinChannelRequest(ip)), timeout=20.0)
                            joined_cnt += 1
                        except Exception as e_ch:
                            fw = _flood_wait_seconds(e_ch)
                            if fw:
                                if fw <= 30:
                                    await asyncio.sleep(fw + 1)
                                    try:
                                        await asyncio.wait_for(client(JoinChannelRequest(ip)), timeout=20.0)
                                        joined_cnt += 1
                                    except Exception:
                                        pass
                                continue
                            err_ch = str(e_ch).lower()
                            if "already" in err_ch or "user_already_participant" in err_ch or "request" in err_ch:
                                joined_cnt += 1
                        await asyncio.sleep(1.0)
                    if joined_cnt > 0:
                        if extract_addlist:
                            await _unarchive_peers(channel_peers)
                        return True, f"Joined {joined_cnt}/{len(channel_peers)} chats from addlist"
                raise e_addlist

        async def _try_join_linked_discussion(joined_upd=None, fallback_ref=None) -> str:
            """If the joined entity is a broadcast channel with a linked discussion group, auto-join it."""
            try:
                from telethon.tl.functions.channels import GetFullChannelRequest
                from telethon.tl.types import Channel, InputPeerChannel

                chan_ent = None
                if joined_upd is not None:
                    for c in (getattr(joined_upd, "chats", None) or []):
                        if isinstance(c, Channel) and getattr(c, "broadcast", False):
                            chan_ent = c
                            break
                if chan_ent is None and fallback_ref is not None:
                    ent = await asyncio.wait_for(client.get_entity(fallback_ref), timeout=10.0)
                    if isinstance(ent, Channel) and getattr(ent, "broadcast", False):
                        chan_ent = ent
                if chan_ent is None:
                    return ""

                full = await asyncio.wait_for(client(GetFullChannelRequest(chan_ent)), timeout=12.0)
                linked_id = getattr(getattr(full, "full_chat", None), "linked_chat_id", None)
                if not linked_id:
                    return ""

                linked_peer = None
                for c in (getattr(full, "chats", None) or []):
                    if getattr(c, "id", None) == linked_id and getattr(c, "access_hash", None) is not None:
                        linked_peer = InputPeerChannel(c.id, c.access_hash)
                        break
                if linked_peer is None:
                    linked_peer = await asyncio.wait_for(client.get_input_entity(linked_id), timeout=10.0)

                try:
                    await asyncio.wait_for(client(JoinChannelRequest(linked_peer)), timeout=15.0)
                    logger.info(f"Auto-joined linked discussion group {linked_id} for channel {ch_clean}")
                    return " + linked discussion group"
                except Exception as disc_err:
                    d_low = str(disc_err).lower()
                    if "already" in d_low or "user_already_participant" in d_low:
                        return " + discussion group (already joined)"
                    if "request" in d_low or "invite_request_sent" in d_low:
                        return " + discussion group (request sent)"
                    logger.debug(f"Could not auto-join discussion group {linked_id}: {disc_err}")
                    return ""
            except Exception as ex:
                logger.debug(f"Linked discussion check skipped for {ch_clean}: {ex}")
                return ""

        join_hash_match = re.search(r'(?:(?:t\.me|telegram\.(?:me|dog|org))/(?:joinchat/|\+)|tg://join\?invite=|^[+]|^joinchat/)([a-zA-Z0-9_-]+)', ch_clean, re.IGNORECASE)
        joined_upd = None
        fallback_ref = None

        if join_hash_match:
            hash_val = join_hash_match.group(1).strip()
            try:
                joined_upd = await asyncio.wait_for(client(ImportChatInviteRequest(hash_val)), timeout=20.0)
            except Exception as e_invite:
                err_inv = str(e_invite).lower()
                if "already" in err_inv or "user_already_participant" in err_inv:
                    disc_note = await _try_join_linked_discussion(fallback_ref=ch_clean)
                    return True, f"Already a member{disc_note}"
                if "request" in err_inv or "invite_request_sent" in err_inv or "inviterequestsent" in err_inv:
                    return True, "Join request sent"
                raise e_invite
        else:
            username_match = re.search(r'(?:t\.me|telegram\.(?:me|dog|org))/([a-zA-Z0-9_]+)', ch_clean, re.IGNORECASE)
            if username_match:
                username = username_match.group(1).strip()
            else:
                username = ch_clean.replace('@', '').strip()
            fallback_ref = username

            try:
                joined_upd = await asyncio.wait_for(client(JoinChannelRequest(username)), timeout=20.0)
            except Exception as e_join:
                err_j = str(e_join).lower()
                if "already" in err_j or "user_already_participant" in err_j:
                    disc_note = await _try_join_linked_discussion(fallback_ref=username)
                    return True, f"Already a member{disc_note}"
                if "request" in err_j or "invite_request_sent" in err_j or "inviterequestsent" in err_j:
                    return True, "Join request sent"
                raise e_join

        disc_note = await _try_join_linked_discussion(joined_upd=joined_upd, fallback_ref=fallback_ref)
        logger.info(f"Successfully joined channel/group: {ch_clean}{disc_note}")
        return True, f"Joined successfully{disc_note}"
    except asyncio.TimeoutError:
        logger.warning(f"Timeout joining channel {ch_clean}")
        return False, "Connection timed out"
    except Exception as e:
        if _flood_wait_seconds(e):
            raise
        err_msg = str(e).lower()
        if "already" in err_msg or "already participant" in err_msg or "user_already_participant" in err_msg:
            return True, "Already a member"
        if "request" in err_msg or "invite_request_sent" in err_msg or "inviterequestsent" in err_msg:
            return True, "Join request sent"
        if "banned" in err_msg or "user_banned_in_channel" in err_msg:
            _mark_target_invalid(ch_clean)
            return False, "Userbot is banned in this group/channel"
        if "private" in err_msg or "channel_private" in err_msg:
            _mark_target_invalid(ch_clean)
            return False, "Group is private or link is inaccessible"
        if "expired" in err_msg or "invite_hash_expired" in err_msg:
            _mark_target_invalid(ch_clean)
            return False, "Invite link has expired"
        if "invalid" in err_msg or "invite_hash_invalid" in err_msg:
            _mark_target_invalid(ch_clean)
            return False, "Invite link is invalid"
        if "users_too_much" in err_msg:
            return False, "Group reached maximum members limit"
        logger.warning(f"Failed to join channel {ch_clean}: {e}")
        return False, str(e)
    finally:
        try:
            client.flood_sleep_threshold = prev_flood_thresh
        except Exception:
            pass


async def join_channel_single(client: TelegramClient, ch: str) -> bool:
    """
    Attempts to join a single channel or group by invite link or username.
    Returns True if successfully joined, already in it, or join request was sent.
    """
    ok, _ = await join_channel_detailed(client, ch)
    return ok


async def leave_chat_single(client: TelegramClient, ch: str) -> bool:
    """
    Attempts to leave a channel or group by link, username, or ID.
    """
    from telethon.tl.functions.channels import LeaveChannelRequest
    from telethon.tl.functions.messages import DeleteChatUserRequest
    import re
    if not ch:
        return False
    ch_clean = re.sub(r'<[^>]+>', '', str(ch)).strip().strip('\'"`()[]{}<> \t\n\r')
    if not ch_clean:
        return False
    try:
        entity = await get_peer_from_link(client, ch_clean)
        if not entity:
            return False
            
        from telethon.tl.types import Channel
        if isinstance(entity, Channel):
            await client(LeaveChannelRequest(entity))
        else:
            await client(DeleteChatUserRequest(
                chat_id=entity.id,
                user_id=await client.get_input_entity('me')
            ))
        logger.info(f"Successfully left channel/group: {ch_clean}")
        return True
    except Exception as e:
        logger.warning(f"Failed to leave channel/group {ch_clean}: {e}")
        return False


async def force_join_channels(client: TelegramClient, channels: list, session_id: str = None):
    """
    Forcibly joins the userbot to a list of channels or invite links.
    Uses asyncio.gather with a semaphore for fast parallel joining.
    """
    # Load already joined list if session_id is provided
    sess_data = None
    already_joined = []
    if session_id:
        sess_data = database.get_session(session_id)
        if sess_data:
            already_joined = sess_data.get("joined_channels", [])

    # Filter out channels that are already joined or empty
    pending = []
    for ch in channels:
        ch_clean = ch.strip()
        if not ch_clean:
            continue
        if ch_clean in already_joined:
            logger.info(f"Skipping auto-join for already joined channel: {ch_clean}")
            continue
        pending.append(ch_clean)

    if not pending:
        return

    # Join pending channels sequentially with safe delays between joins (bypasses anti-spam)
    joined_now = []
    for ch_clean in pending:
        try:
            success = await join_channel_single(client, ch_clean)
        except Exception as join_exc:
            # A flood limit must not abort the whole auto-join list.
            seconds = _flood_wait_seconds(join_exc)
            if not seconds:
                logger.warning(f"Auto-join failed for {ch_clean}: {join_exc}")
                continue
            seconds = min(seconds, 900)
            logger.warning(f"Flood wait of {seconds}s during auto-join - waiting.")
            await asyncio.sleep(seconds)
            try:
                success = await join_channel_single(client, ch_clean)
            except Exception as retry_exc:
                logger.warning(f"Auto-join failed for {ch_clean}: {retry_exc}")
                success = False
        if success:
            joined_now.append(ch_clean)
        # Sleep 3-5 seconds between channel joins to prevent anti-spam triggers
        await asyncio.sleep(random.uniform(3.0, 5.0))

    # Save newly joined channels to MongoDB
    if sess_data and joined_now:
        sess_data = database.get_session(session_id)
        if sess_data:
            current_joined = sess_data.setdefault("joined_channels", [])
            for c in joined_now:
                if c not in current_joined:
                    current_joined.append(c)
            database.save_session(sess_data)

BRAND_NAME_MAX = 64
BRAND_BIO_MAX = 70


def _is_cloned_session(session_data: dict) -> bool:
    """Returns True when the session currently carries an active cloned profile."""
    if not session_data:
        return False
    return bool(session_data.get("is_cloned") is True)


def _strip_trailing_suffix(value: str, suffix: str) -> str:
    """Removes a trailing branding suffix from a value (if present)."""
    return utils.strip_branding(value, [suffix] if suffix else None)


def _normalize_suffix(suffix: str) -> str:
    """Normalises a branding suffix (see utils.normalize_brand_suffix)."""
    return utils.normalize_brand_suffix(suffix)


def _fit_with_suffix(base: str, suffix: str, limit: int) -> str:
    """
    Joins base + suffix while making sure the SUFFIX is never truncated away.
    (Telegram allows 64 chars for first_name and 70 for the bio.)
    """
    base = (base or "").rstrip()
    suffix = suffix or ""
    if not suffix:
        return base[:limit]
    room = max(1, limit - len(suffix))
    return (base[:room].rstrip() + suffix)[:limit]


async def _revert_branding(client: TelegramClient, session_data: dict):
    """
    Removes a previously applied branding suffix by restoring the stored
    "pure" profile values, or stripping any applied/fallback branding suffixes.
    Updates Telegram profile immediately and cleans MongoDB session fields.
    """
    if not session_data or not client:
        return False

    from telethon.tl.functions.account import UpdateProfileRequest
    from telethon.tl.functions.users import GetFullUserRequest

    try:
        full_user = await client(GetFullUserRequest('me'))
        user_me = full_user.users[0]
        current_name = (user_me.first_name or "").strip()
        current_bio = (full_user.full_user.about or "").strip()

        global_settings = database.get_global_settings() or {}
        brand_name_text = global_settings.get("branding_name_text") or ""
        brand_bio_text = global_settings.get("branding_bio_text") or ""
        brand_username = global_settings.get("branding_username") or ""

        applied_name_suffix = session_data.get("branding_applied_name_suffix") or ""
        applied_bio_suffix = session_data.get("branding_applied_bio_suffix") or ""

        known_name_suffixes = [applied_name_suffix, brand_name_text, f"via @{brand_username}" if brand_username else ""]
        known_bio_suffixes = [applied_bio_suffix, brand_bio_text, f"via @{brand_username}" if brand_username else ""]

        # 1. Determine clean base name
        stored_base_name = session_data.get("branding_base_name") or session_data.get("original_first_name") or session_data.get("original_name")
        clean_stored_name = utils.strip_branding(stored_base_name, known_name_suffixes) if stored_base_name else ""
        clean_current_name = utils.strip_branding(current_name, known_name_suffixes)
        clean_db_name = utils.strip_branding(session_data.get("name") or "", known_name_suffixes)

        target_name = clean_stored_name or clean_current_name or clean_db_name or current_name

        # 2. Determine clean base bio
        stored_base_bio = session_data.get("branding_base_bio") or session_data.get("original_about") or session_data.get("original_bio")
        clean_stored_bio = utils.strip_branding(stored_base_bio, known_bio_suffixes) if stored_base_bio is not None else None
        clean_current_bio = utils.strip_branding(current_bio, known_bio_suffixes)
        clean_db_bio = utils.strip_branding(session_data.get("original_bio") or "", known_bio_suffixes)

        if clean_stored_bio is not None:
            target_bio = clean_stored_bio
        elif clean_current_bio is not None:
            target_bio = clean_current_bio
        elif clean_db_bio is not None:
            target_bio = clean_db_bio
        else:
            target_bio = current_bio

        update_kwargs = {}
        if target_name and target_name != current_name:
            update_kwargs["first_name"] = target_name[:BRAND_NAME_MAX]
        if target_bio is not None and target_bio != current_bio:
            update_kwargs["about"] = target_bio[:BRAND_BIO_MAX]

        if update_kwargs:
            try:
                await client(UpdateProfileRequest(**update_kwargs))
                logger.info(f"Branding successfully reverted on Telegram for {session_data.get('phone')}: {update_kwargs}")
            except Exception as up_err:
                logger.warning(f"Failed to update profile on Telegram for {session_data.get('phone')}: {up_err}")

        # Update database session record to pure values
        session_data["branding_applied_name_suffix"] = ""
        session_data["branding_applied_bio_suffix"] = ""
        session_data["branding_base_name"] = target_name
        session_data["branding_base_bio"] = target_bio
        if target_name:
            session_data["name"] = target_name
        try:
            database.save_session(session_data)
        except Exception as s_err:
            logger.warning(f"Could not save session after revert: {s_err}")
        return True
    except Exception as e:
        logger.warning(f"Could not revert branding: {e}")
        return False

revert_branding_for_session = _revert_branding


async def apply_branding(client: TelegramClient, branding_username: str, session_data: dict):
    """
    Applies (or refreshes) the branding suffix on the userbot profile name/bio.
    Branding is ONLY for name and bio. Never username.
    """
    if not session_data or not client:
        return

    from telethon.tl.functions.users import GetFullUserRequest
    from telethon.tl.functions.account import UpdateProfileRequest

    try:
        global_settings = database.get_global_settings() or {}
        branding_lock = global_settings.get("branding_lock", True)

        # 1. PROTECT CLONED AND CUSTOM PROFILES:
        if _is_cloned_session(session_data) and not branding_lock:
            logger.info(f"apply_branding: session {session_data.get('phone')} has an active cloned profile, skipping branding.")
            return

        brand_name_enabled = global_settings.get("branding_name_enabled", False)
        brand_bio_enabled = global_settings.get("branding_bio_enabled", False)

        brand_name_text = _normalize_suffix(global_settings.get("branding_name_text") or "")
        brand_bio_text = _normalize_suffix(global_settings.get("branding_bio_text") or "")

        # Fallback suffix only if explicitly configured in name/bio text
        fallback_suffix = f" via @{branding_username.strip()}" if branding_username and branding_username.strip() else ""
        name_suffix = brand_name_text if brand_name_text else (fallback_suffix if brand_name_enabled else "")
        bio_suffix = brand_bio_text if brand_bio_text else (fallback_suffix if brand_bio_enabled else "")

        has_name_branding = bool(brand_name_enabled and name_suffix)
        has_bio_branding = bool(brand_bio_enabled and bio_suffix)

        # 2. Nothing configured any more -> revert to the pure profile.
        if not has_name_branding and not has_bio_branding:
            await _revert_branding(client, session_data)
            return

        full_user = await client(GetFullUserRequest('me'))
        user_me = full_user.users[0]
        full_profile = full_user.full_user

        current_tg_name = (user_me.first_name or "").strip()
        current_tg_bio = (full_profile.about or "").strip()

        prev_name_suffix = _normalize_suffix(session_data.get("branding_applied_name_suffix") or "")
        prev_bio_suffix = _normalize_suffix(session_data.get("branding_applied_bio_suffix") or "")
        stored_base_name = session_data.get("branding_base_name")
        stored_base_bio = session_data.get("branding_base_bio")

        # 3. Work out the "pure" base values (profile WITHOUT any branding).
        known_name_suffixes = [prev_name_suffix, name_suffix]
        known_bio_suffixes = [prev_bio_suffix, bio_suffix]

        if stored_base_name and not _is_cloned_session(session_data):
            base_name = utils.strip_branding(stored_base_name, known_name_suffixes)
        else:
            base_name = utils.strip_branding(current_tg_name, known_name_suffixes)

        if stored_base_bio is not None and not _is_cloned_session(session_data):
            base_bio = utils.strip_branding(stored_base_bio, known_bio_suffixes)
        else:
            base_bio = utils.strip_branding(current_tg_bio, known_bio_suffixes)

        base_name = (base_name or "").strip()
        base_bio = (base_bio or "").strip()

        # 4. Build the final values (suffix always kept intact).
        new_first_name = _fit_with_suffix(base_name, name_suffix, BRAND_NAME_MAX) if has_name_branding else base_name[:BRAND_NAME_MAX]
        new_bio = _fit_with_suffix(base_bio, bio_suffix, BRAND_BIO_MAX) if has_bio_branding else base_bio[:BRAND_BIO_MAX]

        update_kwargs = {}
        if new_first_name and new_first_name != current_tg_name:
            update_kwargs["first_name"] = new_first_name
        if new_bio != current_tg_bio:
            update_kwargs["about"] = new_bio

        if update_kwargs:
            try:
                await client(UpdateProfileRequest(**update_kwargs))
                logger.info(f"Branding applied for {user_me.id}: {list(update_kwargs.keys())}")
            except Exception as up_err:
                err_name = type(up_err).__name__
                if "Frozen" in err_name:
                    logger.warning(
                        f"Account {session_data.get('phone')} is FROZEN by Telegram - branding was skipped."
                    )
                    return
                logger.warning(f"Could not update branding on Telegram for {user_me.id}: {up_err}")
                utils.report_error(f"apply_branding.update:{session_data.get('phone')}", up_err)

        # 5. Persist the pure values + the applied suffixes so a later change
        #    can refresh / revert the branding without stacking suffixes.
        session_data["branding_base_name"] = base_name
        session_data["branding_base_bio"] = base_bio
        session_data["branding_applied_name_suffix"] = name_suffix if has_name_branding else ""
        session_data["branding_applied_bio_suffix"] = bio_suffix if has_bio_branding else ""
        # Legacy keys kept in sync for the restore flow.
        session_data["original_name"] = base_name
        session_data["original_bio"] = base_bio
        try:
            database.save_session(session_data)
        except Exception as save_err:
            logger.debug(f"Could not persist branding state: {save_err}")
    except Exception as e:
        logger.warning(f"Failed to apply branding: {e}")
        utils.report_error(f"apply_branding:{session_data.get('phone') if session_data else 'unknown'}", e)


async def restore_branding(client: TelegramClient, session_data: dict):
    """
    Restores the userbot profile's original (un-branded) name and bio.
    """
    if _is_cloned_session(session_data):
        logger.info(f"restore_branding: session {session_data.get('phone')} has an active cloned profile, skipping restore.")
        return

    from telethon.tl.functions.account import UpdateProfileRequest
    try:
        orig_name = session_data.get("branding_base_name")
        if orig_name is None:
            orig_name = session_data.get("original_name", "")
        orig_bio = session_data.get("branding_base_bio")
        if orig_bio is None:
            orig_bio = session_data.get("original_bio", "")
        if orig_name or orig_bio:
            await client(UpdateProfileRequest(
                first_name=(orig_name or "User")[:BRAND_NAME_MAX],
                about=(orig_bio or "")[:BRAND_BIO_MAX]
            ))
            session_data["branding_applied_name_suffix"] = ""
            session_data["branding_applied_bio_suffix"] = ""
            database.save_session(session_data)
            logger.info("Branding restored successfully.")
    except Exception as e:
        logger.error(f"Failed to restore branding: {e}")
        utils.report_error("restore_branding", e)


class UserBot:
    def __init__(self, session_id: str):
        self.session_id = session_id
        self.phone: Optional[str] = None
        self.client: Optional[TelegramClient] = None
        self.me_id: Optional[int] = None
        self._name = ""
        self._username = ""
        self.is_running = False
        self.broadcast_task: Optional[asyncio.Task] = None
        self.autochat_task: Optional[asyncio.Task] = None
        self.watchdog_task: Optional[asyncio.Task] = None
        self.joined_vcs: Set[int] = set()
        self.tag_cooldown = {}
        self.tag_user_cooldown = {}
        self._auto_reply_counter = 0
        self._autochat_cursor = 0
        # Timestamp of the last auto reply of THIS account (global limiter).
        self._last_reply_ts = 0.0
        self.vc_keepalive_task: Optional[asyncio.Task] = None
        self.current_vc_chat_id: Optional[int] = None
        self.current_vc_link: Optional[str] = None
        self.pytgcalls_client: Optional[object] = None
        # Guards one-time PyTgCalls client creation against concurrent callers.
        self._pytgcalls_lock = asyncio.Lock()
        self._active_media_file: Optional[str] = None
        self.is_muted = True
        self.current_song: Optional[dict] = None
        self._song_started_at = 0.0
        self._song_duration = 0.0
        self.bg_tasks: Set[asyncio.Task] = set()
        
        # Caching attributes to resolve performance bottlenecks
        self.settings = {}
        self.owner_id: Optional[int] = None
        self._welcomed_cache: Set[int] = set()
        self.groups_cache = None
        self.groups_cache_time = 0.0
        self._consecutive_timeouts = 0
        # Only ONE broadcast round may run per account. Without this the
        # background loop and the manual "Broadcast Now" posted every message
        # twice and doubled the flood pressure.
        self._broadcast_lock = asyncio.Lock()
        self._wake_broadcast = asyncio.Event()

    @property
    def name(self) -> str:
        if self._name:
            return self._name
        sess = database.get_session(self.session_id)
        if sess and sess.get("name"):
            self._name = sess.get("name")
            return self._name
        return "UserBot"

    @name.setter
    def name(self, val: str):
        self._name = val

    @property
    def username(self) -> str:
        if self._username:
            return self._username
        sess = database.get_session(self.session_id)
        if sess and sess.get("username"):
            self._username = sess.get("username")
            return self._username
        return ""

    @username.setter
    def username(self, val: str):
        self._username = val

    def reload_settings(self):
        """
        Reloads userbot settings directly from MongoDB into memory and wakes up the broadcast loop.
        """
        sess_data = database.get_session_fresh(self.session_id)
        if not sess_data and getattr(self, "phone", None):
            sess_data = database.get_session_fresh(self.phone)
        if sess_data:
            self.settings = sess_data.get("settings", {})
            if sess_data.get("phone"):
                self.phone = sess_data.get("phone")
            if sess_data.get("user_id"):
                try:
                    self.owner_id = int(sess_data.get("user_id"))
                except Exception:
                    self.owner_id = sess_data.get("user_id")
            if not hasattr(self, "_welcomed_cache") or self._welcomed_cache is None:
                self._welcomed_cache = set()
            self._welcomed_cache.update(sess_data.get("stats", {}).get("welcomed_users", []))
            logger.info(f"Reloaded in-memory settings for userbot {self.session_id}")
            
            # Wake up broadcast loop immediately if settings were updated
            if hasattr(self, "_wake_broadcast") and self._wake_broadcast is not None:
                self._wake_broadcast.set()

            if self.is_running and self.broadcast_task is None:
                self.broadcast_task = asyncio.create_task(self.broadcast_loop())
                logger.info(f"Started the broadcast loop for userbot {self.session_id}.")
            if self.is_running and getattr(self, "autochat_task", None) is None:
                self.autochat_task = asyncio.create_task(self.autochat_loop())

    async def _mark_unauthorized_and_cleanup(
        self,
        reason: str = "❌ Account session expired or requires re-login.",
        status: str = "unauthorized",
    ):
        """
        Marks an unauthorized/dead session safely in the database and stops it,
        WITHOUT deleting session files or credentials so user data is never lost.
        """
        logger.warning(f"Marking userbot session {self.session_id} as {status}: {reason}")
        self.is_running = False
        
        # 1. Disconnect client cleanly with timeout so Connection._recv_loop does not leak
        if self.client:
            try:
                await _safe_disconnect(self.client, timeout=5.0)
            except Exception as e:
                logger.debug(f"Error disconnecting client during auth-cleanup for {self.session_id}: {e}")
        
        # 2. Update status in MongoDB database (preserving session_bytes and session file)
        sess_data = database.get_session(self.session_id)
        if sess_data:
            sess_data["status"] = status
            sess_data["desired_running"] = False
            sess_data["last_error"] = str(reason)[:300]
            database.save_session(sess_data)
                    
        # 3. Remove from manager's running bots list locally
        try:
            from villain_ads_bot.services import userbot_manager
            bot = userbot_manager.find_running_bot(self.session_id)
            for k in list(userbot_manager._running_bots.keys()):
                if userbot_manager._running_bots[k] is self or (bot and userbot_manager._running_bots[k] is bot):
                    userbot_manager._running_bots.pop(k, None)
            logger.info(f"Removed userbot {self.session_id} from running registry.")
        except Exception as manager_err:
            logger.warning(f"Could not remove bot {self.session_id} from manager registry: {manager_err}")

    async def _watchdog_loop(self):
        """
        Background watchdog to keep the userbot connection alive indefinitely,
        auto-reconnect on network interruptions, and keep settings synchronized from MongoDB.
        """
        logger.info(f"Watchdog started for userbot {self.session_id}")
        while self.is_running:
            try:
                await asyncio.sleep(30.0)
                if not self.is_running:
                    break

                # 1. Periodically sync settings from database
                try:
                    sess_data = database.get_session(self.session_id)
                    if sess_data and "settings" in sess_data:
                        self.settings = sess_data["settings"]
                except Exception as sync_err:
                    logger.debug(f"Watchdog settings sync failed for {self.session_id}: {sync_err}")

                # 1.b Honour the "Run Timer" (run_expiry) - stop the userbot when
                #     the configured run time has elapsed.
                try:
                    sess_data = database.get_session(self.session_id)
                    run_expiry = sess_data.get("run_expiry") if sess_data else None
                    if run_expiry:
                        remaining = float(run_expiry) - time.time()
                        if remaining <= 0:
                            logger.info(f"Run timer expired for userbot {self.session_id}. Stopping.")
                            try:
                                sess_data["run_expiry"] = None
                                sess_data.pop("run_expiry", None)
                                sess_data["status"] = "stopped"
                                database.save_session(sess_data)
                            except Exception:
                                pass
                            # Stop in a separate task: stop() cancels the
                            # watchdog task (which is the current one).
                            asyncio.create_task(self.stop())
                            return
                except Exception as timer_err:
                    logger.debug(f"Run timer check failed for {self.session_id}: {timer_err}")

                # 2. Check and maintain Telethon connection
                if self.client:
                    if not self.client.is_connected():
                        logger.info(f"Watchdog: Userbot {self.session_id} disconnected. Reconnecting...")
                        try:
                            await asyncio.wait_for(self.client.connect(), timeout=15.0)
                            if await self.client.is_user_authorized():
                                logger.info(f"Watchdog: Userbot {self.session_id} reconnected successfully.")
                            else:
                                logger.warning(f"Watchdog: Userbot {self.session_id} reconnecting - authorization pending.")
                        except Exception as rec_err:
                            from telethon.errors import (
                                AuthKeyUnregisteredError,
                                AuthKeyDuplicatedError,
                                SessionRevokedError,
                                UserDeactivatedError,
                                UserDeactivatedBanError,
                            )
                            rec_low = str(rec_err).lower()
                            if isinstance(
                                rec_err,
                                (
                                    AuthKeyUnregisteredError,
                                    AuthKeyDuplicatedError,
                                    SessionRevokedError,
                                    UserDeactivatedError,
                                    UserDeactivatedBanError,
                                ),
                            ) or "two different ip" in rec_low:
                                logger.error(f"Watchdog: Userbot {self.session_id} session permanently revoked: {rec_err}")
                                await self._mark_unauthorized_and_cleanup(reason=str(rec_err), status="dead")
                                break
                            logger.warning(f"Watchdog: Userbot {self.session_id} temporary reconnect error: {rec_err}. Will retry in 10s...")
                            await asyncio.sleep(10.0)
                            continue
                    else:
                        # Send keep-alive ping & mark Telegram account ONLINE (UpdateStatusRequest(offline=False))
                        try:
                            from telethon.tl.functions.account import UpdateStatusRequest
                            await asyncio.wait_for(self.client(UpdateStatusRequest(offline=False)), timeout=10.0)
                            if not getattr(self, "me_id", None):
                                me = await asyncio.wait_for(self.client.get_me(), timeout=10.0)
                                if me:
                                    self.me_id = me.id
                                    if me.username:
                                        self.username = me.username
                        except Exception as ping_err:
                            from telethon.errors import (
                                AuthKeyUnregisteredError,
                                AuthKeyDuplicatedError,
                                SessionRevokedError,
                                UserDeactivatedError,
                                UserDeactivatedBanError,
                            )
                            ping_low = str(ping_err).lower()
                            if isinstance(
                                ping_err,
                                (
                                    AuthKeyUnregisteredError,
                                    AuthKeyDuplicatedError,
                                    SessionRevokedError,
                                    UserDeactivatedError,
                                    UserDeactivatedBanError,
                                ),
                            ) or "two different ip" in ping_low:
                                logger.error(f"Watchdog: Userbot {self.session_id} session permanently revoked during ping: {ping_err}")
                                await self._mark_unauthorized_and_cleanup(reason=str(ping_err), status="dead")
                                break
                            logger.debug(f"Watchdog: Keepalive ping failed for {self.session_id}: {ping_err}")

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in watchdog loop for {self.session_id}: {e}")
                await asyncio.sleep(5.0)

    async def join_voice_chat(self, link_or_id: Union[str, int], pre_resolved_entity=None) -> tuple:
        """
        Attempts to join the active voice call of a group/channel.
        Supports group link (public or private invite), username, or direct Chat ID.
        Uses PyTgCalls if available, with resilient fallback to native MTProto JoinGroupCallRequest.
        """
        if not self.is_running or not self.client:
            return False, "Userbot is not running. Please start it first."
            
        try:
            import telethon.utils as tu
            from telethon.tl.functions.channels import GetFullChannelRequest
            from telethon.tl.functions.messages import GetFullChatRequest
            from telethon.tl.functions.phone import JoinGroupCallRequest
            from telethon.tl.types import InputGroupCall, DataJSON, Channel, GroupCallDiscarded
            import random

            link_str = str(link_or_id).strip()
            entity = pre_resolved_entity
            
            # 1. Direct integer chat ID resolution (fast cache lookup)
            if not entity and link_str.lstrip("-").isdigit():
                try:
                    entity = await self.client.get_entity(int(link_str))
                except Exception:
                    pass
                    
            # 2. Fast resolve via get_peer_from_link FIRST (if already joined, avoids slow JoinChannelRequest!)
            if not entity:
                try:
                    entity = await get_peer_from_link(self.client, link_str)
                except Exception:
                    entity = None

            # 3. Only if not joined/resolved yet -> join the group first, then resolve
            if not entity:
                try:
                    await join_channel_single(self.client, link_str)
                except Exception as join_ch_err:
                    logger.debug(f"Pre-join in join_voice_chat: {join_ch_err}")
                entity = await get_peer_from_link(self.client, link_str)
                
            # 4. Direct dialog search fallback
            if not entity:
                async for dialog in self.client.iter_dialogs(limit=150):
                    if str(dialog.id) == link_str or (dialog.name and dialog.name.lower() in link_str.lower()):
                        entity = dialog.entity
                        break

            if not entity:
                return False, "Could not resolve the group link, username, or Chat ID. Please ensure the invite link is valid and UserBot has joined the group."

            full_chat_id = tu.get_peer_id(entity)
            chat_title = getattr(entity, 'title', f"Chat {full_chat_id}")

            # 4. Check whether active voice call exists in group
            try:
                from telethon.tl.types import InputPeerUser, InputPeerChannel, InputChannel, User
                if isinstance(entity, User):
                    return False, "Voice Chats only exist in Groups and Channels, not private user chats."
                try:
                    target_ent = await asyncio.wait_for(self.client.get_input_entity(entity), timeout=15.0)
                except Exception:
                    try:
                        target_ent = await asyncio.wait_for(self.client.get_entity(entity), timeout=15.0)
                    except Exception:
                        target_ent = entity
                if isinstance(target_ent, InputPeerUser):
                    return False, "Voice Chats only exist in Groups and Channels, not private user chats."
                if isinstance(target_ent, (InputPeerChannel, InputChannel)) or isinstance(entity, Channel):
                    full = await asyncio.wait_for(self.client(GetFullChannelRequest(target_ent)), timeout=15.0)
                else:
                    full = await asyncio.wait_for(self.client(GetFullChatRequest(getattr(entity, "id", full_chat_id))), timeout=15.0)
                group_call = full.full_chat.call
            except Exception as e_full:
                logger.warning(f"Failed to fetch full chat info for {full_chat_id}: {e_full}")
                group_call = None

            if not group_call or isinstance(group_call, GroupCallDiscarded):
                return False, f"No active voice chat (VC) is currently running in <b>{chat_title}</b>. Please start the VC in the group first!"

            # 5. Attempt join: PyTgCalls first (if available)
            joined = False
            join_method = None
            if PYTGCALLS_AVAILABLE and PyTgCalls is not None:
                _vc_step = "pytgcalls.start"
                _vc_t0 = time.monotonic()
                try:
                    pytg = await asyncio.wait_for(self.get_pytgcalls(), timeout=20.0)
                    if group_call and not isinstance(group_call, GroupCallDiscarded):
                        try:
                            bind_client = getattr(pytg._app, '_bind_client', None)
                            if bind_client and hasattr(bind_client, '_cache'):
                                input_call = InputGroupCall(id=group_call.id, access_hash=group_call.access_hash)
                                bind_client._cache.set_cache(full_chat_id, input_call)
                                bind_client._cache.set_cache(getattr(entity, "id", full_chat_id), input_call)
                                cid_str = str(full_chat_id)
                                if cid_str.startswith("-100"):
                                    try:
                                        bind_client._cache.set_cache(int(cid_str[4:]), input_call)
                                    except Exception:
                                        pass
                        except Exception as c_err:
                            logger.debug(f"Pre-caching call in join_voice_chat: {c_err}")
                    _vc_step = "generate_silence"
                    silence_file = await generate_silence()
                    if silence_file and os.path.exists(silence_file):
                        try:
                            _vc_step = "pytgcalls.play(silence)"
                            _vc_t0 = time.monotonic()
                            stream = MediaStream(silence_file, ffmpeg_parameters="-stream_loop -1")
                            await asyncio.wait_for(self._safe_play(pytg, full_chat_id, stream), timeout=15.0)
                            joined = True
                            join_method = "PyTgCalls"
                        except Exception as join_err:
                            _vc_dt = time.monotonic() - _vc_t0
                            err_detail = str(join_err) or repr(join_err)
                            logger.warning(
                                f"[VC-JOIN] {self.session_id}: {_vc_step} failed after {_vc_dt:.1f}s for "
                                f"{full_chat_id} ({type(join_err).__name__}: {err_detail}); "
                                f"trying native MTProto fallback."
                            )
                            # Free PyTgCalls/NTgCalls RAM if this bot is not in any other active VC
                            if not getattr(self, "joined_vcs", None):
                                try:
                                    await self._destroy_pytgcalls()
                                except Exception:
                                    pass
                        if joined:
                            # Mute in background so join_voice_chat returns in <1s
                            self.is_muted = True
                            try:
                                asyncio.create_task(utils.pytg_mute(pytg, full_chat_id))
                            except Exception:
                                pass
                except Exception as pytg_err:
                    _vc_dt = time.monotonic() - _vc_t0
                    logger.warning(
                        f"[VC-JOIN] {self.session_id}: {_vc_step} failed after {_vc_dt:.1f}s "
                        f"({type(pytg_err).__name__}: {str(pytg_err) or repr(pytg_err)}). Falling back to native MTProto..."
                    )

            # 6. Fallback to native MTProto JoinGroupCallRequest
            if not joined:
                last_err = None
                # Resolve the "me" input peer once and reuse it across attempts.
                my_input_peer = None
                try:
                    me = await self.client.get_me()
                    my_input_peer = await self.client.get_input_entity(me)
                except Exception:
                    try:
                        my_input_peer = await self.client.get_input_entity('me')
                    except Exception:
                        my_input_peer = None

                for attempt in range(3):
                    random_ssrc = random.randint(100000, 999999999)
                    try:
                        # Canonical "lurker" join payload understood by Telegram's
                        # SFU (same shape pytgcalls / tgvc-userbot send). It joins
                        # the call without a real WebRTC handshake so the bot stays
                        # as a silent participant.
                        params_json = '{"transport":{"webrtc":true},"ssrc":%d}' % random_ssrc
                        await self.client(JoinGroupCallRequest(
                            call=InputGroupCall(
                                id=group_call.id,
                                access_hash=group_call.access_hash
                            ),
                            join_as=my_input_peer or await self.client.get_input_entity('me'),
                            params=DataJSON(data=params_json),
                            muted=True,
                            video_stopped=True,
                        ))
                        joined = True
                        join_method = "native MTProto"
                        logger.info(f"Successfully joined VC for {chat_title} using native MTProto with SSRC {random_ssrc}")
                        break
                    except Exception as nat_err:
                        last_err = nat_err
                        err_str = str(nat_err).lower()
                        if "ssrc" in err_str or "duplicate" in err_str:
                            await asyncio.sleep(0.5)
                            continue
                        elif "already" in err_str or "participant" in err_str:
                            joined = True
                            join_method = "native MTProto"
                            break
                        else:
                            break

                if not joined:
                    detail = str(last_err) if last_err else "Unknown error"
                    utils.report_error(f"join_voice_chat:{self.session_id}", RuntimeError(detail))
                    return False, f"Failed to join VC in <b>{chat_title}</b>: <code>{detail[:120]}</code>"

            self.current_vc_chat_id = full_chat_id
            self.current_vc_link = link_str
            self.joined_vcs.add(full_chat_id)
            if not hasattr(self, "joined_vc_titles") or self.joined_vc_titles is None:
                self.joined_vc_titles = {}
            self.joined_vc_titles[full_chat_id] = chat_title
            logger.info(
                f"[VC-JOIN] {self.session_id}: joined '{chat_title}' ({full_chat_id}) "
                f"via {join_method or 'unknown'}"
            )

            # Offload DB persistence and participant state sync so join returns immediately (<1s)
            def _save_vc_db():
                try:
                    sess_data = database.get_session(self.session_id)
                    if sess_data:
                        sess_data["vc_chat_id"] = full_chat_id
                        sess_data["vc_link"] = link_str
                        database.save_session(sess_data)
                except Exception:
                    pass
            try:
                asyncio.get_running_loop().run_in_executor(None, _save_vc_db)
                asyncio.create_task(self.sync_call_participant_state(full_chat_id, muted=True, video_stopped=True))
            except Exception:
                pass

            return True, f"Successfully joined Voice Chat of <b>{chat_title}</b>!"
        except Exception as e:
            logger.exception("Error in join_voice_chat")
            utils.report_error(f"join_voice_chat:{self.session_id}", e)
            return False, "Failed to join the voice chat. The error was reported to the admin team."

    async def find_active_group_vcs(self) -> list:
        """
        Scans ALL group dialogs of this userbot and returns a list of (chat_id, chat_title, entity)
        for every group that currently has an active Voice Chat.

        Detection strategy (fast + reliable):
          1. Zero-cost fast path: use the ``call_active`` / ``call_not_empty`` flags that
             Telegram already sends inside the dialog list (no extra API calls).
          2. Safety net: probe the most recent groups whose flag may be stale, bounded by a
             hard time budget so the whole scan still finishes in ~1-2 seconds.
        """
        if not self.is_running or not self.client or not self.client.is_connected():
            return []

        active_vcs = []
        started = time.monotonic()
        try:
            # Full dialog list. Telethon keeps the entity cache warm, so repeat calls
            # are cheap. Fall back to a single bounded page when the server is slow.
            async with _dialog_fetch_semaphore:
                dialogs = await asyncio.wait_for(self.client.get_dialogs(limit=50), timeout=8.0)

            group_dialogs = [
                d for d in dialogs
                if d.is_group and not getattr(d.entity, "broadcast", False)
            ]
            for d in dialogs:
                try:
                    d.message = None
                except Exception:
                    pass
            del dialogs

            pending = []
            # 1. Fast path: flags Telegram already sent us (covers the vast majority of VCs).
            for d in group_dialogs:
                ent = d.entity
                if getattr(ent, "call_active", False) or getattr(ent, "call_not_empty", False):
                    active_vcs.append((d.id, d.title or f"Chat {d.id}", ent))
                else:
                    pending.append(d)

            # 2. Safety net for stale flags (e.g. a VC that just started). Probe the most
            #    recent candidates concurrently, capped by a strict wall-clock budget so
            #    the scan never becomes slow no matter how many groups the account has.
            candidates = pending[:40]
            if candidates:
                from telethon.tl.functions.channels import GetFullChannelRequest
                from telethon.tl.functions.messages import GetFullChatRequest
                from telethon.tl.types import Channel, GroupCallDiscarded

                probe_budget = 1.0 if active_vcs else 2.0
                probe_sem = asyncio.Semaphore(20)

                async def _probe(d):
                    async with probe_sem:
                        try:
                            ent = d.entity
                            target_ent = await self.client.get_input_entity(ent)
                            if isinstance(ent, Channel) or hasattr(ent, "access_hash"):
                                full = await self.client(GetFullChannelRequest(target_ent))
                            else:
                                full = await self.client(GetFullChatRequest(getattr(ent, "id", d.id)))
                            g_call = full.full_chat.call
                            if g_call and not isinstance(g_call, GroupCallDiscarded):
                                return (d.id, d.title or f"Chat {d.id}", ent)
                        except Exception:
                            return None
                        return None

                probe_tasks = [asyncio.create_task(_probe(d)) for d in candidates]
                done, still_pending = await asyncio.wait(probe_tasks, timeout=probe_budget)
                for t in done:
                    try:
                        r = t.result()
                    except Exception:
                        r = None
                    if r and isinstance(r, tuple):
                        active_vcs.append(r)
                for t in still_pending:
                    t.cancel()

        except Exception as e:
            logger.warning(f"Error in find_active_group_vcs for {self.session_id}: {e}")

        elapsed = time.monotonic() - started
        if active_vcs:
            names = ", ".join(t for _, t, _ in active_vcs[:10])
            logger.info(
                f"[VC-SCAN] {self.session_id}: found {len(active_vcs)} active VC(s) "
                f"in {elapsed:.2f}s -> {names}"
            )
        else:
            logger.info(f"[VC-SCAN] {self.session_id}: no active VC found in {elapsed:.2f}s")

        return active_vcs

    async def join_all_active_group_vcs(self) -> tuple:
        """
        Scans all groups of this userbot, finds groups with active voice chats, and joins them CONCURRENTLY.
        Returns (joined_count: int, total_active_vcs: int)
        """
        if not self.is_running or not self.client:
            return 0, 0

        active_vcs = await self.find_active_group_vcs()
        if not active_vcs:
            return 0, 0

        total_found = len(active_vcs)
        joined_set = getattr(self, "joined_vcs", set())
        logger.info(
            f"[VC-JOIN] {self.session_id}: {total_found} active VC(s) detected, "
            f"joining all concurrently..."
        )

        async def _join_one(chat_id, title, entity):
            if chat_id in joined_set:
                # Verify we are STILL connected to this call before skipping it.
                # A stale entry (e.g. Telegram dropped us, or the call was
                # re-created) must not silently block a real re-join, otherwise
                # auto-join reports success while the bot is not actually in VC.
                still_connected = None
                try:
                    pytg = self.pytgcalls_client
                    if pytg is not None and hasattr(pytg, "_binding"):
                        active_calls = await pytg._binding.calls()
                        still_connected = chat_id in active_calls
                except Exception as verify_err:
                    logger.debug(f"[VC-JOIN] {self.session_id}: could not verify VC membership for {chat_id}: {verify_err}")

                if still_connected is not False:
                    if not hasattr(self, "joined_vc_titles") or self.joined_vc_titles is None:
                        self.joined_vc_titles = {}
                    self.joined_vc_titles.setdefault(chat_id, title)
                    logger.info(f"[VC-JOIN] {self.session_id}: already in VC {title} ({chat_id})")
                    return True
                # Stale entry -> drop it and fall through to a fresh join.
                logger.warning(f"[VC-JOIN] {self.session_id}: stale VC entry for {title} ({chat_id}); re-joining.")
                self.joined_vcs.discard(chat_id)
            try:
                success, msg = await self.join_voice_chat(str(chat_id), pre_resolved_entity=entity)
                if success:
                    logger.info(f"[VC-JOIN] {self.session_id}: joined VC {title} ({chat_id})")
                else:
                    logger.warning(f"[VC-JOIN] {self.session_id}: FAILED VC {title} ({chat_id}): {msg}")
                return bool(success)
            except Exception as e:
                logger.warning(f"[VC-JOIN] {self.session_id}: error joining VC {title} ({chat_id}): {e}")
                return False

        res_list = await asyncio.gather(*[_join_one(cid, t, ent) for cid, t, ent in active_vcs], return_exceptions=True)
        joined_count = sum(1 for r in res_list if r is True)
        logger.info(f"[VC-JOIN] {self.session_id}: joined {joined_count}/{total_found} active VC(s)")
        return joined_count, total_found

    async def leave_voice_chat(self, chat_id: Optional[int] = None) -> tuple:
        """
        Leaves any active group call/VC the userbot is in.
        """
        if not self.is_running or not self.client:
            return False, "Userbot is not running."
            
        target_chat = chat_id or self.current_vc_chat_id
        try:
            if self.pytgcalls_client and target_chat:
                try:
                    await self._safe_leave(self.pytgcalls_client, target_chat)
                except Exception as e:
                    logger.warning(f"Error leaving via pytgcalls: {e}")
                try:
                    self.joined_vcs.discard(target_chat)
                    if hasattr(self, "joined_vc_titles") and self.joined_vc_titles:
                        self.joined_vc_titles.pop(target_chat, None)
                except Exception:
                    pass
                    
            if target_chat == self.current_vc_chat_id:
                self.current_vc_chat_id = None
                self.current_vc_link = None
            if not getattr(self, "joined_vcs", None) and not self.current_vc_chat_id:
                await self._destroy_pytgcalls()
            
            # Clear VC status in MongoDB
            sess_data = database.get_session(self.session_id)
            if sess_data:
                sess_data["vc_chat_id"] = None
                sess_data["vc_link"] = None
                sess_data["current_song"] = None
                database.save_session(sess_data)
                
            return True, "Successfully left voice chat."
        except Exception as e:
            logger.warning(f"Error leaving VC for userbot {self.session_id}: {e}")
            return False, f"Error leaving VC: {e}"

    async def leave_all_voice_chats(self) -> tuple:
        """
        Leaves all active voice chats / group calls that this userbot has joined.
        Returns (left_count: int, message: str)
        """
        if not self.is_running or not self.client:
            return 0, "Userbot is not running."

        left_count = 0
        chats_to_leave = set(getattr(self, "joined_vcs", set()))
        if self.current_vc_chat_id:
            chats_to_leave.add(self.current_vc_chat_id)

        # Also check MongoDB for any saved vc_chat_id
        sess_data = database.get_session(self.session_id)
        if sess_data and sess_data.get("vc_chat_id"):
            chats_to_leave.add(sess_data["vc_chat_id"])

        for cid in list(chats_to_leave):
            try:
                if self.pytgcalls_client:
                    await self._safe_leave(self.pytgcalls_client, cid)
                left_count += 1
            except Exception as e:
                logger.warning(f"Error leaving group call {cid} for userbot {self.session_id}: {e}")
            finally:
                if hasattr(self, "joined_vcs"):
                    self.joined_vcs.discard(cid)
                if hasattr(self, "joined_vc_titles") and self.joined_vc_titles:
                    self.joined_vc_titles.pop(cid, None)

        self.current_vc_chat_id = None
        self.current_vc_link = None
        if hasattr(self, "joined_vc_titles") and self.joined_vc_titles:
            self.joined_vc_titles.clear()
        # Free PyTgCalls/NTgCalls engine when no VCs remain active
        await self._destroy_pytgcalls()

        if sess_data:
            sess_data["vc_chat_id"] = None
            sess_data["vc_link"] = None
            sess_data["current_song"] = None
            database.save_session(sess_data)

        msg = f"Successfully left {max(left_count, 1)} voice chat(s)." if left_count > 0 else "Left all voice chats."
        return max(left_count, 1 if chats_to_leave else 0), msg

    async def leave_all_groups(self, max_concurrent: int = 2) -> tuple:
        """
        Leaves every group / supergroup this userbot is currently a member of.
        Broadcast channels are never touched.

        Returns (left_count: int, failed_count: int, total_groups: int).
        """
        if not self.is_running or not self.client:
            return 0, 0, 0

        try:
            async with _dialog_fetch_semaphore:
                dialogs = await asyncio.wait_for(
                    self.client.get_dialogs(limit=200), timeout=15.0
                )
        except Exception as e:
            logger.error(f"leave_all_groups: could not fetch dialogs for {self.session_id}: {e}")
            return 0, 0, 0

        groups = []
        for d in dialogs:
            if d.is_group and not getattr(d.entity, "broadcast", False):
                groups.append(d.entity)
            try:
                d.message = None
            except Exception:
                pass
        del dialogs
        total = len(groups)
        if total == 0:
            return 0, 0, 0

        from telethon.tl.functions.channels import LeaveChannelRequest
        from telethon.tl.functions.messages import DeleteChatUserRequest
        from telethon.tl.types import Channel, Chat

        sem = asyncio.Semaphore(max(1, int(max_concurrent)))
        counter_lock = asyncio.Lock()
        left_count = 0
        failed_count = 0

        # Resolve "me" once with strict timeout.
        try:
            me_input = await asyncio.wait_for(self.client.get_input_entity("me"), timeout=10.0)
        except Exception:
            me_input = None

        async def _do_leave(entity) -> bool:
            if isinstance(entity, Channel):
                await asyncio.wait_for(self.client(LeaveChannelRequest(entity)), timeout=15.0)
                return True
            if isinstance(entity, Chat):
                me = me_input or await asyncio.wait_for(self.client.get_input_entity("me"), timeout=10.0)
                await asyncio.wait_for(self.client(DeleteChatUserRequest(chat_id=entity.id, user_id=me)), timeout=15.0)
                return True
            # Exotic fallback (e.g. ChatForbidden / unknown group peer)
            try:
                await asyncio.wait_for(self.client.delete_dialog(entity), timeout=15.0)
                return True
            except Exception:
                me = me_input or await asyncio.wait_for(self.client.get_input_entity("me"), timeout=10.0)
                await asyncio.wait_for(
                    self.client(DeleteChatUserRequest(chat_id=getattr(entity, "id"), user_id=me)),
                    timeout=15.0,
                )
                return True

        async def _leave_one(entity):
            nonlocal left_count, failed_count
            title = getattr(entity, "title", None) or getattr(d, "name", None) or f"Chat {d.id}"
            async with sem:
                for attempt in range(3):
                    try:
                        await _do_leave(entity)
                        async with counter_lock:
                            left_count += 1
                        logger.info(f"Userbot {self.session_id} left group {title} ({d.id})")
                        return
                    except Exception as e:
                        err_text = str(e).lower()
                        # If we already left / entity is gone, treat it as success.
                        if any(k in err_text for k in (
                            "not a participant", "user not participant",
                            "chat not found", "channel invalid", "not found",
                            "peer_id_invalid",
                        )):
                            async with counter_lock:
                                left_count += 1
                            return
                        wait = _flood_wait_seconds(e)
                        if wait and attempt < 2:
                            wait = min(wait, 120)
                            logger.warning(
                                f"Flood wait {wait}s while leaving {title} on {self.session_id}; retrying."
                            )
                            await asyncio.sleep(wait)
                            continue
                        logger.warning(f"Could not leave group {title} ({d.id}) on {self.session_id}: {e}")
                        async with counter_lock:
                            failed_count += 1
                        return

        await asyncio.gather(*[_leave_one(d) for d in groups], return_exceptions=True)

        # Invalidate caches so the next broadcast/status reflects the change immediately.
        try:
            self.groups_cache = None
            self.groups_cache_time = 0.0
        except Exception:
            pass

        try:
            sess_data = database.get_session(self.session_id)
            if sess_data:
                stats = sess_data.setdefault("stats", {})
                stats["group_count"] = max(0, int(stats.get("group_count", 0)) - left_count)
                database.save_session(sess_data)
        except Exception:
            pass

        logger.info(
            f"Userbot {self.session_id}: leave_all_groups finished - "
            f"left={left_count}, failed={failed_count}, total={total}"
        )
        return left_count, failed_count, total

    async def _destroy_pytgcalls(self):
        """Stops and releases the PyTgCalls/NTgCalls engine to free RAM when idle or failed."""
        pytg = self.pytgcalls_client
        self.pytgcalls_client = None
        if pytg:
            try:
                await asyncio.wait_for(pytg.stop(), timeout=5.0)
            except Exception:
                pass

    async def get_pytgcalls(self):
        if not PYTGCALLS_AVAILABLE or PyTgCalls is None:
            raise RuntimeError("PyTgCalls is not available or supported in this environment.")
        if self.pytgcalls_client:
            return self.pytgcalls_client
        # Serialize initialization so two concurrent callers never build two clients.
        async with self._pytgcalls_lock:
            if not self.pytgcalls_client:
                self.pytgcalls_client = PyTgCalls(self.client)
                
                if hasattr(self.pytgcalls_client, "on_update"):
                    try:
                        from pytgcalls.types import StreamEnded
                        @self.pytgcalls_client.on_update()
                        async def handle_stream_update(client, update):
                            if isinstance(update, StreamEnded):
                                try:
                                    raw_chat_id = getattr(update, "chat_id", None)
                                    if raw_chat_id:
                                        from villain_ads_bot.handlers.player import _chat_queues, _active_chat_players
                                        cid_candidates = [raw_chat_id]
                                        try:
                                            cid_candidates.append(int(raw_chat_id))
                                        except Exception:
                                            pass
                                        try:
                                            cid_candidates.append(str(raw_chat_id))
                                        except Exception:
                                            pass

                                        active = None
                                        for cid in cid_candidates:
                                            if cid in _active_chat_players:
                                                active = _active_chat_players[cid]
                                                break

                                        # 1. Companion userbot check: Companion bots must NEVER stop playback or delete chat card
                                        active_bot = active.get("bot") if isinstance(active, dict) else None
                                        if active_bot and active_bot != self:
                                            logger.info(f"StreamEnded on companion userbot {self.session_id}: idling in VC {raw_chat_id}")
                                            await self.idle_in_vc(raw_chat_id, force=True)
                                            return

                                        # 2. Debounce check: Ignore premature StreamEnded caused by stream switch from idle/silence
                                        song_started = getattr(self, "_song_started_at", 0.0)
                                        song_dur = getattr(self, "_song_duration", 0.0) or 30.0
                                        elapsed = time.time() - song_started
                                        if (elapsed < 12.0) and (song_dur > 15.0):
                                            logger.warning(
                                                f"Ignoring premature StreamEnded on chat {raw_chat_id} on {self.session_id} "
                                                f"(elapsed {elapsed:.1f}s < 12s, duration {song_dur}s)"
                                            )
                                            return

                                        has_active_song = bool(active or getattr(self, "current_song", None))

                                        queue = []
                                        for cid in cid_candidates:
                                            if cid in _chat_queues and _chat_queues[cid]:
                                                queue = _chat_queues[cid]
                                                break

                                        if has_active_song:
                                            self.current_song = None
                                            if queue:
                                                from villain_ads_bot.handlers.player import play_next_in_queue
                                                await play_next_in_queue(raw_chat_id)
                                            else:
                                                for cid in cid_candidates:
                                                    _active_chat_players.pop(cid, None)
                                                if active:
                                                    from villain_ads_bot.handlers.player import _delete_card_by_session
                                                    await _delete_card_by_session(active, raw_chat_id)
                                                await self.stop_song(raw_chat_id, leave_vc=False)
                                        else:
                                            # Silence/idle stream finished. Userbot is idling in VC.
                                            # DO NOT leave voice chat! Keep userbot in VC with idle stream.
                                            logger.info(f"StreamEnded for idle VC {raw_chat_id} on userbot {self.session_id}: keeping connected.")
                                            await self.idle_in_vc(raw_chat_id, force=True)
                                except Exception as e:
                                    logger.error(f"Error in handle_stream_update: {e}")
                    except Exception as reg_err:
                        logger.warning(f"Could not register StreamEnded update listener: {reg_err}")
                elif hasattr(self.pytgcalls_client, "on_stream_end"):
                    try:
                        @self.pytgcalls_client.on_stream_end()
                        async def on_stream_end(client, update):
                            try:
                                raw_chat_id = getattr(update, "chat_id", None)
                                if raw_chat_id:
                                    from villain_ads_bot.handlers.player import _chat_queues, _active_chat_players
                                    cid_candidates = [raw_chat_id]
                                    try:
                                        cid_candidates.append(int(raw_chat_id))
                                    except Exception:
                                        pass
                                    try:
                                        cid_candidates.append(str(raw_chat_id))
                                    except Exception:
                                        pass

                                    active = None
                                    for cid in cid_candidates:
                                        if cid in _active_chat_players:
                                            active = _active_chat_players[cid]
                                            break

                                    # 1. Companion userbot check
                                    active_bot = active.get("bot") if isinstance(active, dict) else None
                                    if active_bot and active_bot != self:
                                        logger.info(f"on_stream_end on companion userbot {self.session_id}: idling in VC {raw_chat_id}")
                                        await self.idle_in_vc(raw_chat_id, force=True)
                                        return

                                    # 2. Debounce check
                                    song_started = getattr(self, "_song_started_at", 0.0)
                                    song_dur = getattr(self, "_song_duration", 0.0) or 30.0
                                    elapsed = time.time() - song_started
                                    if (elapsed < 12.0) and (song_dur > 15.0):
                                        logger.warning(
                                            f"Ignoring premature on_stream_end on chat {raw_chat_id} on {self.session_id} "
                                            f"(elapsed {elapsed:.1f}s < 12s, duration {song_dur}s)"
                                        )
                                        return

                                    has_active_song = bool(active or getattr(self, "current_song", None))

                                    queue = []
                                    for cid in cid_candidates:
                                        if cid in _chat_queues and _chat_queues[cid]:
                                            queue = _chat_queues[cid]
                                            break

                                    if has_active_song:
                                        self.current_song = None
                                        if queue:
                                            from villain_ads_bot.handlers.player import play_next_in_queue
                                            await play_next_in_queue(raw_chat_id)
                                        else:
                                            for cid in cid_candidates:
                                                _active_chat_players.pop(cid, None)
                                            if active:
                                                from villain_ads_bot.handlers.player import _delete_card_by_session
                                                await _delete_card_by_session(active, raw_chat_id)
                                            await self.stop_song(raw_chat_id, leave_vc=False)
                                    else:
                                        logger.info(f"on_stream_end for idle VC {raw_chat_id} on userbot {self.session_id}: keeping connected.")
                                        await self.idle_in_vc(raw_chat_id, force=True)
                            except Exception as e:
                                logger.error(f"Error in on_stream_end: {e}")
                    except Exception as reg_err:
                        logger.warning(f"Could not register on_stream_end listener: {reg_err}")

                try:
                    await self.pytgcalls_client.start()
                except BaseException:
                    # PyTgCalls flips its internal "running" flag at the very
                    # start of start(), so a client that raises (or, more
                    # commonly, is cancelled by a short join timeout) can NEVER
                    # be started again. Keeping it around poisoned every later
                    # VC join in this process. Drop it so the next call builds
                    # a fresh, working client instead.
                    logger.warning(
                        f"PyTgCalls initialization failed for {self.session_id}; "
                        f"discarding the half-initialised client so the next VC join retries."
                    )
                    self.pytgcalls_client = None
                    raise
        return self.pytgcalls_client

    async def _prepopulate_pytgcalls_cache(self, pytg, chat_id):
        """Ensures PyTgCalls internal cache has the active InputGroupCall for chat_id, eliminating NoActiveGroupCall."""
        if not self.client or not pytg:
            return
        try:
            from telethon.tl.functions.channels import GetFullChannelRequest
            from telethon.tl.functions.messages import GetFullChatRequest
            from telethon.tl.types import Channel, InputGroupCall, GroupCallDiscarded
            import telethon.utils as tu

            target_entity = None
            try:
                target_entity = await self.client.get_entity(chat_id)
            except Exception:
                pass

            if not target_entity:
                return

            if isinstance(target_entity, Channel):
                full = await self.client(GetFullChannelRequest(target_entity))
            else:
                full = await self.client(GetFullChatRequest(target_entity.id))

            group_call = getattr(full.full_chat, 'call', None)
            if group_call and not isinstance(group_call, GroupCallDiscarded):
                input_call = InputGroupCall(id=group_call.id, access_hash=group_call.access_hash)
                numeric_chat_id = tu.get_peer_id(target_entity)
                
                bind_client = getattr(pytg._app, '_bind_client', None)
                if bind_client and hasattr(bind_client, '_cache'):
                    bind_client._cache.set_cache(numeric_chat_id, input_call)
                    if isinstance(chat_id, int) and chat_id != numeric_chat_id:
                        bind_client._cache.set_cache(chat_id, input_call)
                    cid_str = str(numeric_chat_id)
                    if cid_str.startswith("-100"):
                        try:
                            bind_client._cache.set_cache(int(cid_str[4:]), input_call)
                        except Exception:
                            pass
                    logger.info(f"PyTgCalls cache pre-populated for chat {numeric_chat_id} (Call ID: {group_call.id})")
        except Exception as e:
            logger.debug(f"Could not pre-populate PyTgCalls cache for {chat_id}: {e}")

    async def _safe_play(self, pytg, chat_id, stream_obj):
        """Unified media player for pytgcalls 1.x and 2.x with automatic cache pre-population."""
        await self._prepopulate_pytgcalls_cache(pytg, chat_id)
        if hasattr(pytg, "play"):
            return await pytg.play(chat_id, stream_obj)
        elif hasattr(pytg, "join_group_call"):
            try:
                return await pytg.join_group_call(chat_id, stream_obj)
            except Exception:
                if hasattr(pytg, "change_stream"):
                    return await pytg.change_stream(chat_id, stream_obj)
                raise
        elif hasattr(pytg, "change_stream"):
            return await pytg.change_stream(chat_id, stream_obj)

    async def _safe_leave(self, pytg, chat_id):
        """Unified call leaver for pytgcalls 1.x and 2.x."""
        if hasattr(pytg, "leave_call"):
            return await pytg.leave_call(chat_id)
        elif hasattr(pytg, "leave_group_call"):
            return await pytg.leave_group_call(chat_id)

    async def sync_call_participant_state(
        self,
        chat_id: Union[int, str],
        muted: Optional[bool] = None,
        video_stopped: Optional[bool] = None
    ) -> bool:
        """
        Directly notifies Telegram MTProto server of participant's muted and video_stopped state.
        This is REQUIRED so Telegram UI immediately shows the video stream tile and unmuted mic.
        """
        if not self.is_running or not self.client:
            return False
        try:
            from telethon.tl.functions.phone import EditGroupCallParticipantRequest
            from telethon.tl.functions.channels import GetFullChannelRequest
            from telethon.tl.functions.messages import GetFullChatRequest
            from telethon.tl.types import InputGroupCall, Channel, InputPeerSelf
            import telethon.utils as tu

            target_ent = None
            try:
                target_ent = await self.client.get_entity(chat_id)
            except Exception:
                pass
            if not target_ent:
                return False

            if isinstance(target_ent, Channel) or hasattr(target_ent, "access_hash"):
                full = await self.client(GetFullChannelRequest(target_ent))
            else:
                full = await self.client(GetFullChatRequest(getattr(target_ent, "id", chat_id)))

            group_call = getattr(full.full_chat, "call", None)
            if not group_call or not hasattr(group_call, "id") or not hasattr(group_call, "access_hash"):
                return False

            req_kwargs = {
                "call": InputGroupCall(id=group_call.id, access_hash=group_call.access_hash),
                "participant": InputPeerSelf(),
                "video_paused": False,
                "presentation_paused": False
            }
            if muted is not None:
                req_kwargs["muted"] = muted
            if video_stopped is not None:
                req_kwargs["video_stopped"] = video_stopped

            await self.client(EditGroupCallParticipantRequest(**req_kwargs))
            logger.info(f"Userbot {self.session_id} synced participant state to Telegram: muted={muted}, video_stopped={video_stopped}")
            return True
        except Exception as e:
            logger.debug(f"sync_call_participant_state note for {chat_id}: {e}")
            return False

    async def mute_mic(self, chat_id: Optional[int] = None) -> tuple:
        target_chat = chat_id or self.current_vc_chat_id
        if not self.is_running or not target_chat:
            return False, "Bot is not in any VC."
        try:
            pytg = await self.get_pytgcalls()
            await utils.pytg_mute(pytg, target_chat)
            self.is_muted = True
            await self.sync_call_participant_state(target_chat, muted=True)
            return True, "Mic turned OFF (Muted)."
        except Exception as e:
            err_msg = str(e)
            if "not in a call" in err_msg.lower() or "notincall" in type(e).__name__.lower():
                logger.debug(f"Userbot {self.session_id} not in a call during mute: {e}")
                self.joined_vcs.discard(target_chat)
                if self.current_vc_chat_id == target_chat:
                    self.current_vc_chat_id = None
                return False, "Bot is not in a call."
            logger.warning(f"Failed to mute: {e}")
            utils.report_error(f"userbot.mute_mic:{self.session_id}", e)
            return False, "Failed to mute the microphone."

    async def unmute_mic(self, chat_id: Optional[int] = None) -> tuple:
        target_chat = chat_id or self.current_vc_chat_id
        if not self.is_running or not target_chat:
            return False, "Bot is not in any VC."
        try:
            pytg = await self.get_pytgcalls()
            await utils.pytg_unmute(pytg, target_chat)
            self.is_muted = False
            await self.sync_call_participant_state(target_chat, muted=False)
            return True, "Mic turned ON (Unmuted)."
        except Exception as e:
            err_msg = str(e)
            if "not in a call" in err_msg.lower() or "notincall" in type(e).__name__.lower():
                logger.debug(f"Userbot {self.session_id} not in a call during unmute: {e}")
                self.joined_vcs.discard(target_chat)
                if self.current_vc_chat_id == target_chat:
                    self.current_vc_chat_id = None
                return False, "Bot is not in a call."
            logger.warning(f"Failed to unmute: {e}")
            utils.report_error(f"userbot.unmute_mic:{self.session_id}", e)
            return False, "Failed to unmute the microphone."

    async def idle_in_vc(self, chat_id: Optional[int] = None, force: bool = False) -> bool:
        """
        Keeps the userbot connected in the voice chat using an infinite silent audio stream.
        Debounced to prevent leave/rejoin flickering if StreamEnded fires repeatedly.
        Set ``force=True`` when a stream genuinely ended and silence MUST be re-armed.
        """
        target_chat = chat_id or self.current_vc_chat_id
        if not target_chat:
            return False
        if not hasattr(self, "_idle_last_ts") or self._idle_last_ts is None:
            self._idle_last_ts = {}
        now_ts = time.time()
        # A forced re-arm still gets a tiny guard so a burst of StreamEnded
        # events cannot spin in a tight loop, but it should not be swallowed
        # by the normal 15-second debounce (which caused bots to drop out of VC
        # when a short track ended right after a previous idle cycle).
        debounce_window = 2.0 if force else 15.0
        if now_ts - self._idle_last_ts.get(target_chat, 0.0) < debounce_window:
            return True
        self._idle_last_ts[target_chat] = now_ts
        try:
            silence_file = await generate_silence()
            if not silence_file or not os.path.exists(silence_file):
                return False
            pytg = await self.get_pytgcalls()
            stream = MediaStream(silence_file, ffmpeg_parameters="-stream_loop -1")
            await self._safe_play(pytg, target_chat, stream)
            try:
                await utils.pytg_mute(pytg, target_chat)
            except Exception:
                pass
            self.is_muted = True
            self.joined_vcs.add(target_chat)
            self.current_vc_chat_id = target_chat
            await self.sync_call_participant_state(target_chat, muted=True, video_stopped=True)
            logger.info(f"Userbot {self.session_id} successfully idling in VC {target_chat}")
            return True
        except Exception as e:
            logger.debug(f"idle_in_vc note for {target_chat}: {e}")
            return False

    async def stop_song(self, chat_id: Optional[int] = None, leave_vc: bool = False) -> tuple:
        target_chat = chat_id or self.current_vc_chat_id
        if not target_chat:
            return False, "Not in a Voice Chat."
        try:
            from villain_ads_bot.handlers.player import _chat_queues, _active_chat_players, _track_timer_tasks
            _chat_queues.pop(target_chat, None)
            stale = _active_chat_players.pop(target_chat, None)
            if stale:
                try:
                    from villain_ads_bot.handlers.player import _delete_card_by_session
                    await _delete_card_by_session(stale, target_chat)
                except Exception:
                    pass
            prev_timer = _track_timer_tasks.pop(target_chat, None)
            if prev_timer and not prev_timer.done() and prev_timer != asyncio.current_task():
                prev_timer.cancel()

            if not self.is_running:
                return True, "Playback stopped."

            pytg = await self.get_pytgcalls()
            if leave_vc:
                try:
                    await self._safe_leave(pytg, target_chat)
                    logger.info(f"Userbot {self.session_id} left VC {target_chat} after stop.")
                except Exception as leave_err:
                    logger.debug(f"leave call error: {leave_err}")
                self.joined_vcs.discard(target_chat)
                if target_chat == self.current_vc_chat_id:
                    self.current_vc_chat_id = None
                    self.current_vc_link = None
            else:
                await self.idle_in_vc(target_chat, force=True)

            self.is_muted = False
            self.current_song = None
            # Release the media file so it can be cleaned up on disk.
            try:
                utils.unmark_media(getattr(self, "_active_media_file", None))
            except Exception:
                pass
            self._active_media_file = None
            sess_data = database.get_session(self.session_id)
            if sess_data:
                sess_data["current_song"] = None
                if leave_vc:
                    sess_data["vc_chat_id"] = None
                database.save_session(sess_data)

            return True, "Playback stopped."
        except Exception as e:
            logger.warning(f"Error in stop_song: {e}")
            return False, f"Error: {e}"

    async def play_song(self, query: str, play_type: str = "audio", chat_id: Optional[Union[int, str]] = None, local_file: str = None, title: str = None, duration: int = 30) -> tuple:
        """
        Plays a song (audio or video) in the specified or active Voice Chat of this userbot.
        Automatically joins the Voice Chat if not already connected.
        Returns (success: bool, message: str, song_info: dict)
        """
        if not self.is_running or not self.client:
            return False, "Userbot is not running.", None
            
        target_chat_id = chat_id or self.current_vc_chat_id
        if not target_chat_id:
            return False, "No target Voice Chat specified.", None
            
        # If passed as string/int, normalize
        try:
            target_chat_id = int(str(target_chat_id).strip())
        except Exception:
            pass

        # Telegram Group/Channel Voice Chats ALWAYS have negative chat IDs (-100... or -...).
        # A positive chat ID is a 1-on-1 private user peer, where voice chats do not exist.
        if isinstance(target_chat_id, int) and target_chat_id > 0:
            if getattr(self, "current_vc_chat_id", None) and isinstance(self.current_vc_chat_id, int) and self.current_vc_chat_id < 0:
                target_chat_id = self.current_vc_chat_id
            else:
                return False, "Voice Chats only exist in Groups and Channels, not private user chats.", None

        actual_chat = target_chat_id
        file_path = None
        thumb = None
        
        if local_file:
            if not os.path.exists(local_file):
                return False, f"Local file not found: {local_file}", None
            file_path = local_file
            title = title or "Uploaded Media"
            
            # Extract accurate duration using ffprobe for local files only if not already provided
            if not duration or duration <= 0:
                try:
                    import subprocess
                    cmd = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", file_path]
                    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                    stdout, _ = await proc.communicate()
                    if proc.returncode == 0 and stdout:
                        duration = int(float(stdout.decode().strip()))
                except Exception:
                    pass
                
            duration = duration or 30
        else:
            # Download the media
            logger.info(f"Userbot {self.session_id} downloading {play_type} query: {query}")
            try:
                file_path, title, duration, thumb = await download_media(query, download_type=play_type)
            except Exception as dl_err:
                return False, f"YouTube download failed: {dl_err}", None
                
            if not file_path or not os.path.exists(file_path):
                return False, "Failed to download or parse media from YouTube. The link might be broken or region-restricted.", None
            
        import telethon.utils as tu
        if not (isinstance(actual_chat, int) and actual_chat < 0 and actual_chat in getattr(self, "joined_vcs", set())):
            try:
                entity = await asyncio.wait_for(self.client.get_entity(actual_chat), timeout=2.0)
                actual_chat = tu.get_peer_id(entity)
            except Exception as e_res:
                logger.debug(f"Entity resolution for {actual_chat} note: {e_res}")

        try:
            pytg = await self.get_pytgcalls()
            from pytgcalls.types import MediaStream, VideoQuality

            if play_type == "video":
                has_video_track = False
                try:
                    cmd = ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_type,width,height", "-of", "csv=s=x:p=0", file_path]
                    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                    stdout, stderr = await proc.communicate()
                    if proc.returncode == 0 and stdout:
                        res = stdout.decode().strip()
                        if 'video' in res or 'x' in res:
                            has_video_track = True
                            logger.info(f"Video track confirmed in {file_path}")
                except Exception as e:
                    logger.warning(f"Could not check video track: {e}")
                    has_video_track = True  # Assume true for mp4 if probe fails
                    
                if has_video_track:
                    # Pass single file_path to MediaStream without duplicating audio_path to prevent ffmpeg pipe stalls
                    stream_obj = MediaStream(
                        file_path,
                        video_parameters=VideoQuality.HD_720p,
                        video_flags=MediaStream.Flags.REQUIRED
                    )
                    logger.info(f"Streaming video (MediaStream HD_720p REQUIRED): {file_path}")
                else:
                    logger.info(f"No video track in {file_path}, falling back to audio seamlessly")
                    stream_obj = MediaStream(file_path, video_flags=MediaStream.Flags.IGNORE)
            else:
                stream_obj = MediaStream(file_path, video_flags=MediaStream.Flags.IGNORE)
                
            # Register the new file and release the previous one so the
            # registry never grows without bound (and old media can be
            # cleaned up).
            try:
                utils.unmark_media(getattr(self, "_active_media_file", None))
            except Exception:
                pass
            self._active_media_file = file_path
            utils.mark_media_active(file_path)
            try:
                await self._safe_play(pytg, actual_chat, stream_obj)
                self.joined_vcs.add(actual_chat)
                self.current_vc_chat_id = actual_chat
                self._song_started_at = time.time()
                try:
                    self._song_duration = float(duration) if duration else 0.0
                except Exception:
                    self._song_duration = 0.0
                logger.info(f"Playback succeeded for {actual_chat}")
            except Exception as play_err:
                logger.warning(f"Initial playback failed ({play_err}), attempting fallback...")
                if play_type == "video":
                    stream_obj = MediaStream(
                        file_path,
                        video_parameters=VideoQuality.SD_480p,
                        video_flags=MediaStream.Flags.REQUIRED
                    )
                else:
                    stream_obj = MediaStream(file_path, video_flags=MediaStream.Flags.IGNORE)
                try:
                    await self._safe_play(pytg, actual_chat, stream_obj)
                    self.joined_vcs.add(actual_chat)
                    self.current_vc_chat_id = actual_chat
                    self._song_started_at = time.time()
                    try:
                        self._song_duration = float(duration) if duration else 0.0
                    except Exception:
                        self._song_duration = 0.0
                except Exception as final_err:
                    utils.unmark_media(file_path)
                    self._active_media_file = None
                    return False, f"Could not stream media: {final_err}", None
                    
            song_info = {
                "title": title,
                "duration": duration,
                "thumb": thumb,
                "file_path": file_path,
                "play_type": play_type,
                "userbot_name": self.name,
                "userbot_id": self.session_id,
                "username": self.username
            }
            
            # Automatically unmute the stream for music playback
            try:
                await utils.pytg_unmute(pytg, actual_chat)
                self.is_muted = False
                logger.info(f"Automatically unmuted userbot {self.session_id} for song playing in {actual_chat}.")
            except Exception as unmute_err:
                logger.warning(f"Could not auto-unmute stream on play: {unmute_err}")
                utils.report_error(f"userbot.play_song.unmute:{self.session_id}", unmute_err)

            # Sync participant state to Telegram server (unmute mic and start/stop camera video tile)
            try:
                is_video_streaming = bool(play_type == "video" and has_video_track)
                await self.sync_call_participant_state(
                    actual_chat,
                    muted=False,
                    video_stopped=(False if is_video_streaming else True)
                )
                logger.info(f"Synced participant state for {actual_chat}: muted=False, video_stopped={False if is_video_streaming else True}")
            except Exception as vid_status_err:
                logger.debug(f"Direct video call status update note: {vid_status_err}")
            
            # Save playing status in MongoDB
            sess_data = database.get_session(self.session_id)
            if sess_data:
                sess_data["current_song"] = {
                    "title": title,
                    "duration": duration,
                    "play_type": play_type,
                    "query": query or title,
                    "chat_id": actual_chat
                }
                database.save_session(sess_data)
                
            self.current_song = song_info
            return True, f"Now playing {title}", song_info
        except Exception as e:
            logger.error(f"Error playing media: {e}")
            return False, f"Error playing media: {e}", None

    async def get_groups(self, force_refresh: bool = False) -> list:
        """
        Returns group dialogs, utilizing a 60-second cache to ensure newly joined groups
        are automatically detected and broadcasted to without requiring a bot restart.
        """
        current_time = time.time()
        # Cache dialogs for 60 seconds unless force-refreshed (so new groups are dynamically picked up)
        if force_refresh or not self.groups_cache or (current_time - self.groups_cache_time > 60):
            if not self.client or not self.client.is_connected():
                logger.debug(f"Userbot {self.session_id} is disconnected, skipping dialog fetch.")
                return self.groups_cache or []
            try:
                logger.info(f"Fetching dialogs for userbot {self.session_id} to refresh groups cache...")
                async with _dialog_fetch_semaphore:
                    dialogs = await asyncio.wait_for(self.client.get_dialogs(limit=50), timeout=15.0)
                self._consecutive_timeouts = 0
                # Store lightweight descriptors only (NO full Dialog / Message / MessageEntityMention objects)
                valid_groups = []
                user_count = 0
                for d in dialogs:
                    if d.is_user:
                        user_count += 1
                    elif d.is_group and not getattr(d.entity, "broadcast", False):
                        valid_groups.append(_make_light_group(d))
                    else:
                        try:
                            d.message = None
                        except Exception:
                            pass
                del dialogs
                self.groups_cache = valid_groups
                self.groups_cache_time = current_time

                # Update DB stats
                sess_data = database.get_session(self.session_id)
                if sess_data:
                    sess_data.setdefault("stats", {})["group_count"] = len(self.groups_cache)
                    sess_data["stats"]["user_count"] = user_count
                    database.save_session(sess_data)
            except Exception as e:
                err_name = type(e).__name__
                err_low = str(e).lower()
                logger.error(f"Error fetching dialogs for userbot {self.session_id}: {err_name}: {e}")
                # Immediately clean up permanently dead/banned/revoked sessions
                if err_name in (
                    "AuthKeyUnregisteredError",
                    "UserDeactivatedError",
                    "UserDeactivatedBanError",
                    "SessionRevokedError",
                    "AuthKeyDuplicatedError",
                ) or "database disk image is malformed" in err_low:
                    logger.error(f"Dead/corrupted session detected for {self.session_id} ({err_name}). Marking dead...")
                    dead_doc = database.get_session(self.session_id)
                    if dead_doc:
                        if "database disk image is malformed" in err_low and "session_bytes" in dead_doc:
                            del dead_doc["session_bytes"]
                        dead_doc["status"] = "dead"
                        dead_doc["desired_running"] = False
                        dead_doc["last_error"] = f"Dead session ({err_name})"
                        database.save_session(dead_doc)
                    self.groups_cache = None
                    asyncio.create_task(self._mark_unauthorized_and_cleanup(f"Dead session ({err_name})"))
                    return []
                fw_sec = _flood_wait_seconds(e)
                if fw_sec:
                    try:
                        fw_doc = database.get_session(self.session_id)
                        if fw_doc:
                            fw_doc["flood_until"] = time.time() + int(fw_sec)
                            database.save_session(fw_doc)
                    except Exception:
                        pass
                # Track repeated timeouts so a stuck userbot does not retry endlessly
                if isinstance(e, (asyncio.TimeoutError, TimeoutError)) or "timeout" in err_low:
                    self._consecutive_timeouts = getattr(self, "_consecutive_timeouts", 0) + 1
                    if self._consecutive_timeouts >= 5:
                        logger.error(
                            f"Userbot {self.session_id} hit {self._consecutive_timeouts} consecutive dialog timeouts. "
                            f"Disconnecting to protect event loop and RAM."
                        )
                        self.groups_cache = None
                        self._consecutive_timeouts = 0
                        asyncio.create_task(self.stop(preserve_status=False))
                        return []
                if not self.groups_cache:
                    self.groups_cache = []
        return self.groups_cache

    async def start(self) -> bool:
        if self.is_running:
            return True
            
        sess_data = database.get_session(self.session_id, include_bytes=True)
        if not sess_data:
            logger.error(f"Session data not found in DB for {self.session_id}")
            return False
            
        # Initialize in-memory settings
        self.settings = sess_data.get("settings", {})
        if sess_data.get("phone"):
            self.phone = sess_data.get("phone")
        if sess_data.get("user_id"):
            try:
                self.owner_id = int(sess_data.get("user_id"))
            except Exception:
                self.owner_id = sess_data.get("user_id")
        self._welcomed_cache = set(sess_data.get("stats", {}).get("welcomed_users", []))
        
        # Cross-platform session path normalization:
        # DB may contain Windows paths (e.g. F:\villainAdsbot4\user_data\...) when running on Linux/Docker,
        # or vice-versa. Always normalize to the current platform's USER_DATA_DIR.
        user_id_val = sess_data.get("user_id") or "common"
        phone_val = sess_data.get("phone") or self.session_id
        normalized_dir = os.path.join(config.USER_DATA_DIR, str(user_id_val), "sessions")
        expected_session_file = os.path.join(normalized_dir, f"{phone_val}.session")
        
        raw_session_file = sess_data.get("session_file")
        if not raw_session_file or not os.path.exists(raw_session_file):
            session_file = expected_session_file
        else:
            session_file = raw_session_file
            
        sess_data["session_file"] = session_file

        # Restore session file from MongoDB if it was saved
        session_bytes = sess_data.get("session_bytes")
        # Prefer compact StringSession stored in MongoDB (zero disk I/O, zero SQLite lock, instant startup)
        session_string = sess_data.get("session_string")
        session_bytes = sess_data.get("session_bytes")
        telethon_session_arg = None

        if session_string:
            from telethon.sessions import StringSession
            try:
                telethon_session_arg = StringSession(session_string)
            except Exception as ss_err:
                logger.warning(f"Invalid session_string for {self.session_id}, falling back to file: {ss_err}")
                telethon_session_arg = None

        if telethon_session_arg is None and session_bytes:
            try:
                os.makedirs(os.path.dirname(session_file), exist_ok=True)
                with open(session_file, "wb") as f:
                    f.write(session_bytes)

                # Delete any stale SQLite journal/WAL files to prevent mismatch corruption
                for suffix in ["-wal", "-shm", "-journal"]:
                    try:
                        if os.path.exists(session_file + suffix):
                            os.remove(session_file + suffix)
                    except Exception:
                        pass

                logger.info(f"Restored session file from MongoDB to {session_file}")
            except Exception as e:
                logger.error(f"Failed to restore session file from MongoDB to {session_file}: {e}")

        if telethon_session_arg is None:
            if not os.path.exists(session_file):
                # Fallback check in normalized_dir if original path didn't exist
                if os.path.exists(expected_session_file):
                    session_file = expected_session_file
                    sess_data["session_file"] = session_file
                else:
                    logger.error(f"Session file not found: {session_file} (tried expected: {expected_session_file})")
                    sess_data = database.get_session(self.session_id)
                    if sess_data:
                        sess_data["status"] = "stopped"
                        database.save_session(sess_data)
                    session_lock.release(self.session_id)
                    return False
            telethon_session_arg = session_file
            
        # Spoof a deterministic device profile to avoid detection
        device_prof = utils.get_device_profile(self.session_id)
        # Ensure session uses consistent API credentials (saved in DB or deterministically mapped)
        sess_data = database.get_session(self.session_id)
        api_id = sess_data.get("api_id") if sess_data else None
        api_hash = sess_data.get("api_hash") if sess_data else None
        if not api_id or not api_hash:
            api_id, api_hash = config.get_deterministic_api_id_hash(self.session_id)
            if sess_data and api_id and api_hash:
                sess_data["api_id"] = api_id
                sess_data["api_hash"] = api_hash
                database.save_session(sess_data)
        # A session may only be used by ONE process. Two instances using the
        # same session file destroy the account with AuthKeyDuplicatedError.
        if not session_lock.acquire(self.session_id):
            logger.error(
                f"Session {self.session_id} is already in use by another "
                f"process - this account is NOT started here."
            )
            self.is_running = False
            return False

        from telethon.network.connection import ConnectionTcpObfuscated

        # The proxy of this account. Telegram counts every account of an IP
        # address together, so without a proxy only a handful of accounts can
        # be active at the same time.
        #
        # IMPORTANT: the proxy is read ONCE, when the account starts. The IP
        # of a running account never changes on its own - Telegram revokes the
        # session (AUTH_KEY_DUPLICATED) when the same auth key suddenly shows
        # up from a different IP. Rotating is a deliberate admin action that
        # disconnects the account first.
        proxy_kwargs = {}
        try:
            from villain_ads_bot.core import proxy as _proxy
            account_proxy = _proxy.resolve_session_proxy(self.session_id)
            if account_proxy:
                telethon_proxy = _proxy.build_telethon_proxy(account_proxy)
                if telethon_proxy:
                    proxy_kwargs["proxy"] = telethon_proxy
                    connection_class = _proxy.get_connection_class(account_proxy)
                    proxy_kwargs["connection"] = connection_class
                    logger.info(
                        f"Userbot {self.session_id} will connect through "
                        f"{_proxy.redact(account_proxy)}"
                    )
        except Exception as proxy_err:
            logger.warning(f"Could not apply the proxy for {self.session_id}: {proxy_err}")

        _needs_live_updates = bool(
            self.settings.get("auto_welcome")
            or self.settings.get("auto_reply")
            or self.settings.get("tag_reply")
            or self.settings.get("autochat_enabled")
        )
        self.client = TelegramClient(
            telethon_session_arg,
            api_id,
            api_hash,
            connection=proxy_kwargs.pop("connection", ConnectionTcpObfuscated),
            connection_retries=4,
            retry_delay=1,
            timeout=15,
            auto_reconnect=True,
            receive_updates=_needs_live_updates,
            device_model=device_prof["device_model"],
            system_version=device_prof["system_version"],
            app_version=device_prof["app_version"],
            lang_code=device_prof.get("lang_code", "en"),
            **proxy_kwargs
        )
        self.client.parse_mode = "html"

        # SQLite optimizations & OS lock check apply ONLY when backed by a SQLite file
        if isinstance(telethon_session_arg, str):
            try:
                conn = self.client.session._conn
                if conn:
                    conn.execute("PRAGMA journal_mode=MEMORY;")
                    conn.execute("PRAGMA synchronous=NORMAL;")
            except Exception as sqlite_opt_err:
                logger.warning(f"Could not optimize SQLite session parameters: {sqlite_opt_err}")

            import sqlite3
            if os.path.exists(session_file):
                test_conn = None
                try:
                    test_conn = sqlite3.connect(session_file, timeout=0.1)
                    test_conn.execute("BEGIN IMMEDIATE")
                    test_conn.commit()
                except sqlite3.OperationalError as e:
                    if "database is locked" in str(e).lower() or "busy" in str(e).lower():
                        logger.error(f"Cannot start userbot {self.session_id} because session file is locked by the OS.")
                        return False
                finally:
                    if test_conn:
                        try:
                            test_conn.close()
                        except Exception:
                            pass

        try:
            try:
                await asyncio.wait_for(self.client.connect(), timeout=20.0)
            except asyncio.TimeoutError:
                if proxy_kwargs:
                    logger.warning(f"Proxy connect timed out for {self.session_id}; retrying direct connection...")
                    await _safe_disconnect(self.client, timeout=5.0)
                    self.client = TelegramClient(
                        telethon_session_arg,
                        api_id,
                        api_hash,
                        connection=ConnectionTcpObfuscated,
                        connection_retries=3,
                        retry_delay=1,
                        timeout=15,
                        auto_reconnect=True,
                        device_model=device_prof["device_model"],
                        system_version=device_prof["system_version"],
                        app_version=device_prof["app_version"],
                        lang_code=device_prof.get("lang_code", "en"),
                    )
                    self.client.parse_mode = "html"
                    await asyncio.wait_for(self.client.connect(), timeout=20.0)
                else:
                    raise
            
            # Check authorization with retry
            is_authorized = False
            try:
                is_authorized = await asyncio.wait_for(self.client.is_user_authorized(), timeout=15.0)
            except Exception:
                pass
            if not is_authorized:
                await asyncio.sleep(2.0)
                try:
                    is_authorized = await asyncio.wait_for(self.client.is_user_authorized(), timeout=15.0)
                except Exception:
                    pass

            if not is_authorized:
                logger.warning(f"Userbot {self.session_id} is unauthorized or pending authorization.")
                # Mark status as unauthorized safely WITHOUT deleting session files or credentials
                await self._mark_unauthorized_and_cleanup(reason="Session unauthorized or requires re-login.")
                return False
                
            self.is_running = True
            
            # Refresh name and username info preserving cloned profile or custom name
            try:
                me = await self.client.get_me()
                if me:
                    self.me_id = me.id
                    full_n = f"{me.first_name or ''} {me.last_name or ''}".strip()
                    if sess_data.get("is_cloned") or sess_data.get("cloned_name"):
                        self.name = sess_data.get("cloned_name") or full_n or "UserBot"
                    else:
                        self.name = full_n or sess_data.get("name") or "UserBot"
                    sess_data["name"] = self.name
                    self.username = me.username or ""
                    sess_data["username"] = me.username or ""
            except Exception as me_err:
                logger.warning(f"Could not fetch get_me for {self.session_id} on startup: {me_err}")
                
            self.owner_id = sess_data.get("user_id") or sess_data.get("owner_id")
            self.phone = sess_data.get("phone")
                
            # Apply configurations safely
            global_settings = database.get_global_settings()
            
            # Auto-join configured channels/groups on startup (respects admin panel toggle and custom links)
            auto_join_enabled = global_settings.get("userbot_auto_join_enabled", True)
            if auto_join_enabled:
                joined_channels = sess_data.get("joined_channels", [])
                target_auto_joins = []
                
                # Check if admin has configured or cleared userbot_auto_join_links
                configured_joins = global_settings.get("userbot_auto_join_links")
                if configured_joins is not None:
                    raw_joins = configured_joins
                elif not global_settings.get("userbot_auto_join_admin_managed"):
                    raw_joins = config.DEFAULT_GLOBAL_SETTINGS.get("userbot_auto_join_links", [])
                else:
                    raw_joins = []

                for lnk in raw_joins:
                    lnk_clean = (lnk or "").strip()
                    if lnk_clean and lnk_clean not in joined_channels and lnk_clean not in target_auto_joins:
                        target_auto_joins.append(lnk_clean)

                if target_auto_joins and not sess_data.get("support_joined"):
                    async def _delayed_safe_joins():
                        # Wait 25s after connection to avoid spamming MTProto during handshake
                        await asyncio.sleep(25.0)
                        if self.is_running and self.client and self.client.is_connected():
                            await force_join_channels(self.client, target_auto_joins, session_id=self.session_id)
                            sess_data["support_joined"] = True
                            database.save_session(sess_data)
                    t_join1 = asyncio.create_task(_delayed_safe_joins())
                    self.bg_tasks.add(t_join1)
                    t_join1.add_done_callback(self.bg_tasks.discard)

            # Apply branding to this freshly hosted userbot.
            # ANY of name-text / bio-text / branding-username triggers it, so a
            # Apply branding or revert if branding is turned off
            brand_name_enabled = global_settings.get("branding_name_enabled", False)
            brand_bio_enabled = global_settings.get("branding_bio_enabled", False)
            brand_name_text = (global_settings.get("branding_name_text") or "").strip()
            brand_bio_text = (global_settings.get("branding_bio_text") or "").strip()
            has_branding = (brand_name_enabled and brand_name_text) or (brand_bio_enabled and brand_bio_text)

            if has_branding and not _is_cloned_session(sess_data):
                t_brand = asyncio.create_task(apply_branding(self.client, "", sess_data))
                self.bg_tasks.add(t_brand)
                t_brand.add_done_callback(self.bg_tasks.discard)
            elif sess_data.get("branding_base_name") is not None or sess_data.get("branding_applied_name_suffix") or sess_data.get("branding_applied_bio_suffix") or not has_branding:
                # Branding was switched off or removed -> revert profile to pure state
                t_brand = asyncio.create_task(_revert_branding(self.client, sess_data))
                self.bg_tasks.add(t_brand)
                t_brand.add_done_callback(self.bg_tasks.discard)
                
            # Register event handlers
            self._register_handlers()

            # Lazy PyTgCalls init by default to save RAM & background threads on 1 GB containers.
            # Set PREWARM_PYTGCALLS=1 to opt back into eager startup pre-warming.
            if (
                PYTGCALLS_AVAILABLE
                and PyTgCalls is not None
                and os.getenv("PREWARM_PYTGCALLS", "").strip().lower() in ("1", "true", "yes")
            ):
                async def _prewarm_pytgcalls():
                    try:
                        await self.get_pytgcalls()
                        logger.info(f"Userbot {self.session_id}: PyTgCalls pre-warmed and ready for VC.")
                    except Exception as prewarm_err:
                        logger.warning(f"Userbot {self.session_id}: PyTgCalls pre-warm failed: {prewarm_err}")
                t_prewarm = asyncio.create_task(_prewarm_pytgcalls())
                self.bg_tasks.add(t_prewarm)
                t_prewarm.add_done_callback(self.bg_tasks.discard)

            # Launch broadcast loop
            self.broadcast_task = asyncio.create_task(self.broadcast_loop())
            self.autochat_task = asyncio.create_task(self.autochat_loop())
            
            # Launch connection watchdog loop to keep userbot permanently active
            self.watchdog_task = asyncio.create_task(self._watchdog_loop())
            self.bg_tasks.add(self.watchdog_task)
            self.watchdog_task.add_done_callback(self.bg_tasks.discard)
            
            # Update status & persist desired state so redeploys resume running bots automatically
            sess_data["status"] = "running"
            sess_data["desired_running"] = True
                
            # Read session file into bytes to back up
            if os.path.exists(session_file):
                try:
                    with open(session_file, "rb") as f:
                        sess_data["session_bytes"] = f.read()
                except Exception as read_err:
                    logger.error(f"Failed to read session file for DB backup in start(): {read_err}")
                    
            # Auto-rejoin Voice Chat & resume song if configured in MongoDB (staggered & semaphore-limited)
            saved_vc_link = sess_data.get("vc_link")
            if saved_vc_link:
                async def _auto_rejoin_vc():
                    await asyncio.sleep(random.uniform(5.0, 20.0))
                    if not self.is_running:
                        return
                    async with _vc_rejoin_semaphore:
                        if not self.is_running:
                            return
                        logger.info(f"Userbot {self.session_id} auto-rejoining saved VC: {saved_vc_link}")
                        success, join_msg = await self.join_voice_chat(saved_vc_link)
                        if success:
                            saved_song = sess_data.get("current_song")
                            if saved_song:
                                logger.info(f"Userbot {self.session_id} resuming saved song: {saved_song['title']}")
                                await self.play_song(
                                    query=saved_song.get("query"),
                                    play_type=saved_song.get("play_type", "audio")
                                )
                t_rejoin = asyncio.create_task(_auto_rejoin_vc())
                self.bg_tasks.add(t_rejoin)
                t_rejoin.add_done_callback(self.bg_tasks.discard)

            # Mark account ONLINE immediately on startup (Telegram stays offline without this RPC)
            try:
                from telethon.tl.functions.account import UpdateStatusRequest
                await asyncio.wait_for(self.client(UpdateStatusRequest(offline=False)), timeout=8.0)
            except Exception:
                pass

            database.save_session(sess_data)
            logger.info(f"Userbot {self.session_id} started successfully.")
            return True
        except asyncio.TimeoutError:
            logger.error(f"Timeout starting userbot {self.session_id} (connection took too long)")
            self.is_running = False
            await _safe_disconnect(self.client, timeout=5.0)
            await self._mark_start_failed("Session start timed out")
            session_lock.release(self.session_id)
            return False
        except Exception as e:
            err_name = type(e).__name__
            err_low = str(e).lower()
            if "AuthKeyDuplicated" in err_name or "two different ip" in err_low:
                # The session is dead for good - the account has to log in again.
                logger.error(
                    f"Session {self.session_id} was used from two different IPs "
                    f"at the same time and can no longer be used. The account "
                    f"has to log in again."
                )
                await self._mark_unauthorized_and_cleanup(
                    reason=(
                        "AuthKeyDuplicatedError - the session was used from two "
                        "different IPs at the same time. Log the account in again."
                    ),
                    status="dead",
                )
                session_lock.release(self.session_id)
                return False
            logger.error(f"Failed to start userbot {self.session_id}: {e}")
            self.is_running = False
            await _safe_disconnect(self.client, timeout=5.0)
            
            err_class = e.__class__.__name__
            if err_class in (
                "UserDeactivatedError",
                "UserDeactivatedBanError",
                "AuthKeyUnregisteredError",
                "SessionRevokedError",
                "SessionExpiredError",
            ):
                logger.warning(f"Detected deactivated/revoked session {self.session_id} on startup. Performing cleanup.")
                await self._mark_unauthorized_and_cleanup(reason=str(e), status="dead")
            else:
                await self._mark_start_failed(str(e))
            session_lock.release(self.session_id)
            return False

    async def _mark_start_failed(self, reason: str):
        """
        A failed start must not leave the status as "running" in MongoDB.
        Otherwise the dashboard shows a phantom running account and the bot
        retries it on every restart.
        """
        try:
            sess_data = database.get_session(self.session_id)
            if sess_data:
                sess_data["status"] = "stopped"
                sess_data["last_error"] = str(reason)[:300]
                database.save_session(sess_data)
        except Exception:
            pass

    async def stop(self, preserve_status: bool = False):
        if not self.is_running:
            session_lock.release(self.session_id)
            return
            
        self.is_running = False
        
        if hasattr(self, "watchdog_task") and self.watchdog_task:
            self.watchdog_task.cancel()
            self.watchdog_task = None
            
        if self.broadcast_task:
            self.broadcast_task.cancel()

        if getattr(self, "autochat_task", None):
            self.autochat_task.cancel()
            self.autochat_task = None
            
        # Cancel the vc keepalive (if it was ever assigned) and EVERY
        # background task. Previously this whole block lived inside
        # `if self.vc_keepalive_task:` which was never assigned a Task, so
        # the cleanup never ran and background tasks (auto-rejoin, queue
        # timers) survived a stop and kept touching the voice chat.
        if getattr(self, "vc_keepalive_task", None):
            self.vc_keepalive_task.cancel()
            self.vc_keepalive_task = None

        for task in list(self.bg_tasks):
            try:
                task.cancel()
            except Exception:
                pass
        self.bg_tasks.clear()

        # Release the media file so it can be cleaned up on disk.
        try:
            utils.unmark_media(getattr(self, "_active_media_file", None))
        except Exception:
            pass
        self._active_media_file = None

        # 4.2 - the queue, the track timer and the "Now Playing" card were
        # never cleaned up. The timer kept running and later discarded
        # every queued track.
        try:
            from villain_ads_bot.handlers import player as _player
            for chat_id in list(_player._chat_queues.keys()):
                try:
                    await self.stop_song(chat_id)
                except Exception:
                    pass
            for chat_id, timer in list(_player._track_timer_tasks.items()):
                try:
                    if timer and not timer.done():
                        timer.cancel()
                except Exception:
                    pass
            _player._track_timer_tasks.clear()
        except Exception:
            pass
            
        if self.pytgcalls_client:
            try:
                if self.current_vc_chat_id:
                    await self._safe_leave(self.pytgcalls_client, self.current_vc_chat_id)
            except Exception:
                pass
            try:
                await self.pytgcalls_client.stop()
            except Exception:
                pass
            self.pytgcalls_client = None
            
        self.current_vc_chat_id = None
        self.groups_cache = None
        self.groups_cache_time = 0.0
        if hasattr(self, "_welcomed_cache") and self._welcomed_cache:
            self._welcomed_cache.clear()
            
        sess_data = database.get_session(self.session_id)
        if sess_data:
            if not preserve_status:
                sess_data["status"] = "stopped"
                sess_data["desired_running"] = False
            
            # Try to restore profile branding before disconnecting
            if self.client and self.client.is_connected():
                try:
                    await restore_branding(self.client, sess_data)
                except Exception as e:
                    logger.warning(f"Error restoring branding during stop: {e}")
                    
        if self.client:
            try:
                await self.client.disconnect()
            except Exception as e:
                logger.warning(f"Error disconnecting client: {e}")
        
        # Free the session for the next start.
        session_lock.release(self.session_id)
                
        # Now read session file and save to MongoDB after client is disconnected
        if sess_data:
            session_file = sess_data.get("session_file")
            if session_file and os.path.exists(session_file):
                try:
                    with open(session_file, "rb") as f:
                        sess_data["session_bytes"] = f.read()
                except Exception as read_err:
                    logger.error(f"Failed to read session file for DB backup in stop(): {read_err}")
            database.save_session(sess_data)
            
        import gc
        gc.collect()
                
        logger.info(f"Userbot {self.session_id} stopped.")

    def _register_handlers(self):
        @self.client.on(events.ChatAction())
        async def chat_action_handler(event):
            if not self.is_running:
                return
            try:
                # If this userbot joined or was added to a group/chat
                if event.user_joined or event.user_added:
                    me_id = getattr(self, "me_id", None)
                    if not me_id and self.client:
                        try:
                            me = await self.client.get_me()
                            me_id = getattr(me, "id", None)
                            self.me_id = me_id
                        except Exception:
                            pass
                    is_me = False
                    if event.user_id and event.user_id == me_id:
                        is_me = True
                    elif event.users and any(getattr(u, "id", None) == me_id for u in event.users):
                        is_me = True
                    elif getattr(event, "added_by", None) and getattr(event, "user_id", None) == me_id:
                        is_me = True

                    if is_me:
                        logger.info(f"Userbot {self.session_id} joined/added to new group {event.chat_id}! Resetting cache so next broadcast includes this group immediately.")
                        self.groups_cache_time = 0
                        await self.get_groups(force_refresh=True)
            except Exception as e:
                logger.debug(f"ChatAction error for userbot {self.session_id}: {e}")

        @self.client.on(events.NewMessage())
        async def message_handler(event):
            if not self.is_running:
                return
                
            # If a message is received in a group that isn't yet in groups_cache, mark cache expired so next broadcast includes it
            if event.is_group and self.groups_cache is not None:
                if event.chat_id not in [getattr(g, 'id', None) for g in self.groups_cache]:
                    self.groups_cache_time = 0

            # Group message handling (now allowed everywhere)
            if True:
                raw_text = (event.raw_text or "").strip()
                # Check for music/player commands (.play, /play, .vplay, .playforce, .skip, .queue, .song, etc.)
                match = re.match(r"(?i)^[./!?](play|vplay|cplay|stream|vstream|playforce|vplayforce|cplayforce|forceplay|vforceplay|skip|next|cskip|cnext|queue|q|playlist|cqueue|pause|resume|stop|end|mute|unmute|replay|loop|vc|joinvc|leavevc|vcleft|joinallvc|allvc|leaveallvc|allgrpvc)(?:@\w+)?(?:\s+([\s\S]*))?$", raw_text)
                if match:
                    sender_id = event.sender_id
                    sess = database.get_session(self.session_id)
                    if not sess and getattr(self, "phone", None):
                        sess = database.get_session(self.phone)
                    if not sess:
                        sess = database.get_session_fresh(self.session_id)
                    if not sess and getattr(self, "phone", None):
                        sess = database.get_session_fresh(self.phone)
                    owner_uid = sess.get("user_id") if sess else getattr(self, "owner_id", None)
                    
                    if not owner_uid and sender_id:
                        try:
                            user_sessions = database.get_sessions(sender_id)
                            if user_sessions:
                                for s in user_sessions:
                                    if s.get("phone") == self.phone or s.get("session_id") == self.session_id:
                                        owner_uid = sender_id
                                        break
                        except Exception:
                            pass
                    
                    me_id = getattr(self, "me_id", None)
                    if not me_id and self.client:
                        try:
                            me = await self.client.get_me()
                            me_id = getattr(me, "id", None)
                            self.me_id = me_id
                        except Exception:
                            pass
                            
                    global_settings = database.get_global_settings()
                    admins_list = global_settings.get("admins", [])
                    
                    is_authorized = (
                        bool(getattr(event, "out", False)) or 
                        (sender_id and owner_uid and str(sender_id) == str(owner_uid)) or 
                        (sender_id and me_id and sender_id == me_id) or 
                        (sender_id in config.ORIGINAL_ADMIN_IDS) or 
                        (sender_id in admins_list)
                    )
                    
                    cmd_str = match.group(1).lower()
                    
                    if not is_authorized and cmd_str not in ("song", "music"):
                        # Silently ignore commands from unauthorized users!
                        return

                    cmd = cmd_str
                    query = (match.group(2) or "").strip()
                    chat_id = event.chat_id
                    is_outgoing = bool(getattr(event, "out", False))
                    
                    # Deduplicate in case main bot also saw it
                    if utils.check_and_mark_command(chat_id, raw_text, msg_id=getattr(event, "id", 0)):
                        if cmd in ("play", "vplay", "cplay", "stream", "vstream", "playforce", "vplayforce", "cplayforce", "forceplay", "vforceplay"):
                            play_type = "video" if ("vplay" in cmd or "vstream" in cmd) else "audio"
                            is_force = any(k in cmd for k in ["force", "cplayforce"])
                            
                            # Handle private chat ("in bot")
                            if event.is_private:
                                target_vc = getattr(self, "current_vc_chat_id", None)
                                if not target_vc:
                                    from villain_ads_bot.services import userbot_manager
                                    running_vcs = [
                                        getattr(b, "current_vc_chat_id", None)
                                        for b in userbot_manager.get_running_userbots_for_owner(sender_id or self.session_id)
                                        if getattr(b, "current_vc_chat_id", None)
                                    ]
                                    if running_vcs:
                                        target_vc = running_vcs[0]
                                if not target_vc:
                                    err_box = utils.format_html_message(
                                        "<blockquote><b>» ❌ No Active Voice Chat Found</b>\n\n"
                                        "⚠️ <i>You sent this command in private chat, but the userbot is not currently in any Group Voice Chat.</i>\n\n"
                                        "💡 <b>Tip :</b> Join or start a Voice Chat in your group first!</blockquote>"
                                    )
                                    if is_outgoing:
                                        try: await event.edit(err_box)
                                        except Exception: await event.reply(err_box)
                                    else:
                                        await event.reply(err_box)
                                    return
                                chat_id = target_vc

                            reply_msg = None
                            if event.is_reply:
                                try:
                                    reply_msg = await event.get_reply_message()
                                except Exception:
                                    pass
                                if not reply_msg:
                                    r_id = getattr(getattr(event, "reply_to", None), "reply_to_msg_id", None)
                                    if r_id:
                                        try:
                                            reply_msg = await self.client.get_messages(event.chat_id, ids=r_id)
                                        except Exception:
                                            pass

                            local_file_path = None
                            audio_title = None
                            audio_duration = 0
                            
                            from villain_ads_bot.handlers.player import _active_chat_players, _chat_queues, _track_timer_tasks, _preparing_chats, get_chat_lock, play_next_in_queue
                            
                            display_target = query or "Replied Media"
                            inquiry_text = f"<b>» 🎧 Playing :</b> <b>{display_target}</b>"
                            if is_outgoing:
                                try:
                                    await event.edit(inquiry_text)
                                    prog = event
                                except Exception:
                                    prog = await event.reply(inquiry_text)
                            else:
                                prog = await event.reply(inquiry_text)
                            
                            if reply_msg and (
                                reply_msg.audio or reply_msg.video or getattr(reply_msg, "video_note", None)
                                or reply_msg.voice or reply_msg.document or getattr(reply_msg, "file", None)
                            ):
                                media_obj, audio_title, audio_duration = extract_media_info(reply_msg)
                                if media_obj:
                                    os.makedirs(config.DOWNLOADS_DIR, exist_ok=True)
                                    # Auto-adjust play_type for audio/voice vs video
                                    is_voice_rec = bool(getattr(reply_msg, "voice", None))
                                    is_vid = bool(getattr(reply_msg, "video", None) or getattr(reply_msg, "video_note", None))
                                    if not is_vid and is_voice_rec:
                                        play_type = "audio"
                                    elif is_vid and ("vplay" in cmd or "vstream" in cmd):
                                        play_type = "video"

                                    try:
                                        local_file_path = await fast_download_media(self.client, reply_msg, file="downloads/")
                                    except Exception as dl_err:
                                        await prog.edit(
                                            utils.format_html_message(
                                                f"<blockquote><b>» ❌ Failed To Download Media</b>\n\n"
                                                f"⚠️ <b>Error :</b> <code>{dl_err}</code></blockquote>"
                                            )
                                        )
                                        return
                                    if audio_title:
                                        try:
                                            await prog.edit(f"<b>» 🎧 Playing :</b> <b>{audio_title}</b>")
                                        except Exception:
                                            pass
                            elif not query:
                                await prog.edit(
                                    utils.format_html_message(
                                        f"<blockquote><b>» 💡 Music Player Usage Guide</b>\n\n"
                                        f"• <code>.{cmd} &lt;song name&gt;</code> (E.G. <code>.{cmd} Faded Alan Walker</code>)\n"
                                        f"• <code>/{cmd} &lt;song name&gt;</code>\n"
                                        f"• <code>.playforce &lt;song name&gt;</code> (Force Play Now)\n"
                                        f"• <code>.queue</code> / <code>.skip</code>\n"
                                        f"• <b>Thumbnail Mode :</b> <code>.thumb on</code> Or <code>.thumb off</code>\n"
                                        f"• Reply To Any Audio/Video/Voice File With <code>.{cmd}</code>\n\n"
                                        f"⚡ <i>Start Group Voice Chat Before Streaming.</i></blockquote>"
                                    )
                                )
                                return
                                
                            sender = await event.get_sender()
                            sender_name = getattr(sender, "first_name", "User") or "User"
                            requester_id = getattr(sender, "id", 0) or 0

                            # Fetch metadata if it's a query and not a local file
                            if query and not local_file_path:
                                try:
                                    t, m, s, thumb, vid = await YouTube.details(query)
                                    if t:
                                        audio_title = t
                                        try:
                                            await prog.edit(f"<b>» 🎧 Playing :</b> <b>{audio_title}</b>")
                                        except Exception:
                                            pass
                                    if s:
                                        audio_duration = s
                                except Exception as yt_err:
                                    logger.warning(f"Error fetching YouTube details in userbot: {yt_err}")
                                    
                            # If already playing, preparing, or queue has songs, and not force play -> Add to Queue
                            async with get_chat_lock(chat_id):
                                is_busy = (
                                    (chat_id in _active_chat_players and _active_chat_players[chat_id].get("bot")) or
                                    (chat_id in _preparing_chats) or
                                    (len(_chat_queues.get(chat_id, [])) > 0)
                                )
                                if is_busy and not is_force:
                                    if chat_id not in _chat_queues:
                                        _chat_queues[chat_id] = []
                                    _chat_queues[chat_id].append({
                                        "query": query,
                                        "play_type": play_type,
                                        "requester_name": sender_name,
                                        "requester_id": requester_id,
                                        "local_file": local_file_path,
                                        "title": audio_title or query,
                                        "duration": audio_duration,
                                        "thumb": None
                                    })
                                    pos = len(_chat_queues[chat_id])
                                    mins, secs = divmod(audio_duration or 0, 60)
                                    dur_str = f"{mins:02d}:{secs:02d}" if audio_duration else "03:00"
                                    mode_emoji = "🎬 Video" if play_type == "video" else "🎙️ Audio"
                                    
                                    await prog.edit(
                                        utils.format_html_message(
                                            f"<blockquote><b>» 📋 Added To Queue : #{pos}</b>\n\n"
                                            f"<b>📌 Title :</b> <b>{audio_title or query}</b>\n"
                                            f"<b>⏱️ Duration :</b> <code>{dur_str}</code>\n"
                                            f"<b>🎧 Mode :</b> <b>{mode_emoji}</b>\n"
                                            f"<b>👤 Requested By :</b> <a href=\"tg://user?id={requester_id}\">{sender_name}</a>\n\n"
                                            f"💡 <i>Track Will Play Automatically After Current Song Finishes.</i></blockquote>"
                                        )
                                    )
                                    return
                                else:
                                    _preparing_chats.add(chat_id)

                            try:
                                # Cancel previous timer
                                prev_timer = _track_timer_tasks.pop(chat_id, None)
                                if prev_timer and not prev_timer.done():
                                    prev_timer.cancel()
                                    
                                success, msg, song_info = await self.play_song(
                                    query=query,
                                    play_type=play_type,
                                    chat_id=chat_id,
                                    local_file=local_file_path,
                                    title=audio_title,
                                    duration=audio_duration
                                )
                                
                                if not success or not song_info:
                                    await prog.edit(
                                        utils.format_html_message(
                                            f"<blockquote><b>» ❌ Playback Failed</b>\n\n"
                                            f"⚠️ <b>Error :</b> <code>{msg}</code>\n\n"
                                            f"💡 <b>Tip :</b> Make Sure Group Voice Chat Is Started!</blockquote>"
                                        )
                                    )
                                    try:
                                        await asyncio.sleep(5)
                                        await prog.delete()
                                    except Exception:
                                        pass
                                    return
                            finally:
                                _preparing_chats.discard(chat_id)

                            companion_bots = []
                            try:
                                from villain_ads_bot.services import userbot_manager
                                companion_bots = userbot_manager.get_running_userbots_in_vc(chat_id, exclude_bot=self)
                                if not companion_bots:
                                    owner_uid = getattr(self, "owner_id", None) or requester_id
                                    companion_bots = userbot_manager.get_running_userbots_for_owner(
                                        owner_uid, chat_id=chat_id, exclude_bot=self
                                    )
                            except Exception as c_lookup_err:
                                logger.debug(f"Companion bot lookup error in userbot: {c_lookup_err}")

                            if companion_bots and song_info.get("file_path"):
                                local_fp = song_info["file_path"]
                                async def _stream_companion_play(c_bot):
                                    try:
                                        c_ok, c_msg, _ = await c_bot.play_song(
                                            query="",
                                            play_type=play_type,
                                            chat_id=chat_id,
                                            local_file=local_fp,
                                            title=song_info.get("title"),
                                            duration=song_info.get("duration", 30)
                                        )
                                        if c_ok:
                                            await c_bot.unmute_mic(chat_id)
                                            logger.info(f"Companion userbot {c_bot.session_id} streaming track in VC {chat_id}")
                                        else:
                                            logger.debug(f"Companion userbot {c_bot.session_id} play skipped: {c_msg}")
                                    except Exception as c_err:
                                        logger.warning(f"Companion userbot {c_bot.session_id} stream error: {c_err}")

                                async def _broadcast_to_companions():
                                    await asyncio.gather(*[_stream_companion_play(cb) for cb in companion_bots], return_exceptions=True)

                                asyncio.create_task(_broadcast_to_companions())

                            title = song_info.get("title", "Unknown Track")
                            duration = song_info.get("duration", 0)
                            mins, secs = divmod(duration, 60)
                            dur_str = f"{mins:02d}:{secs:02d}" if duration > 0 else "Live Stream"
                            mode_emoji = "🎬 Video Stream" if play_type == "video" else "🎙️ Audio Stream"
                            bot_count = len(companion_bots) + 1
                            bot_count_str = f" [{bot_count} Bots]" if bot_count > 1 else ""
                            
                            np_text = utils.format_html_message(
                                f"<blockquote><b>» 🎵 Now Streaming{bot_count_str}</b>\n\n"
                                f"<b>📌 Title :</b> <b>{title}</b>\n"
                                f"<b>⏱️ Duration :</b> <code>{dur_str}</code>\n"
                                f"<b>🎧 Mode :</b> <b>{mode_emoji}</b>\n"
                                f"<b>👤 Requested By :</b> <a href=\"tg://user?id={requester_id}\">{sender_name}</a>\n"
                                f"<b>🤖 Stream Source :</b> <b>{self.name}</b>\n\n"
                                f"⚡ <i>Controls : .pause, .resume, .skip, .queue, .stop, .vc</i></blockquote>"
                            )
                            
                            # Remove the card of the previous song so the chat
                            # never accumulates stale player cards.
                            try:
                                from villain_ads_bot.handlers.player import delete_now_playing_card
                                await delete_now_playing_card(chat_id, bot_obj=self)
                            except Exception:
                                pass
                            
                            _active_chat_players[chat_id] = {
                                "bot": self,
                                "companion_bots": companion_bots,
                                "song_info": song_info,
                                "msg_id": None,
                                "is_paused": False,
                                "is_muted": False
                            }
                            
                            dur_track = song_info.get("duration", 30) or 30
                            async def ub_track_auto_timer():
                                await asyncio.sleep(max(dur_track + 30, 300))
                                await play_next_in_queue(chat_id)
                            _track_timer_tasks[chat_id] = asyncio.create_task(ub_track_auto_timer())
                            
                            thumb_enabled = database.get_thumbnail_setting(chat_id)
                            local_thumb = await get_local_thumbnail(song_info.get("thumb"), song_info.get("vid") or (vid if 'vid' in locals() else None)) if thumb_enabled else None
                            if local_thumb:
                                song_info["thumb"] = local_thumb
                            
                            from villain_ads_bot.handlers.player import _main_bot, build_now_playing_markup, get_main_bot_username
                            buttons = build_now_playing_markup(chat_id, is_paused=False, is_muted=False)
                            
                            sent_msg = None
                            # 1. Try sending via inline query so it shows "via @xtradsbot"
                            bot_username = get_main_bot_username()
                            try:
                                inline_results = await asyncio.wait_for(
                                    self.client.inline_query(bot_username, f"player:{chat_id}"),
                                    timeout=2.0
                                )
                                if inline_results and len(inline_results) > 0:
                                    sent_msg = await inline_results[0].click(chat_id)
                            except Exception as in_err:
                                logger.debug(f"Userbot inline query via @{bot_username} failed: {in_err}")

                            # 2. If inline query didn't send, fallback to _main_bot or direct userbot message
                            if not sent_msg:
                                if _main_bot:
                                    try:
                                        # Main bot sends text card only (no thumbnail from bot)
                                        sent_msg = await asyncio.wait_for(
                                            _main_bot.send_message(chat_id, np_text, buttons=buttons, parse_mode="html"),
                                            timeout=3.0
                                        )
                                    except Exception as mb_err:
                                        logger.debug(f"_main_bot send_message note: {mb_err}")

                                if not sent_msg:
                                    try:
                                        if thumb_enabled and local_thumb and os.path.exists(local_thumb):
                                            sent_msg = await self.client.send_file(chat_id, local_thumb, caption=np_text, parse_mode="html")
                                        else:
                                            sent_msg = await self.client.send_message(chat_id, np_text, parse_mode="html")
                                    except Exception as ub_err:
                                        logger.warning(f"Userbot direct send failed: {ub_err}")
                                        try:
                                            sent_msg = await self.client.send_message(chat_id, np_text, parse_mode="html")
                                        except Exception:
                                            pass

                            # Delete temporary search progress message
                            try:
                                await prog.delete()
                            except Exception:
                                pass

                            if sent_msg and hasattr(sent_msg, "id") and chat_id in _active_chat_players:
                                _active_chat_players[chat_id]["msg_id"] = sent_msg.id
                            return

                        elif cmd in ("skip", "next", "cskip", "cnext"):
                            try:
                                await event.delete()
                            except Exception:
                                pass
                            from villain_ads_bot.handlers.player import _chat_queues, _active_chat_players, _track_timer_tasks, _chat_replay_mode, play_next_in_queue, delete_now_playing_card
                            _chat_replay_mode.pop(chat_id, None)
                            
                            await delete_now_playing_card(chat_id, bot_obj=self)
                            old_p = _active_chat_players.get(chat_id)
                                    
                            queue_list = _chat_queues.get(chat_id, [])
                            prev_timer = _track_timer_tasks.pop(chat_id, None)
                            if prev_timer and not prev_timer.done() and prev_timer != asyncio.current_task():
                                prev_timer.cancel()

                            if not queue_list:
                                stale_cb = old_p.get("companion_bots", []) if old_p else []
                                for cb in stale_cb:
                                    try:
                                        await cb.stop_song(chat_id, leave_vc=False)
                                    except Exception:
                                        pass
                                await self.stop_song(chat_id, leave_vc=False)
                                prog = await event.respond(
                                    utils.format_html_message(
                                        "<blockquote><b>» ⏹️ Ending Song...</b></blockquote>"
                                    )
                                )
                                asyncio.create_task(utils.delayed_delete(prog, 3))
                                return

                            prog = await event.respond(
                                utils.format_html_message(
                                    "<blockquote><b>» ⏭️ Skipping Song...</b></blockquote>"
                                )
                            )
                            await play_next_in_queue(chat_id)
                            asyncio.create_task(utils.delayed_delete(prog, 3))
                            return

                        elif cmd in ("queue", "q", "playlist", "cqueue"):
                            from villain_ads_bot.handlers.player import _active_chat_players, _chat_queues
                            active = _active_chat_players.get(chat_id)
                            queue = _chat_queues.get(chat_id, [])
                            
                            if not active and not queue:
                                prog = await event.reply(
                                    utils.format_html_message(
                                        "<blockquote><b>» 📜 Queue Playlist</b>\n\n"
                                        "<i>Queue Is Currently Empty. Use <code>.play &lt;song&gt;</code> To Add Tracks!</i></blockquote>"
                                    )
                                )
                                return
                                
                            np_info = active.get("song_info", {}) if active else {}
                            np_title = np_info.get("title", "Unknown Track")
                            np_dur = np_info.get("duration", 0)
                            mins, secs = divmod(np_dur, 60)
                            np_dur_str = f"{mins:02d}:{secs:02d}" if np_dur else "Live"
                            
                            text = (
                                "<blockquote><b>» 📜 Queue Playlist</b>\n\n"
                                f"🎵 <b>Now Playing :</b>\n"
                                f"• <b>{np_title}</b> (<code>{np_dur_str}</code>)\n\n"
                            )
                            
                            if queue:
                                text += "📋 <b>Upcoming Queue :</b>\n"
                                for idx, item in enumerate(queue[:10], 1):
                                    item_title = item.get("title") or item.get("query") or "Unknown"
                                    item_dur = item.get("duration", 0)
                                    m, s = divmod(item_dur, 60)
                                    d_str = f"{m:02d}:{s:02d}" if item_dur else "03:00"
                                    req = item.get("requester_name", "User")
                                    text += f"{idx}. <b>{item_title}</b> (<code>{d_str}</code>) | <i>{req}</i>\n"
                                    
                                if len(queue) > 10:
                                    text += f"\n<i>...And {len(queue) - 10} More Tracks</i>\n"
                            else:
                                text += "📋 <b>Upcoming Queue :</b>\n<i>No Tracks In Queue.</i>\n"
                                
                            text += "\n💡 <i>Use <code>.skip</code> To Play Next Track.</i></blockquote>"
                            prog = await event.reply(utils.format_html_message(text))
                            return

                        elif cmd in ("song", "music"):
                            if not query:
                                prog = await event.reply(
                                    utils.format_html_message(
                                        f"<blockquote><b>» 💡 Song Download Usage</b>\n\n"
                                        f"• <code>.{cmd} &lt;song name or youtube link&gt;</code></blockquote>"
                                    )
                                )
                                return
                                
                            prog = await event.reply(
                                utils.format_html_message(
                                    f"<blockquote><b>» 📥 Downloading Song</b>\n\n"
                                    f"⏳ <i>Searching And Downloading <code>{query}</code> From Youtube...</i></blockquote>"
                                )
                            )
                            file_path, title, duration, thumb = await download_media(query, download_type="audio")
                            if not file_path or not os.path.exists(file_path):
                                await prog.edit(
                                    utils.format_html_message(
                                        f"<blockquote><b>» ❌ Download Failed</b>\n\n"
                                        f"⚠️ Failed To Download Audio From Youtube.</blockquote>"
                                    )
                                )
                                return
                                
                            mins, secs = divmod(duration or 0, 60)
                            dur_str = f"{mins:02d}:{secs:02d}" if duration else "03:00"
                            caption = utils.format_html_message(
                                f"<blockquote><b>» 🎵 Downloaded Track</b>\n\n"
                                f"<b>📌 Title :</b> <b>{title or query}</b>\n"
                                f"<b>⏱️ Duration :</b> <code>{dur_str}</code>\n"
                                f"<b>🤖 Downloaded By :</b> <b>{self.name}</b></blockquote>"
                            )
                            try:
                                dur_int = int(duration or 0)
                                audio_attr = types.DocumentAttributeAudio(
                                    duration=dur_int,
                                    title=str(title or query),
                                    performer="Villain Music"
                                ) if hasattr(types, "DocumentAttributeAudio") else None
                                
                                await self.client.send_file(
                                    chat_id,
                                    file_path,
                                    caption=caption,
                                    thumb=thumb if (thumb and os.path.exists(thumb)) else None,
                                    attributes=[audio_attr] if audio_attr else None
                                )
                                await prog.delete()
                            except Exception as up_err:
                                await prog.edit(
                                    utils.format_html_message(
                                        f"<blockquote><b>» ❌ Upload Failed</b>\n\n"
                                        f"⚠️ <code>{up_err}</code></blockquote>"
                                    )
                                )
                            return
                            
                        elif cmd == "pause":
                            try:
                                await event.delete()
                            except Exception:
                                pass
                            prog = await event.respond(
                                utils.format_html_message(
                                    "<blockquote><b>» ⏸️ Pausing Song...</b></blockquote>"
                                )
                            )
                            try:
                                pytg = await self.get_pytgcalls()
                                await pytg.pause_stream(chat_id)
                                from villain_ads_bot.handlers.player import _active_chat_players
                                active_info = _active_chat_players.get(chat_id, {})
                                for cb in active_info.get("companion_bots", []):
                                    try:
                                        cb_pytg = await cb.get_pytgcalls()
                                        await cb_pytg.pause_stream(chat_id)
                                    except Exception:
                                        pass
                            except Exception:
                                pass
                            asyncio.create_task(utils.delayed_delete(prog, 3))
                            return
                            
                        elif cmd == "resume":
                            try:
                                await event.delete()
                            except Exception:
                                pass
                            prog = await event.respond(
                                utils.format_html_message(
                                    "<blockquote><b>» ▶️ Resuming Song...</b></blockquote>"
                                )
                            )
                            try:
                                pytg = await self.get_pytgcalls()
                                await pytg.resume_stream(chat_id)
                                from villain_ads_bot.handlers.player import _active_chat_players
                                active_info = _active_chat_players.get(chat_id, {})
                                for cb in active_info.get("companion_bots", []):
                                    try:
                                        cb_pytg = await cb.get_pytgcalls()
                                        await cb_pytg.resume_stream(chat_id)
                                    except Exception:
                                        pass
                            except Exception:
                                pass
                            asyncio.create_task(utils.delayed_delete(prog, 3))
                            return
                            
                        elif cmd in ("replay", "loop"):
                            try:
                                await event.delete()
                            except Exception:
                                pass
                            from villain_ads_bot.handlers.player import _active_chat_players, _chat_replay_mode, _track_timer_tasks, play_next_in_queue
                            
                            active_sess = _active_chat_players.get(chat_id)
                            if not active_sess or not active_sess.get("song_info"):
                                prog = await event.respond(
                                    utils.format_html_message(
                                        "<blockquote><b>» ⚠️ No Active Stream Playing</b>\n\n"
                                        "Play a song or video first using <code>.play</code> or <code>.vplay</code>.</blockquote>"
                                    )
                                )
                                asyncio.create_task(utils.delayed_delete(prog, 4))
                                return

                            args = (event.text or "").strip().split()
                            sub_cmd = args[1].lower() if len(args) > 1 else ""

                            if sub_cmd == "off":
                                _chat_replay_mode.pop(chat_id, None)
                                prog = await event.respond(
                                    utils.format_html_message(
                                        "<blockquote><b>» 🔁 Replay Mode Disabled</b>\n\n"
                                        "Track will not loop anymore.</blockquote>"
                                    )
                                )
                                asyncio.create_task(utils.delayed_delete(prog, 4))
                                return

                            _chat_replay_mode[chat_id] = True
                            song_info = active_sess.get("song_info")
                            title = song_info.get("title", "Current Track")
                            play_type = song_info.get("play_type", "audio")
                            local_file = song_info.get("file_path") or song_info.get("local_file")

                            prog = await event.respond(
                                utils.format_html_message(
                                    f"<blockquote><b>» 🔁 Replay Mode Enabled</b>\n\n"
                                    f"<b>📌 Looping :</b> <b>{title}</b>\n"
                                    f"⚡ <i>This {play_type} will play on loop continuously until <code>.end</code></i></blockquote>"
                                )
                            )
                            asyncio.create_task(utils.delayed_delete(prog, 5))

                            if local_file or song_info.get("query"):
                                await self.play_song(
                                    query=song_info.get("query", ""),
                                    play_type=play_type,
                                    chat_id=chat_id,
                                    local_file=local_file,
                                    title=title,
                                    duration=song_info.get("duration", 30)
                                )
                                prev_timer = _track_timer_tasks.pop(chat_id, None)
                                if prev_timer and not prev_timer.done() and prev_timer != asyncio.current_task():
                                    prev_timer.cancel()
                                dur = song_info.get("duration", 30) or 30
                                async def track_auto_timer():
                                    await asyncio.sleep(dur + 2)
                                    await play_next_in_queue(chat_id)
                                _track_timer_tasks[chat_id] = asyncio.create_task(track_auto_timer())
                            return

                        elif cmd in ("stop", "end"):
                            try:
                                await event.delete()
                            except Exception:
                                pass
                            from villain_ads_bot.handlers.player import _chat_queues, _active_chat_players, _track_timer_tasks, _chat_replay_mode, delete_now_playing_card
                            _chat_replay_mode.pop(chat_id, None)
                            
                            old_p = _active_chat_players.pop(chat_id, None)
                            companion_bots = old_p.get("companion_bots", []) if old_p else []
                            await delete_now_playing_card(chat_id, bot_obj=self)
                            prev_timer = _track_timer_tasks.pop(chat_id, None)
                            if prev_timer and not prev_timer.done() and prev_timer != asyncio.current_task():
                                prev_timer.cancel()

                            prog = await event.respond(
                                utils.format_html_message(
                                    "<blockquote><b>» ⏹️ Ending Song...</b></blockquote>"
                                )
                            )
                            for cb in companion_bots:
                                try:
                                    await cb.stop_song(chat_id, leave_vc=True)
                                except Exception:
                                    pass

                            await self.stop_song(chat_id, leave_vc=True)
                            asyncio.create_task(utils.delayed_delete(prog, 3))
                            return
                            
                        elif cmd == "mute":
                            try:
                                await event.delete()
                            except Exception:
                                pass
                            success, msg = await self.mute_mic(chat_id)
                            from villain_ads_bot.handlers.player import _active_chat_players
                            active_info = _active_chat_players.get(chat_id, {})
                            for cb in active_info.get("companion_bots", []):
                                try:
                                    await cb.mute_mic(chat_id)
                                except Exception:
                                    pass

                            prog = await event.respond(
                                utils.format_html_message(
                                    "<blockquote><b>» 🔇 Mic Muted</b></blockquote>"
                                ) if success else utils.format_html_message("<blockquote><b>» ❌ Failed To Mute</b></blockquote>")
                            )
                            asyncio.create_task(utils.delayed_delete(prog, 3))
                            return
                            
                        elif cmd == "unmute":
                            try:
                                await event.delete()
                            except Exception:
                                pass
                            success, msg = await self.unmute_mic(chat_id)
                            from villain_ads_bot.handlers.player import _active_chat_players
                            active_info = _active_chat_players.get(chat_id, {})
                            for cb in active_info.get("companion_bots", []):
                                try:
                                    await cb.unmute_mic(chat_id)
                                except Exception:
                                    pass

                            prog = await event.respond(
                                utils.format_html_message(
                                    "<blockquote><b>» 🔊 Mic Unmuted</b></blockquote>"
                                ) if success else utils.format_html_message("<blockquote><b>» ❌ Failed To Unmute</b></blockquote>")
                            )
                            asyncio.create_task(utils.delayed_delete(prog, 3))
                            return
                            
                        elif cmd in ("vc", "joinvc", "joinallvc", "allvc", "allgrpvc"):
                            try:
                                await event.delete()
                            except Exception:
                                pass
                            owner_uid = getattr(self, "owner_id", None) or event.sender_id
                            sub_arg = (query or "").strip().lower()

                            # If command is .joinallvc, .allvc, .allgrpvc OR (.joinvc all, .vc all)
                            if cmd in ("joinallvc", "allvc", "allgrpvc") or (sub_arg in ("all", "allgrp", "allgrps")):
                                prog = await event.respond(
                                    utils.format_html_message(
                                        "<blockquote><b>» ⏳ Scanning Active Voice Chats Across All Groups...</b>\n\n"
                                        "Connecting all userbots to active group VCs...</blockquote>"
                                    )
                                )
                                total_j, total_f, num_b = await join_all_userbots_to_active_vcs(owner_uid)
                                await prog.edit(
                                    utils.format_html_message(
                                        f"<blockquote><b>» 🎙️ All Group VCs Auto-Join Results</b>\n\n"
                                        f"<b>• Active Userbots :</b> <code>{num_b}</code>\n"
                                        f"<b>• Joined Voice Chats :</b> <b>{total_j} / {total_f}</b>\n\n"
                                        f"⚡ <i>Userbots are connected and listening in all active group voice chats.</i></blockquote>"
                                    )
                                )
                                asyncio.create_task(utils.delayed_delete(prog, 6))
                                return

                            # Otherwise: join THIS group's active voice chat (all userbots)
                            joined_cnt, total_b, err = await join_all_userbots_to_chat_vc(chat_id, owner_uid)
                            prog = await event.respond(
                                utils.format_html_message(
                                    f"<blockquote><b>» 🎙️ Connected To Voice Chat ({joined_cnt} Userbots)</b></blockquote>"
                                ) if joined_cnt > 0 else utils.format_html_message(f"<blockquote><b>» ❌ Failed To Join Vc:</b> <code>{err}</code></blockquote>")
                            )
                            asyncio.create_task(utils.delayed_delete(prog, 4))
                            return

                        elif cmd in ("leavevc", "vcleft", "leaveallvc"):
                            try:
                                await event.delete()
                            except Exception:
                                pass
                            owner_uid = getattr(self, "owner_id", None) or event.sender_id
                            sub_arg = (query or "").strip().lower()

                            if cmd == "leaveallvc" or sub_arg in ("all", "allgrp", "allgrps"):
                                total_left, num_b = await leave_all_userbots_from_all_vcs(owner_uid)
                                prog = await event.respond(
                                    utils.format_html_message(
                                        f"<blockquote><b>» 🔴 Left All Voice Chats Across All Userbots ({num_b} Userbots, {total_left} VCs Left)</b></blockquote>"
                                    )
                                )
                                asyncio.create_task(utils.delayed_delete(prog, 4))
                                return

                            # Otherwise: leave this group's VC across all userbots in this VC
                            from villain_ads_bot.services import userbot_manager
                            comp_bots = userbot_manager.get_running_userbots_in_vc(chat_id)
                            if self not in comp_bots:
                                comp_bots.append(self)
                            left_cnt = 0
                            for cb in comp_bots:
                                try:
                                    ok, _ = await cb.leave_voice_chat(chat_id)
                                    if ok:
                                        left_cnt += 1
                                except Exception:
                                    pass
                            prog = await event.respond(
                                utils.format_html_message(
                                    f"<blockquote><b>» 🔴 Left Voice Chat ({left_cnt} Userbots)</b></blockquote>"
                                ) if left_cnt > 0 else utils.format_html_message("<blockquote><b>» 🔴 Left Voice Chat</b></blockquote>")
                            )
                            asyncio.create_task(utils.delayed_delete(prog, 4))
                            return
                            
                        elif cmd in ("thumb", "thumbnail"):
                            prog = await event.reply(
                                utils.format_html_message(
                                    "<blockquote><b>» ⏳ Updating Settings</b>\n\nUpdating Thumbnail Configuration...</blockquote>"
                                )
                            )
                            current = database.get_thumbnail_setting(chat_id)
                            if query and query.lower() in ("on", "enable", "true"):
                                new_state = True
                            elif query and query.lower() in ("off", "disable", "false"):
                                new_state = False
                            else:
                                new_state = not current
                                
                            database.set_thumbnail_setting(chat_id, new_state)
                            status_text = "🟢 <b>Enabled</b>" if new_state else "🔴 <b>Disabled</b>"
                            mode_desc = "Artwork Thumbnail Banner Will Be Displayed." if new_state else "Clean Text-Only Mode Active (No Thumbnail)."
                            
                            await prog.edit(
                                utils.format_html_message(
                                    f"<blockquote><b>» 🖼️ Thumbnail Setting</b>\n\n"
                                    f"<b>• Status :</b> {status_text}\n"
                                    f"<b>• Display Mode :</b> <i>{mode_desc}</i></blockquote>"
                                )
                            )
                            return

                # Ignore outgoing messages to prevent self-reply loops
                if getattr(event, "out", False):
                    return

                # 2. Group / Channel message handling (Auto-Contact)
                if event.is_group or event.is_channel:
                    is_reply_to_us = False
                    if event.is_reply:
                        try:
                            reply_msg = await event.get_reply_message()
                            if reply_msg:
                                if self.me_id and reply_msg.sender_id == self.me_id:
                                    is_reply_to_us = True
                                elif hasattr(reply_msg, "from_id") and getattr(reply_msg.from_id, "user_id", None) == self.me_id:
                                    is_reply_to_us = True
                        except Exception:
                            pass

                    is_tagged = bool(getattr(event, "mentioned", False)) or is_reply_to_us

                    # Auto-Add Contact on Mention/Reply
                    if is_tagged and self.settings.get("auto_add_contact"):
                        sender = await event.get_sender()
                        if sender and not getattr(sender, "bot", False):
                            try:
                                from telethon.tl.functions.contacts import AddContactRequest
                                fname = sender.first_name or "Contact"
                                lname = sender.last_name or ""
                                await self.client(AddContactRequest(
                                    id=sender.id,
                                    first_name=fname,
                                    last_name=lname,
                                    phone="",
                                    add_phone_privacy_exception=True
                                ))
                                logger.info(f"Auto-added contact: {sender.id} ({fname} {lname}) on mention/reply in chat {event.chat_id}")
                            except Exception as add_err:
                                logger.warning(f"Failed to auto-add contact {sender.id}: {add_err}")

                # 3. Private message handling (Auto-Welcome: instant, non-blocking)
                just_welcomed = False
                current_settings = self.settings or {}

                if event.is_private and current_settings.get("auto_welcome"):
                    sender_id = getattr(event, "sender_id", None) or getattr(event, "chat_id", None)
                    if sender_id:
                        if not self.me_id and self.client:
                            try:
                                me = await self.client.get_me()
                                if me:
                                    self.me_id = me.id
                                    if me.username:
                                        self.username = me.username
                            except Exception:
                                pass

                        owner_uid = getattr(self, "owner_id", None)
                        is_self = bool(self.me_id and sender_id == self.me_id)
                        is_owner = bool(owner_uid and (str(sender_id) == str(owner_uid)))
                        is_service = bool(sender_id in (777000, 42777, 42444))

                        if not is_self and not is_owner and not is_service:
                            if not hasattr(self, "_welcomed_cache") or self._welcomed_cache is None:
                                self._welcomed_cache = set()

                            if sender_id not in self._welcomed_cache:
                                is_companion = False
                                if owner_uid:
                                    try:
                                        from villain_ads_bot.services import userbot_manager
                                        user_bots = userbot_manager.get_running_userbots_for_owner(owner_uid)
                                        for ub in user_bots:
                                            if getattr(ub, "me_id", None) and ub.me_id == sender_id:
                                                is_companion = True
                                                break
                                    except Exception:
                                        pass

                                sender = getattr(event, "sender", None)
                                if not sender:
                                    try:
                                        sender = await event.get_sender()
                                    except Exception:
                                        pass
                                is_bot = bool(getattr(sender, "bot", False)) if sender else False

                                if not is_bot and not is_companion:
                                    # Cache immediately to prevent duplicate runs from rapid message/sticker bursts
                                    self._welcomed_cache.add(sender_id)
                                    w_mode = current_settings.get("welcome_mode", "single")
                                    messages_to_send = utils.get_welcome_messages(current_settings)
                                    if messages_to_send:
                                        # In multiple mode: send all configured comma-separated messages sequentially (one after another)
                                        # In single mode: send only the single message
                                        welcome_to_send = messages_to_send if w_mode == "multiple" else [messages_to_send[0]]
                                        welcome_sent = False

                                        for idx, welcome_msg in enumerate(welcome_to_send):
                                            if not self.is_running:
                                                break

                                            processed_welcome = antispam.vary_message(
                                                welcome_msg, group_id=None, tag=False)
                                            processed_welcome = utils.normalize_text(processed_welcome)

                                            try:
                                                # Natural human typing delay between messages (1.2s - 2.5s)
                                                typing_delay = random.uniform(1.2, 2.5)
                                                try:
                                                    async with self.client.action(event.chat_id, 'typing'):
                                                        await asyncio.sleep(typing_delay)
                                                except Exception:
                                                    await asyncio.sleep(typing_delay)

                                                if not self.is_running:
                                                    break

                                                try:
                                                    await event.reply(processed_welcome, parse_mode='html')
                                                except Exception:
                                                    try:
                                                        await event.reply(processed_welcome, parse_mode=None)
                                                    except Exception:
                                                        await self.client.send_message(event.chat_id, processed_welcome, parse_mode='html')

                                                logger.info(f"Sent welcome message {idx+1}/{len(welcome_to_send)} ({w_mode} mode) to {sender_id} from userbot {self.session_id}")
                                                welcome_sent = True
                                                just_welcomed = True
                                            except ValueError as ve:
                                                if "could not find the input entity" in str(ve).lower():
                                                    logger.debug(f"Skipped welcome {idx+1} to {sender_id} (entity not cached): {ve}")
                                                else:
                                                    logger.warning(f"Could not send welcome message {idx+1} to {sender_id}: {ve}")
                                            except Exception as e:
                                                logger.warning(f"Could not send welcome message {idx+1} to {sender_id}: {e}")

                                        if welcome_sent:
                                            # Async DB record via thread executor so it never blocks message loop
                                            sid = self.session_id
                                            phone_num = getattr(self, "phone", None)
                                            def _persist_welcomed():
                                                try:
                                                    database.add_welcomed_user(sid, sender_id)
                                                    if phone_num:
                                                        database.add_welcomed_user(phone_num, sender_id)
                                                except Exception as db_err:
                                                    logger.debug(f"Failed to record welcomed_user: {db_err}")
                                            asyncio.get_running_loop().run_in_executor(None, _persist_welcomed)

                # 4. Auto-Reply / Auto-Chat (Strictly for Groups only, and ONLY real human users)
                is_reply_target = False

                # Ensure me_id and username are known
                if not self.me_id and self.client:
                    try:
                        me = await self.client.get_me()
                        if me:
                            self.me_id = me.id
                            if me.username:
                                self.username = me.username
                    except Exception:
                        pass

                auto_reply_enabled = bool(current_settings.get("auto_reply") or current_settings.get("tag_reply"))
                autochat_enabled = bool(current_settings.get("autochat_enabled", False))
                autochat_learn = bool(current_settings.get("autochat_learn", True))

                # Strictly Groups only (No DMs, No Broadcast Channels, No Channel Posts)
                is_strictly_group = bool(event.is_group and not getattr(event, "is_channel_post", False))
                is_outgoing = bool(getattr(event, "out", False))
                sender_id = getattr(event, "sender_id", None)

                # MongoDB Auto-Learn: learn natural (trigger -> reply) pairs from group replies
                if autochat_enabled and autochat_learn and is_strictly_group and not is_outgoing and event.is_reply and getattr(event, "raw_text", None):
                    if sender_id and sender_id > 0 and sender_id != self.me_id:
                        try:
                            from villain_ads_bot.services import autochat as _autochat
                            _rm = await event.get_reply_message()
                            if _rm and getattr(_rm, "raw_text", None):
                                _autochat.learn_pair(_rm.raw_text, event.raw_text)
                        except Exception:
                            pass

                if is_strictly_group and not is_outgoing and sender_id and (auto_reply_enabled or autochat_enabled):
                    # In Telegram: Real users have positive IDs (> 0). Channels/Anonymous Admins have negative IDs (< 0).
                    # 1087968824 is GroupAnonymousBot, 777000 is Telegram Notifications
                    if sender_id > 0 and sender_id != self.me_id and sender_id not in (1087968824, 777000):
                        # Filter out main management bot
                        main_bot_id = getattr(config, "BOT_ID", None)
                        is_main_bot = bool(main_bot_id and sender_id == main_bot_id)

                        # Filter out any companion userbots in the multi-slot fleet
                        is_companion_bot = False
                        try:
                            from villain_ads_bot.services import userbot_manager
                            owner_uid = getattr(self, "owner_id", None)
                            if owner_uid:
                                companion_userbots = userbot_manager.get_running_userbots_for_owner(owner_uid)
                                for ub in companion_userbots:
                                    if getattr(ub, "me_id", None) == sender_id:
                                        is_companion_bot = True
                                        break
                        except Exception:
                            pass

                        if not is_main_bot and not is_companion_bot:
                            # Check sender entity: Must be a real human user, NOT a bot!
                            sender = getattr(event, "sender", None)
                            if not sender:
                                try:
                                    sender = await event.get_sender()
                                except Exception:
                                    pass

                            from telethon.tl import types as tl_types
                            is_real_human = False
                            if sender and isinstance(sender, tl_types.User):
                                is_bot_user = bool(
                                    getattr(sender, "bot", False) or 
                                    getattr(sender, "deleted", False) or
                                    (getattr(sender, "username", None) or "").lower().endswith("bot")
                                )
                                if not is_bot_user:
                                    is_real_human = True
                            elif sender_id and sender is None:
                                try:
                                    resolved = await self.client.get_entity(sender_id)
                                    if isinstance(resolved, tl_types.User) and not getattr(resolved, "bot", False):
                                        if not (getattr(resolved, "username", None) or "").lower().endswith("bot"):
                                            is_real_human = True
                                except Exception:
                                    pass

                            if is_real_human:
                                is_reply_to_us = False
                                if event.is_reply:
                                    try:
                                        reply_msg = await event.get_reply_message()
                                        if reply_msg:
                                            if self.me_id and reply_msg.sender_id == self.me_id:
                                                is_reply_to_us = True
                                            elif hasattr(reply_msg, "from_id") and getattr(reply_msg.from_id, "user_id", None) == self.me_id:
                                                is_reply_to_us = True
                                    except Exception:
                                        pass

                                is_explicit_mention = False
                                raw_text_lower = (event.raw_text or "").lower()
                                if self.username:
                                    uname_l = self.username.lower()
                                    if re.search(rf"(?<![a-z0-9_])@{re.escape(uname_l)}(?![a-z0-9_])", raw_text_lower):
                                        is_explicit_mention = True
                                if self.me_id and f"tg://user?id={self.me_id}" in raw_text_lower:
                                    is_explicit_mention = True
                                if getattr(event, "entities", None):
                                    try:
                                        for ent in event.entities:
                                            if isinstance(ent, (tl_types.MessageEntityMentionName, tl_types.InputMessageEntityMentionName)):
                                                if getattr(ent, "user_id", None) == self.me_id:
                                                    is_explicit_mention = True
                                                    break
                                            elif isinstance(ent, tl_types.MessageEntityMention) and self.username and event.raw_text:
                                                ent_txt = event.raw_text[ent.offset:ent.offset + ent.length].lstrip("@").lower()
                                                if ent_txt == self.username.lower():
                                                    is_explicit_mention = True
                                                    break
                                    except Exception:
                                        pass

                                is_reply_target = is_explicit_mention or is_reply_to_us

                if is_reply_target and (auto_reply_enabled or autochat_enabled):
                    if not hasattr(self, "_auto_reply_lock") or self._auto_reply_lock is None:
                        self._auto_reply_lock = asyncio.Lock()

                    # Drop concurrent triggers immediately if already typing or sending a reply:
                    if self._auto_reply_lock.locked():
                        return

                    if not hasattr(self, "tag_user_cooldown") or self.tag_user_cooldown is None:
                        self.tag_user_cooldown = {}
                    if not hasattr(self, "tag_cooldown") or self.tag_cooldown is None:
                        self.tag_cooldown = {}

                    user_key = (event.chat_id, sender_id)

                    # Align auto-chat pacing with the user's configured interval (inter_group_delay):
                    configured_interval = float(current_settings.get("inter_group_delay", 30.0) or 30.0)
                    if configured_interval <= 0:
                        configured_interval = 30.0

                    # Safe base interval aligned to the user's set interval (minimum 30.0s so Telegram account ID never gets limited)
                    safe_interval = max(30.0, configured_interval)

                    # Cooldowns aligned with the userbot's set interval:
                    # 1. Global account cooldown: At least safe_interval between replies across all chats
                    # 2. Per-chat cooldown: At least safe_interval in this same chat
                    # 3. Per-user cooldown: The same user cannot spam auto-replies in less than 60s (or 2x interval)
                    global_gap = safe_interval
                    chat_cooldown = safe_interval
                    user_cooldown = max(60.0, safe_interval * 2.0)

                    if _is_write_forbidden(self.session_id, event.chat_id):
                        return

                    async with self._auto_reply_lock:
                        now = time.time()
                        last_user_time = self.tag_user_cooldown.get(user_key, 0)
                        last_chat_time = self.tag_cooldown.get(event.chat_id, 0)
                        last_global = getattr(self, "_last_reply_ts", 0.0)

                        if (now - last_user_time < user_cooldown) or (now - last_chat_time < chat_cooldown) or (now - last_global < global_gap):
                            return

                        # Set global timestamp forward during typing to prevent any overlap
                        self._last_reply_ts = now + 999.0

                        # Prune cooldown maps periodically to prevent memory bloat
                        if len(self.tag_user_cooldown) > 1000:
                            cutoff = now - 600
                            self.tag_user_cooldown = {k: ts for k, ts in self.tag_user_cooldown.items() if ts > cutoff}
                        if len(self.tag_cooldown) > 500:
                            cutoff = now - 600
                            self.tag_cooldown = {cid: ts for cid, ts in self.tag_cooldown.items() if ts > cutoff}

                        if auto_reply_enabled and current_settings.get("auto_reply_mode", "single") != "ai":
                            DEFAULT_REPLIES = [
                                "Hello! How can I help you? 😊",
                                "Hey there! Thanks for reaching out. Please leave a message! 💬",
                                "Hello, I am currently away, will get back to you soon. ✨"
                            ]

                            candidates = utils.get_auto_reply_messages(current_settings)
                            if not candidates:
                                candidates = DEFAULT_REPLIES

                            ar_mode = current_settings.get("auto_reply_mode", "single")
                            
                            # Separate reply depending upon mode (NEVER spam all messages together on a single tag!):
                            if ar_mode == "multiple" and len(candidates) > 1:
                                # In multiple mode: rotate round-robin across candidates so each tag gets a separate message!
                                if not hasattr(self, "_auto_reply_counter"):
                                    self._auto_reply_counter = 0
                                selected_reply = candidates[self._auto_reply_counter % len(candidates)]
                                self._auto_reply_counter = (self._auto_reply_counter + 1) % len(candidates)
                            else:
                                # In single mode: send the single configured auto-reply message
                                single_msg = current_settings.get("auto_reply_msg")
                                selected_reply = single_msg if single_msg else candidates[0]

                            processed_reply = antispam.vary_message(
                                selected_reply, group_id=event.chat_id, tag=False
                            )
                            processed_reply = utils.normalize_text(processed_reply)
                        else:
                            from villain_ads_bot.services import autochat as _autochat
                            db_reply = await _autochat.find_reply(getattr(event, "raw_text", "") or "")
                            if not db_reply:
                                self._last_reply_ts = time.time()
                                return
                            processed_reply = db_reply
                            ar_mode = "mongodb_autochat"

                        try:
                            # Natural human typing simulation (4.0 - 7.0s) so it feels authentic and avoids Telegram bot detection
                            typing_delay = random.uniform(4.0, 7.0)
                            try:
                                async with self.client.action(event.chat_id, 'typing'):
                                    await asyncio.sleep(typing_delay)
                            except Exception:
                                await asyncio.sleep(typing_delay)

                            if not self.is_running:
                                self._last_reply_ts = time.time()
                                logger.info(
                                    f"Auto-reply skipped in chat {event.chat_id} - "
                                    f"the userbot was stopped."
                                )
                                return
                            try:
                                await event.reply(processed_reply, parse_mode='html')
                            except Exception:
                                try:
                                    await event.reply(processed_reply, parse_mode=None)
                                except Exception:
                                    await self.client.send_message(event.chat_id, processed_reply, parse_mode='html')
                            
                            sent_now = time.time()
                            self.tag_user_cooldown[user_key] = sent_now
                            self.tag_cooldown[event.chat_id] = sent_now
                            self._last_reply_ts = sent_now
                            logger.info(f"Auto-replied ({ar_mode} mode, aligned interval {safe_interval}s) to sender {sender_id} in chat {event.chat_id} for userbot {self.session_id}")
                        except FloodWaitError as fwe:
                            wait_s = getattr(fwe, "seconds", 30) or 30
                            logger.warning(
                                f"Telegram FloodWait of {wait_s}s on auto-reply in chat {event.chat_id} "
                                f"for userbot {self.session_id}"
                            )
                            self._last_reply_ts = time.time() + wait_s + 10.0
                        except PeerFloodError:
                            logger.warning(
                                f"PeerFloodError on auto-reply in chat {event.chat_id} "
                                f"for userbot {self.session_id}. Backing off for 120s."
                            )
                            self._last_reply_ts = time.time() + 120.0
                        except Exception as reply_err:
                            self._last_reply_ts = time.time()
                            err_low = str(reply_err).lower()
                            if isinstance(reply_err, ChatWriteForbiddenError) or "you can't write in this chat" in err_low:
                                _mark_write_forbidden(self.session_id, event.chat_id)
                                logger.debug(f"Auto-reply skipped & cached read-only chat {event.chat_id} for {self.session_id}: {reply_err}")
                            else:
                                logger.warning(f"Could not send auto-reply in chat {event.chat_id}: {reply_err}")

    async def broadcast_round(self, progress_msg=None, delay: float = None,
                              force: bool = False) -> dict:
        """
        Sends ONE broadcast round to every group / channel of this userbot.

        * Flood waits are respected: the round continues automatically after
          the requested wait time.
        * The progress message is updated live with the amount of sent
          messages, the remaining ones and the estimated time left.
        * Returns the counters of the round.
        """
        import time as _time

        stats = {
            "total": 0, "sent": 0, "failed": 0, "skipped": 0,
            "flood_waits": 0, "wait_total": 0, "elapsed": 0,
        }
        # 1.3 - only one round per account at a time.
        if self._broadcast_lock.locked():
            logger.info(
                f"A broadcast round is already running for {self.session_id} - skipping."
            )
            stats["skipped"] = -1
            return stats
        try:
            await asyncio.wait_for(self._broadcast_lock.acquire(), timeout=2.0)
        except asyncio.TimeoutError:
            logger.info(f"Could not acquire the broadcast lock for {self.session_id}.")
            stats["skipped"] = -1
            return stats
        try:
            # Read the settings DIRECTLY from MongoDB. The cached document can
            # be up to 60 seconds old, so a message change was sometimes not
            # picked up at all.
            settings = self.settings
            try:
                fresh = database.get_session_fresh(self.session_id)
                if fresh and "settings" in fresh:
                    settings = fresh["settings"]
                    self.settings = fresh["settings"]
            except Exception:
                pass

            if delay is None:
                delay = utils.get_inter_group_delay(settings)

            messages = utils.get_broadcast_messages(settings)
            messages = [m for m in messages if m and str(m).strip()]
            if not messages:
                return stats
            force_refresh = (_time.time() - self.groups_cache_time > 60) or not self.groups_cache
            groups = await self.get_groups(force_refresh=force_refresh)
            stats["total"] = len(groups)
            if not groups:
                return stats

            # 3.1 The anti spam protection only WARNS - it never blocks a
            #     broadcast. The owner pays for the slots and decides
            #     himself how much to send.
            sess_for_budget = database.get_session(self.session_id) or {}
            stats["budget"] = antispam.budget_state(sess_for_budget)
            advice_text = antispam_guard.advice(sess_for_budget)
            if advice_text:
                stats["advice"] = advice_text
                logger.info(f"Broadcast advice for {self.session_id}: {advice_text}")
            stats["budget"] = antispam.budget_state(sess_for_budget)

            started = _time.time()
            for index, g in enumerate(groups, 1):
                if not self.is_running:
                    break
                # Only broadcast to groups, strictly skip broadcast channels
                if getattr(g.entity, "broadcast", False) or not getattr(g, "is_group", False):
                    continue
                if _is_write_forbidden(self.session_id, getattr(g, "id", None)):
                    stats["skipped"] += 1
                    continue
                # A manual broadcast (force) always runs, even when the
                # automatic broadcast is switched off.
                if not force and not self.settings.get("auto_spam") and progress_msg is None:
                    break

                # Dynamic refresh: pick up newly configured broadcast messages in real-time!
                try:
                    dyn_msgs = utils.get_broadcast_messages(self.settings)
                    dyn_msgs = [m for m in dyn_msgs if m and str(m).strip()]
                    if dyn_msgs:
                        messages = dyn_msgs
                except Exception:
                    pass

                current_msg = random.choice(messages)
                # Send the exact message configured by user.
                # Only apply spintax/tags/emoji if explicitly configured in settings.
                processed_msg = antispam.vary_message(
                    current_msg,
                    group_id=getattr(g, "id", None),
                    tag=bool(settings.get("unique_group_tag", False)),
                    emoji=bool(settings.get("rotate_emoji", False)),
                )
                processed_msg = utils.normalize_text(processed_msg)

                try:
                    try:
                        async for _ in self.client.iter_messages(g.input_entity, limit=2):
                            pass
                    except Exception:
                        pass

                    try:
                        async with self.client.action(g.input_entity, 'typing'):
                            await asyncio.sleep(random.uniform(1.5, 3.5))
                    except Exception:
                        pass

                    # The message is sent until it really goes through. A
                    # flood wait is waited out and the SAME group is retried
                    # (before it was silently dropped and never counted).
                    attempt = 0
                    while True:
                        attempt += 1
                        try:
                            await self.client.send_message(
                                g.input_entity, processed_msg, parse_mode='html')
                            break
                        except MessageEntityParsingError:
                            # A "<" or "&" in the text broke the HTML. Send it
                            # as plain text instead of losing the message.
                            logger.warning(
                                f"Broadcast message has invalid HTML for {self.session_id} "
                                f"- sending it as plain text."
                            )
                            await self.client.send_message(g.input_entity, processed_msg, parse_mode=None)
                            break
                        except (FloodWaitError, SlowModeWaitError) as wait_exc:
                            if attempt >= 3:
                                raise
                            wait_time = int(getattr(wait_exc, "seconds", 0) or 0)
                            if wait_time <= 0:
                                await asyncio.sleep(10)
                                continue
                            wait_time = min(wait_time + 5, 900)
                            stats["flood_waits"] += 1
                            stats["wait_total"] += wait_time
                            logger.info(
                                f"FloodWaitError on userbot {self.session_id}: waiting {wait_time}s "
                                f"({index}/{len(groups)} done) - retrying the same group."
                            )
                            if progress_msg is not None:
                                try:
                                    await progress_msg.edit(
                                        f"⏸️ <b>Flood Limit Hit</b>\n\n"
                                        f"✅ <b>Sent :</b> {stats['sent']} / {stats['total']}\n"
                                        f"⏳️ <b>Remaining :</b> {max(0, stats['total'] - index + 1)}\n"
                                        f"⏱️ <b>Waiting :</b> {wait_time}s\n\n"
                                        f"<i>The remaining groups are broadcast automatically afterwards.</i>",
                                        parse_mode="html"
                                    )
                                except Exception:
                                    pass
                            await asyncio.sleep(wait_time)
                    stats["sent"] += 1
                    # Count it (only informative - it never blocks anything).
                    try:
                        _sess = database.get_session(self.session_id)
                        if _sess:
                            _stats = antispam_guard.record(_sess)
                            _sess.setdefault("stats", {}).update(_stats)
                            database.save_session(_sess)
                    except Exception:
                        pass
                except PeerFloodError:
                    # The account is restricted - stop the round but keep the
                    # setting so the owner can decide.
                    logger.warning(
                        f"PeerFloodError on userbot {self.session_id}! Telegram restricted messaging."
                    )
                    self.settings["auto_spam"] = False
                    sess_data = database.get_session(self.session_id)
                    if sess_data:
                        sess_data.setdefault("settings", {})["auto_spam"] = False
                        sess_data["last_error"] = (
                            "Telegram restricted messaging (PeerFloodError). "
                            "Auto Broadcast paused to protect your account."
                        )
                        database.save_session(sess_data)
                    stats["skipped"] = len(groups) - index + 1
                    break
                except FloodWaitError as fwe:
                    # The inner retry loop already waited three times - count
                    # the group as failed instead of losing it silently.
                    wait_time = int(getattr(fwe, "seconds", 0) or 0)
                    logger.info(
                        f"FloodWaitError on userbot {self.session_id} for group {index}: "
                        f"giving up after 3 attempts (waited {wait_time}s)."
                    )
                    stats["failed"] += 1
                except SlowModeWaitError as smwe:
                    await asyncio.sleep(min(10, smwe.seconds))
                    stats["failed"] += 1
                except (UserBannedInChannelError, ChatWriteForbiddenError, ChannelPrivateError,
                        ChannelInvalidError, ChatIdInvalidError, UserNotParticipantError,
                        ValueError) as send_skip_err:
                    stats["failed"] += 1
                    if isinstance(send_skip_err, ChatWriteForbiddenError) or "you can't write in this chat" in str(send_skip_err).lower():
                        _mark_write_forbidden(self.session_id, getattr(g, "id", None))
                    # Do not retry a chat the account can never post in on
                    # every round - drop it from the cache.
                    try:
                        self.groups_cache = [
                            gg for gg in (self.groups_cache or [])
                            if getattr(gg, "id", None) != getattr(g, "id", None)
                        ]
                    except Exception:
                        pass
                except Exception as e:
                    err_class = e.__class__.__name__
                    if err_class in ("UserDeactivatedError", "AuthKeyUnregisteredError",
                                     "SessionRevokedError", "SessionExpiredError"):
                        logger.error(f"Broadcast failed with auth error: {e}. Cleaning up.")
                        await self._mark_unauthorized_and_cleanup()
                        break
                    stats["failed"] += 1
                    logger.debug(f"Failed to send broadcast message to group {g.id}: {e}")

                # Live progress
                if progress_msg is not None:
                    stats["elapsed"] = int(_time.time() - started)
                    remaining = max(0, stats["total"] - index)
                    eta = int(remaining * delay)
                    try:
                        await progress_msg.edit(
                            f"📢 <b>Broadcasting...</b> <code>({index}/{stats['total']})</code>\n\n"
                            f"✅ <b>Sent :</b> {stats['sent']}\n"
                            f"❌ <b>Failed :</b> {stats['failed']}\n"
                            f"⏳ <b>Remaining :</b> {remaining}\n"
                            f"⏱️ <b>Elapsed :</b> {stats['elapsed']}s"
                            + (f" | <b>~ETA :</b> {eta}s" if eta else "")
                            + (f"\n⏸️ <b>Flood waits :</b> {stats['flood_waits']}" if stats["flood_waits"] else ""),
                            parse_mode="html"
                        )
                    except Exception:
                        pass

                if index < stats["total"]:
                    await asyncio.sleep(delay)

            stats["elapsed"] = int(_time.time() - started)
        except Exception as e:
            logger.error(f"Error inside the broadcast round for {self.session_id}: {e}")
            utils.report_error(f"broadcast_round:{self.session_id}", e)

        # Persist the round statistics so the dashboard can show them.
        try:
            sess_data = database.get_session(self.session_id)
            if sess_data:
                # Only a round that really delivered something counts as a
                # broadcast - otherwise the counter was pure noise.
                if stats.get("sent", 0) > 0:
                    sess_data.setdefault("stats", {})["broadcast_count"] = (
                        sess_data["stats"].get("broadcast_count", 0) + 1
                    )
                sess_data["stats"]["last_broadcast"] = {
                    "total": stats["total"], "sent": stats["sent"],
                    "failed": stats["failed"], "elapsed": stats["elapsed"],
                    "flood_waits": stats["flood_waits"],
                    "at": time.time(),
                }
                database.save_session(sess_data)
        except Exception:
            pass
        finally:
            # Always release the broadcast lock.
            try:
                if self._broadcast_lock.locked():
                    self._broadcast_lock.release()
            except Exception:
                pass

        return stats

    async def autochat_loop(self):
        """
        Myra-compatible MongoDB Auto-Chatting loop: periodically sends a natural
        line from Word.WordDb round-robin across groups with humanized jitter.
        """
        from villain_ads_bot.services import autochat as _autochat
        while self.is_running:
            try:
                sess = database.get_session(self.session_id)
                st = (sess.get("settings") if sess else None) or self.settings or {}
                if not (st.get("autochat_enabled", False) and st.get("autochat_proactive", False)):
                    await asyncio.sleep(15)
                    continue

                interval = max(30, int(st.get("autochat_interval", 300) or 300))
                jittered = max(20.0, interval * random.uniform(0.65, 1.35))
                await asyncio.sleep(jittered)
                if not self.is_running:
                    break

                # Re-check after sleep in case user toggled it off
                sess = database.get_session(self.session_id)
                st = (sess.get("settings") if sess else None) or self.settings or {}
                if not (st.get("autochat_enabled", False) and st.get("autochat_proactive", False)):
                    continue

                groups = await self.get_groups()
                if not groups:
                    continue

                idx = self._autochat_cursor % len(groups)
                self._autochat_cursor = (self._autochat_cursor + 1) % len(groups)
                target_chat = groups[idx]
                line = await _autochat.random_line()
                if not line:
                    continue

                try:
                    async with self.client.action(target_chat, "typing"):
                        await asyncio.sleep(random.uniform(2.0, 4.0))
                except Exception:
                    await asyncio.sleep(2.0)

                if not self.is_running:
                    break
                await self.client.send_message(target_chat, line)
            except FloodWaitError as fwe:
                await asyncio.sleep(min(int(getattr(fwe, "seconds", 30) or 30) + 2, 180))
            except asyncio.CancelledError:
                break
            except Exception as ac_err:
                logger.debug(f"autochat_loop note ({self.session_id}): {ac_err}")
                await asyncio.sleep(20)

    async def broadcast_loop(self):
        """
        Periodically broadcasts the configured message to all group dialogs.
        Includes advanced anti-spam error handling and humanized delay timing.
        """
        while self.is_running:
            try:
                # Always read the freshest settings from MongoDB so changes made
                # from the dashboard apply immediately (even if the reload
                # bridge was not triggered).
                try:
                    fresh = database.get_session_fresh(self.session_id)
                    if not fresh and getattr(self, "phone", None):
                        fresh = database.get_session_fresh(self.phone)
                    if fresh and "settings" in fresh:
                        self.settings = fresh["settings"]
                        if fresh.get("phone"):
                            self.phone = fresh.get("phone")
                except Exception as sync_err:
                    logger.debug(f"Broadcast settings sync failed for {self.session_id}: {sync_err}")

                if self.settings.get("auto_spam"):
                    # One full round through every group / channel. Flood
                    # limits are handled inside broadcast_round().
                    await self.broadcast_round()
                    
                # Fetch broadcast interval from in-memory settings (default 300s)
                interval = utils.get_broadcast_interval(self.settings)
                    
                # Sleep with immediate wake support when auto_spam is enabled or settings reload
                if hasattr(self, "_wake_broadcast") and self._wake_broadcast is not None:
                    self._wake_broadcast.clear()
                    try:
                        await asyncio.wait_for(self._wake_broadcast.wait(), timeout=float(interval))
                    except asyncio.TimeoutError:
                        pass
                else:
                    for _ in range(max(1, interval)):
                        if not self.is_running:
                            break
                        await asyncio.sleep(1.0)

                
            except Exception as loop_e:
                logger.error(f"Critical error in broadcast loop for {self.session_id}: {loop_e}", exc_info=True)
                await asyncio.sleep(5)



async def join_all_userbots_to_active_vcs(owner_id: Optional[int] = None) -> tuple:
    """
    Finds all running userbots for the given owner (or all running userbots),
    scans active group VCs across each bot, and joins them concurrently.
    Returns (total_joined: int, total_found: int, bot_count: int).
    """
    from villain_ads_bot.services import userbot_manager
    running_bots = userbot_manager.get_running_userbots_for_owner(owner_id) if owner_id else []
    if not running_bots:
        running_bots = [b for b in userbot_manager._running_bots.values() if b and b.is_running]

    if not running_bots:
        return 0, 0, 0

    logger.info(f"[VC-ALL] Scanning active VCs across {len(running_bots)} userbot(s) concurrently...")
    results = await asyncio.gather(
        *[b.join_all_active_group_vcs() for b in running_bots],
        return_exceptions=True
    )

    total_joined = 0
    total_found = 0
    for r in results:
        if isinstance(r, tuple):
            total_joined += r[0]
            total_found += r[1]

    logger.info(
        f"[VC-ALL] Done: {total_joined}/{total_found} active VC(s) joined "
        f"across {len(running_bots)} userbot(s)"
    )
    return total_joined, total_found, len(running_bots)


async def leave_all_userbots_from_all_vcs(owner_id: Optional[int] = None) -> tuple:
    """
    Leaves all voice chats across all running userbots.
    Returns (total_left: int, bot_count: int).
    """
    from villain_ads_bot.services import userbot_manager
    running_bots = userbot_manager.get_running_userbots_for_owner(owner_id) if owner_id else []
    if not running_bots:
        running_bots = [b for b in userbot_manager._running_bots.values() if b and b.is_running]

    if not running_bots:
        return 0, 0

    results = await asyncio.gather(
        *[b.leave_all_voice_chats() for b in running_bots],
        return_exceptions=True
    )

    total_left = sum(r[0] for r in results if isinstance(r, tuple))
    return total_left, len(running_bots)


async def join_all_userbots_to_chat_vc(chat_id: Union[int, str], owner_id: Optional[int] = None) -> tuple:
    """
    Connects all running userbots for the owner to chat_id's voice chat.
    Returns (joined_count: int, total_bots: int, err_msg: str).
    """
    from villain_ads_bot.services import userbot_manager
    running_bots = userbot_manager.get_running_userbots_for_owner(owner_id) if owner_id else []
    if not running_bots:
        running_bots = [b for b in userbot_manager._running_bots.values() if b and b.is_running]

    if not running_bots:
        return 0, 0, "No active userbots running."

    logger.info(f"[VC-CHAT] Joining VC {chat_id} with {len(running_bots)} userbot(s) concurrently...")
    results = await asyncio.gather(
        *[b.join_voice_chat(str(chat_id)) for b in running_bots],
        return_exceptions=True
    )

    joined_count = sum(1 for r in results if isinstance(r, tuple) and r[0] is True)
    err = ""
    for r in results:
        if isinstance(r, tuple) and not r[0]:
            err = r[1]
            break

    logger.info(f"[VC-CHAT] VC {chat_id}: {joined_count}/{len(running_bots)} userbot(s) joined")
    return joined_count, len(running_bots), err
