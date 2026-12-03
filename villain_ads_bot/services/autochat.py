"""
MongoDB Auto-Chatting engine (Myra-compatible Word.WordDb shared brain).

Uses the exact same MongoDB database & collection (`Word.WordDb`) so any
existing Myra training data works out-of-the-box, and userbots can both
query and learn natural replies without blocking the asyncio event loop.
"""

import asyncio
import logging
import os
import random
import re
import time
from difflib import SequenceMatcher
from typing import Optional

from villain_ads_bot import config
from villain_ads_bot.data import database

logger = logging.getLogger(__name__)

_TOKEN_RE = re.compile(r"[a-z0-9\u0900-\u097F]{2,}")
_WS_RE = re.compile(r"\s+")
_PUNCT = ".,!?;:\"'`~-_/\\()[]{}"
_URL_RE = re.compile(r"(?:https?://|t\.me/|www\.)", re.IGNORECASE)

_ac_mongo_client = None

FALLBACK_LINES = (
    "hii sab log ✨",
    "kya chal raha hai yaha? 🥺",
    "koi hai online? 😅",
    "aaj mausam acha hai yaar 🌸",
    "bore ho rahi hoon, baat karo na 🙈",
    "hello ji, kaise ho sab? 💖",
    "chai peene ka mann kar raha hai 😌",
    "kuch acha batao yaar 😹",
)


def _get_word_collection():
    """Returns the PyMongo `Word.WordDb` collection (using AI_CHAT_MONGODB_URI or main MongoClient)."""
    global _ac_mongo_client
    custom_uri = (
        getattr(config, "AI_CHAT_MONGODB_URI", "")
        or os.getenv("AI_CHAT_MONGODB_URI")
        or os.getenv("AUTOCHAT_MONGO_URI")
        or os.getenv("MONGO_URL")
        or ""
    ).strip()
    if custom_uri:
        if _ac_mongo_client is None:
            try:
                from pymongo import MongoClient
                _ac_mongo_client = MongoClient(custom_uri, serverSelectionTimeoutMS=5000, maxPoolSize=10)
            except Exception as e:
                logger.warning(f"Failed connecting AI_CHAT_MONGODB_URI: {e}")
                _ac_mongo_client = None
        if _ac_mongo_client is not None:
            return _ac_mongo_client["Word"]["WordDb"]

    if database._mongo_client is not None:
        return database._mongo_client["Word"]["WordDb"]
    return None


def normalize_word(text: str, max_len: int = 200) -> str:
    if not text:
        return ""
    s = _WS_RE.sub(" ", str(text).strip().lower()).strip(_PUNCT)
    return s[:max_len]


def is_clean_text(text: str) -> bool:
    if not text:
        return False
    s = str(text).strip()
    if len(s) < 2 or len(s) > 250:
        return False
    if s.startswith("/"):
        return False
    if _URL_RE.search(s):
        return False
    return True


def _similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    a = normalize_word(a)
    b = normalize_word(b)
    if a == b:
        return 1.0
    if a in b or b in a:
        shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
        return min(1.0, 0.82 + 0.15 * (len(shorter) / max(len(longer), 1)))
    return SequenceMatcher(None, a, b).ratio()


def _random_line_sync() -> str:
    coll = _get_word_collection()
    candidates = []
    if coll is not None:
        try:
            docs = list(coll.aggregate([{"$sample": {"size": 16}}]))
            for doc in docs:
                if (doc.get("check") or "none") == "sticker":
                    continue
                txt = (doc.get("text") or "").strip()
                if 3 <= len(txt) <= 180 and is_clean_text(txt):
                    candidates.append(txt)
        except Exception as e:
            logger.debug(f"autochat random_line query note: {e}")

    if candidates:
        longish = [c for c in candidates if len(c) >= 8] or candidates
        line = random.choice(longish)
    else:
        line = random.choice(FALLBACK_LINES)
    return " ".join(line.split())[:140]


async def random_line() -> str:
    """Fetches a random clean line from MongoDB Word.WordDb (non-blocking)."""
    return await asyncio.to_thread(_random_line_sync)


def _find_reply_sync(trigger: str) -> Optional[str]:
    coll = _get_word_collection()
    norm = normalize_word(trigger)
    if not norm:
        return None
    if coll is None:
        return random.choice(FALLBACK_LINES)

    try:
        variants = list(dict.fromkeys([trigger.strip(), trigger.strip().lower(), norm]))
        exact_docs = list(coll.find({"word": {"$in": variants}, "check": {"$ne": "sticker"}}).limit(15))
        if exact_docs:
            clean_replies = [d.get("text", "").strip() for d in exact_docs if is_clean_text(d.get("text", ""))]
            if clean_replies:
                return random.choice(clean_replies)

        # Prefix / token regex fallback (bounded)
        tokens = _TOKEN_RE.findall(norm)[:4]
        if tokens:
            first_tok = re.escape(tokens[0])
            cand_docs = list(
                coll.find({"word": {"$regex": f"^{first_tok}", "$options": "i"}, "check": {"$ne": "sticker"}}).limit(25)
            )
            best_score = 0.0
            best_replies = []
            for d in cand_docs:
                w = d.get("word") or ""
                txt = (d.get("text") or "").strip()
                if not is_clean_text(txt):
                    continue
                sc = _similarity(norm, w)
                if sc > best_score:
                    best_score = sc
                    best_replies = [txt]
                elif sc == best_score and sc >= 0.55:
                    best_replies.append(txt)
            if best_score >= 0.55 and best_replies:
                return random.choice(best_replies)
    except Exception as e:
        logger.debug(f"autochat find_reply note: {e}")

    return _random_line_sync()


async def find_reply(trigger: str) -> Optional[str]:
    """Finds a matching or contextual reply from MongoDB Word.WordDb (non-blocking)."""
    return await asyncio.to_thread(_find_reply_sync, trigger)


def learn_pair(trigger: str, reply: str):
    """Learns a (trigger -> reply) pair into MongoDB Word.WordDb on the background writer."""
    if not is_clean_text(trigger) or not is_clean_text(reply):
        return
    norm = normalize_word(trigger)
    rep = " ".join(str(reply).strip().split())[:250]
    if not norm or not rep or norm == normalize_word(rep):
        return

    coll = _get_word_collection()
    if coll is None:
        return

    now = time.time()
    doc = {
        "word": norm,
        "text": rep,
        "check": "none",
        "trigger_raw": str(trigger).strip()[:200],
        "tokens": list(dict.fromkeys(_TOKEN_RE.findall(norm)))[:15],
        "source": "learned",
        "usage_count": 0,
        "created_at": now,
        "updated_at": now,
    }

    def _write():
        try:
            existing = coll.find_one({"word": norm, "text": rep}, {"_id": 1})
            if not existing:
                coll.insert_one(doc)
        except Exception as e:
            logger.debug(f"autochat learn_pair note: {e}")

    database._db_write_executor.submit(_write)


def _count_sync() -> int:
    coll = _get_word_collection()
    if coll is None:
        return 0
    try:
        return coll.estimated_document_count()
    except Exception:
        return 0


async def get_word_count() -> int:
    return await asyncio.to_thread(_count_sync)
