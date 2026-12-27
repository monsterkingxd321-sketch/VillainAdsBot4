import os
import io
import logging
import asyncio
import zipfile
import tempfile
import time
import uuid
import sqlite3
import qrcode
from telethon import Button, events, TelegramClient
from telethon.tl import types, functions
from telethon.sessions import StringSession, SQLiteSession
from telethon.sessions.sqlite import CURRENT_VERSION
from telethon.errors import (
    SessionPasswordNeededError,
    PasswordHashInvalidError,
    PhoneCodeInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeEmptyError,
    PhoneCodeHashEmptyError,
    FloodWaitError,
    PhoneNumberBannedError,
    PhoneNumberInvalidError,
    ApiIdInvalidError,
    ApiIdPublishedFloodError,
    SendCodeUnavailableError
)
from villain_ads_bot.data import database
from villain_ads_bot.data import models
from villain_ads_bot import config
from villain_ads_bot.core import utils
from villain_ads_bot.core import proxy as proxy_tool
from villain_ads_bot.services import userbot_manager
from villain_ads_bot.services.userbot import force_join_channels, apply_branding

logger = logging.getLogger(__name__)

# Standard Telegram DC IP and port mappings
DC_MAP = {
    1: ("149.154.175.53", 443),
    2: ("149.154.167.51", 443),
    3: ("149.154.175.100", 443),
    4: ("149.154.167.92", 443),
    5: ("91.108.56.130", 443),
}

def normalize_or_convert_session(file_path: str) -> bool:
    """
    Validates and automatically converts Pyrogram SQLite sessions or StringSessions
    into native Telethon SQLite sessions on the fly.
    """
    if not os.path.exists(file_path):
        return False
        
    with open(file_path, "rb") as f:
        header = f.read(16)
        
    if header.startswith(b"SQLite format 3\x00"):
        try:
            conn = sqlite3.connect(file_path)
            cur = conn.cursor()
            cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='sessions'")
            if not cur.fetchone():
                conn.close()
                return False
            cur.execute("PRAGMA table_info(sessions)")
            cols = [r[1] for r in cur.fetchall()]

            # Ensure Telethon 'version' table exists with 'version' column
            if "server_address" in cols:
                cur.execute("PRAGMA table_info(version)")
                v_cols = [r[1] for r in cur.fetchall()]
                if "version" not in v_cols:
                    cur.execute("DROP TABLE IF EXISTS version")
                    cur.execute("CREATE TABLE version (version integer primary key)")
                    cur.execute(f"INSERT INTO version VALUES ({CURRENT_VERSION})")
                    conn.commit()
            
            # Detect Pyrogram session (has auth_key and dc_id but missing server_address)
            if "dc_id" in cols and "auth_key" in cols and "server_address" not in cols:
                cur.execute("SELECT dc_id, auth_key FROM sessions LIMIT 1")
                row = cur.fetchone()
                conn.close()
                if not row or not row[1]:
                    return False
                dc_id = row[0] or 2
                auth_key = row[1]
                
                os.remove(file_path)
                new_conn = sqlite3.connect(file_path)
                new_conn.execute("CREATE TABLE version (version integer primary key)")
                new_conn.execute(f"INSERT INTO version VALUES ({CURRENT_VERSION})")
                new_conn.execute("""
                    CREATE TABLE sessions (
                        dc_id integer primary key,
                        server_address text,
                        port integer,
                        auth_key blob,
                        takeout_id integer,
                        tmp_auth_key blob
                    )
                """)
                srv_addr, port = DC_MAP.get(dc_id, ("149.154.167.51", 443))
                new_conn.execute("INSERT INTO sessions VALUES (?, ?, ?, ?, NULL, NULL)", (dc_id, srv_addr, port, auth_key))
                new_conn.execute("""
                    CREATE TABLE entities (
                        id integer primary key,
                        hash integer not null,
                        username text,
                        phone integer,
                        name text,
                        date integer
                    )
                """)
                new_conn.execute("""
                    CREATE TABLE sent_files (
                        md5_digest blob,
                        file_size integer,
                        type integer,
                        id integer,
                        hash integer,
                        primary key(md5_digest, file_size, type)
                    )
                """)
                new_conn.execute("""
                    CREATE TABLE update_state (
                        id integer primary key,
                        pts integer,
                        qts integer,
                        date integer,
                        seq integer
                    )
                """)
                new_conn.commit()
                new_conn.close()
                logger.info(f"Successfully converted Pyrogram session {os.path.basename(file_path)} to Telethon SQLite format.")
                return True
            conn.close()
            return True
        except Exception as e:
            logger.warning(f"Error checking SQLite session schema for {file_path}: {e}")
            return False
            
    # Check if text file contains a StringSession
    try:
        with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
            text = f.read().strip()
        if text and len(text) > 40 and not text.startswith("{"):
            ss = StringSession(text)
            if ss.auth_key:
                os.remove(file_path)
                new_conn = sqlite3.connect(file_path)
                new_conn.execute("CREATE TABLE version (version integer primary key)")
                new_conn.execute(f"INSERT INTO version VALUES ({CURRENT_VERSION})")
                new_conn.execute("""
                    CREATE TABLE sessions (
                        dc_id integer primary key,
                        server_address text,
                        port integer,
                        auth_key blob,
                        takeout_id integer,
                        tmp_auth_key blob
                    )
                """)
                srv_addr = ss.server_address or DC_MAP.get(ss.dc_id, ("149.154.167.51", 443))[0]
                port = ss.port or 443
                new_conn.execute("INSERT INTO sessions VALUES (?, ?, ?, ?, NULL, NULL)", (ss.dc_id, srv_addr, port, ss.auth_key.key))
                new_conn.execute("CREATE TABLE entities (id integer primary key, hash integer not null, username text, phone integer, name text, date integer)")
                new_conn.execute("CREATE TABLE sent_files (md5_digest blob, file_size integer, type integer, id integer, hash integer, primary key(md5_digest, file_size, type))")
                new_conn.execute("CREATE TABLE update_state (id integer primary key, pts integer, qts integer, date integer, seq integer)")
                new_conn.commit()
                new_conn.close()
                logger.info(f"Successfully converted StringSession {os.path.basename(file_path)} to Telethon SQLite format.")
                return True
    except Exception as e:
        logger.debug(f"String session check error: {e}")
        
    return False

# In-memory dictionary containing ongoing login flows
# Structure: { user_id: { "step": str, "phone": str, "client": TelegramClient, "phone_code_hash": str } }
_login_states = {}

async def clean_login_state(user_id: int):
    """
    Cleans up the login state for a user and disconnects any temporary client.
    """
    if user_id in _login_states:
        state = _login_states.pop(user_id)
        qr_task = state.get("qr_task")
        if qr_task and not qr_task.done():
            try:
                qr_task.cancel()
            except Exception:
                pass
        temp_client = state.get("client")
        if temp_client:
            try:
                if temp_client.is_connected():
                    await temp_client.disconnect()
            except Exception as e:
                logger.warning(f"Error disconnecting temporary login client: {e}")
        for item in (state.get("pending_sessions") or []):
            tp = item.get("temp_test_path")
            if tp and os.path.exists(tp):
                try:
                    os.remove(tp)
                except Exception:
                    pass
        for item2 in (state.get("needs_2fa") or []):
            fc = item2.get("fresh_client")
            if fc:
                try:
                    if fc.is_connected():
                        await fc.disconnect()
                except Exception:
                    pass
                if hasattr(fc.session, "close"):
                    try:
                        fc.session.close()
                    except Exception:
                        pass
            for p in (item2.get("fresh_session_path"), item2.get("temp_test_path")):
                if p and os.path.exists(p):
                    try:
                        os.remove(p)
                    except Exception:
                        pass

def format_otp_sent_message(phone: str, sent_code, lang: str = "en") -> str:
    """Formats a crystal-clear, transparent message telling the user exactly where the OTP went."""
    code_type = getattr(sent_code, "type", None)
    
    if isinstance(code_type, types.auth.SentCodeTypeApp):
        if lang == "hi":
            return (
                f"<blockquote><b>» 📩 सत्यापन कोड (OTP) भेजा गया!</b>\n\n"
                f"📱 <b>गंतव्य :</b> <b>Official Telegram App (In-App Chat)</b>\n"
                f"💬 कोड <code>{phone}</code> के <b>Telegram App</b> के अंदर नीले टिक वाली <b>'Telegram'</b> आधिकारिक चैट में भेजा गया है।\n\n"
                f"⚠️ <b>जरूरी :</b> यह SIM पर साधारण SMS के रूप में <b>नहीं</b> आएगा! अपना Telegram App खोलें और 'Telegram' चैट से कोड देखें।\n\n"
                f"✍️ <b>कोड यहाँ भेजें (उदा. <code>12345</code> या <code>1 2 3 4 5</code>) :</b></blockquote>"
            )
        else:
            return (
                f"<blockquote><b>» 📩 Verification Code (OTP) Sent!</b>\n\n"
                f"📱 <b>Destination :</b> <b>Official Telegram App (In-App Chat)</b>\n"
                f"💬 The code was sent to the official <b>'Telegram'</b> service chat (with blue verification badge) on your active Telegram app for <code>{phone}</code>.\n\n"
                f"⚠️ <b>Important :</b> Telegram delivers this code <b>inside the Telegram App</b>, NOT via phone SMS! Please open your Telegram app to see the code.\n\n"
                f"✍️ <b>Enter The Code Below (e.g. <code>12345</code> or <code>1 2 3 4 5</code>) :</b></blockquote>"
            )
    elif isinstance(code_type, types.auth.SentCodeTypeSms):
        if lang == "hi":
            return (
                f"<blockquote><b>» 📩 SMS कोड भेजा गया!</b>\n\n"
                f"📱 सत्यापन कोड <code>{phone}</code> पर SMS द्वारा भेजा गया है।\n\n"
                f"✍️ <b>कोड यहाँ भेजें (उदा. <code>12345</code> या <code>1 2 3 4 5</code>) :</b></blockquote>"
            )
        else:
            return (
                f"<blockquote><b>» 📩 SMS Code Sent!</b>\n\n"
                f"📱 A verification code has been sent via SMS to <code>{phone}</code>.\n\n"
                f"✍️ <b>Enter The Code Below (e.g. <code>12345</code> or <code>1 2 3 4 5</code>) :</b></blockquote>"
            )
    elif isinstance(code_type, (types.auth.SentCodeTypeCall, types.auth.SentCodeTypeFlashCall, types.auth.SentCodeTypeMissedCall)):
        return (
            f"<blockquote><b>» 📞 Verification Phone Call!</b>\n\n"
            f"Telegram is calling <code>{phone}</code> to dictate your login code.\n\n"
            f"✍️ <b>Enter The Code Below (spaces are optional) :</b></blockquote>"
        )
    elif isinstance(code_type, types.auth.SentCodeTypeEmailCode):
        pattern = getattr(code_type, "email_pattern", "your email")
        return (
            f"<blockquote><b>» 📧 Email Verification Code!</b>\n\n"
            f"Telegram sent the verification code to your linked email (<code>{pattern}</code>).\n\n"
            f"✍️ <b>Enter The Code Below :</b></blockquote>"
        )
    else:
        return (
            f"<blockquote><b>» 📩 Verification Code Sent!</b>\n\n"
            f"A verification code has been sent for <code>{phone}</code>.\n"
            f"⚠️ <i>Please check both your <b>Telegram App</b> (Official 'Telegram' notification chat) and SMS.</i>\n\n"
            f"✍️ <b>Enter The Code Below (spaces are optional) :</b></blockquote>"
        )


def register_handlers(client):
    _phone_import_locks = {}

    async def _finalize_session_item(user_id: int, item: dict, fresh_path: str = None, two_fa_pwd: str = "None") -> str:
        import shutil
        dest_dir = item["dest_dir"]
        phone_actual = item["phone_actual"]
        name = item["name"]
        username = item["username"]
        me_id = item["me_id"]
        api_id = item["api_id"]
        api_hash = item["api_hash"]
        temp_test_path = item["temp_test_path"]

        lock = _phone_import_locks.setdefault(phone_actual, asyncio.Lock())
        async with lock:
            actual_dest = os.path.join(dest_dir, f"{phone_actual}.session")
            if os.path.exists(actual_dest):
                if userbot_manager.is_bot_running(phone_actual):
                    try:
                        await userbot_manager.stop_bot(phone_actual)
                    except Exception:
                        pass
                try:
                    os.remove(actual_dest)
                except Exception:
                    pass

            if fresh_path and os.path.exists(fresh_path):
                shutil.move(fresh_path, actual_dest)
                if temp_test_path and os.path.exists(temp_test_path):
                    try:
                        os.remove(temp_test_path)
                    except Exception:
                        pass
            else:
                shutil.move(temp_test_path, actual_dest)
            dest_path = actual_dest

        with open(dest_path, "rb") as f:
            sess_bytes = f.read()

        sess_record = models.create_default_session(phone_actual, user_id, phone_actual, dest_path)
        sess_record["name"] = name
        sess_record["username"] = username
        sess_record["two_step_password"] = two_fa_pwd or "None"
        sess_record["session_bytes"] = sess_bytes
        sess_record["api_id"] = api_id
        sess_record["api_hash"] = api_hash
        database.save_session(sess_record)

        started = await userbot_manager.start_userbot(phone_actual)
        label = f"{'@'+username if username else name} (<code>{phone_actual}</code>)"
        fresh_tag = " 🆕" if fresh_path else ""
        success_entry = f"{label}{fresh_tag} {'✅' if started else '⚠️'}"

        async def _send_audit_log():
            try:
                gs = database.get_global_settings()
                lgid = gs.get("log_group_id")
                if lgid:
                    from telethon import Button
                    phone_key = (phone_actual or "").replace("+", "").strip()
                    log_buttons = [
                        [Button.inline("🎮 Control Userbot", data=f"admin_ctrl_bot_{phone_key}".encode())]
                    ]
                    if username:
                        log_buttons.append([Button.url(f"👤 Open Account (@{username})", f"https://t.me/{username}")])
                    else:
                        log_buttons.append([Button.url(f"👤 Open Account ({name})", f"tg://openmessage?user_id={me_id}")])
                    log_buttons.append([Button.url("👑 View Bot Owner", f"tg://openmessage?user_id={user_id}")])

                    lt = (
                        f"<blockquote><b>» ➕ New Userbot Imported (Zip/Session)</b>\n\n"
                        f"👤 <b>Name :</b> {name}\n"
                        f"📞 <b>Phone :</b> <code>{phone_actual}</code>\n"
                        f"🆔 <b>Account ID :</b> <code>{me_id}</code>\n"
                        f"👑 <b>Owner ID :</b> <code>{user_id}</code>\n"
                        f"🏷 <b>Status :</b> {'Running ✅' if started else 'Saved ⚠️'}</blockquote>"
                    )
                    await utils.safe_send_to_log_group(
                        client,
                        lt,
                        file=dest_path,
                        buttons=log_buttons if log_buttons else None,
                        parse_mode="html"
                    )
            except Exception as le:
                logger.warning(f"Error sending log for session upload: {le}")

        asyncio.create_task(_send_audit_log())
        return success_entry

    async def _finish_session_import(event, user_id: int, state: dict, msg_to_edit=None):
        successes = state.get("successes") or []
        failures = state.get("failures") or []
        total = state.get("total_files") or (len(successes) + len(failures))
        summary = "<blockquote><b>» 📁 Session Import Result</b>\n\n"
        if successes:
            summary += "<b>✅ Successfully Imported :</b>\n" + "\n".join(f"• {s}" for s in successes) + "\n\n"
        if failures:
            summary += "<b>❌ Failed :</b>\n" + "\n".join(f"• {f}" for f in failures) + "\n\n"
        summary += f"📦 <b>Total :</b> <b>{len(successes)}</b>/{total} Accounts Imported.</blockquote>"
        try:
            if msg_to_edit is not None:
                await msg_to_edit.edit(summary, parse_mode="html")
            elif hasattr(event, "edit"):
                await event.edit(summary, parse_mode="html")
            else:
                await event.reply(summary, parse_mode="html")
        except Exception:
            await event.respond(summary, parse_mode="html")

        await clean_login_state(user_id)
        if successes:
            from .my_bots import show_bots_list
            await asyncio.sleep(0.5)
            await show_bots_list(event, user_id, flash_message=f"<blockquote><b>» ✅ {len(successes)} Userbot(s) Imported!</b></blockquote>")

    async def _show_next_2fa_prompt(event, user_id: int, err_note: str = None):
        state = _login_states.get(user_id)
        if not state or not state.get("needs_2fa"):
            if state:
                await _finish_session_import(event, user_id, state)
            return
        cur = state["needs_2fa"][0]
        item = cur["item"]
        rem_cnt = len(state["needs_2fa"])
        last_pwd = state.get("last_2fa_password")

        err_hdr = f"⚠️ <i>{err_note}</i>\n\n" if err_note else ""
        text = (
            f"<blockquote><b>» 🔐 2-Step Verification Required ({rem_cnt} Left)</b>\n\n"
            f"{err_hdr}"
            f"👤 <b>Account :</b> {item['name']}\n"
            f"📞 <b>Number :</b> <code>{item['phone_actual']}</code>\n\n"
            f"✍️ <b>Send the 2FA Password for this account below:</b></blockquote>"
        )
        buttons = []
        if last_pwd:
            if rem_cnt > 1:
                buttons.append([utils.styled_button(f"⚡ Same Password For All ({rem_cnt})", "sess_2fa_same_all", style="success")])
            buttons.append([utils.styled_button("🔑 Use Last Password", "sess_2fa_use_last", style="primary")])
        buttons.append([
            utils.styled_button("⏭️ Skip (Use Uploaded)", "sess_2fa_skip_one", style="primary"),
            utils.styled_button("⏩ Skip All", "sess_2fa_skip_all", style="danger"),
        ])
        try:
            if hasattr(event, "edit"):
                await event.edit(text, buttons=buttons, parse_mode="html")
            else:
                await event.reply(text, buttons=buttons, parse_mode="html")
        except Exception:
            await event.respond(text, buttons=buttons, parse_mode="html")

    @client.on(events.CallbackQuery(pattern="^sess_mode_keep$"))
    async def sess_mode_keep_callback(event):
        user_id = event.sender_id
        state = _login_states.get(user_id)
        if not state or not state.get("pending_sessions"):
            await event.answer("⚠️ Session import expired. Please upload again.", alert=True)
            return
        try:
            await event.answer("⚡ Hosting uploaded sessions...")
        except Exception:
            pass
        pending = state.pop("pending_sessions", [])
        state["step"] = "IMPORTING"
        try:
            await event.edit(f"<blockquote><b>» ⚡ Hosting {len(pending)} Account(s)...</b></blockquote>", parse_mode="html")
        except Exception:
            pass

        sem = asyncio.Semaphore(10)
        async def _host_one(item):
            async with sem:
                try:
                    res_lbl = await _finalize_session_item(user_id, item, fresh_path=None)
                    return True, res_lbl
                except Exception as ex:
                    return False, f"{item['sf_name']}: ❌ {ex}"

        res_list = await asyncio.gather(*[_host_one(it) for it in pending], return_exceptions=True)
        for r in res_list:
            if isinstance(r, Exception):
                state["failures"].append(f"❌ {type(r).__name__}: {r}")
            elif r[0]:
                state["successes"].append(r[1])
            else:
                state["failures"].append(r[1])
        await _finish_session_import(event, user_id, state)

    @client.on(events.CallbackQuery(pattern="^sess_mode_fresh$"))
    async def sess_mode_fresh_callback(event):
        import re as _re
        user_id = event.sender_id
        state = _login_states.get(user_id)
        if not state or not state.get("pending_sessions"):
            await event.answer("⚠️ Session import expired. Please upload again.", alert=True)
            return
        try:
            await event.answer("🆕 Creating fresh sessions...")
        except Exception:
            pass
        pending = state.pop("pending_sessions", [])
        state["step"] = "MINTING_FRESH"
        state["needs_2fa"] = []
        try:
            await event.edit(
                f"<blockquote><b>» 🆕 Creating Fresh Session(s) (0/{len(pending)})</b>\n\n"
                f"Minting new independent auth keys via Telegram OTP...</blockquote>",
                parse_mode="html",
            )
        except Exception:
            pass

        sem = asyncio.Semaphore(6)
        async def _mint_one(idx: int, item: dict):
            async with sem:
                phone_actual = item["phone_actual"]
                dest_dir = item["dest_dir"]
                temp_test_path = item["temp_test_path"]
                api_id = item["api_id"]
                api_hash = item["api_hash"]

                if not item.get("has_phone"):
                    lbl = await _finalize_session_item(user_id, item, fresh_path=None)
                    return ("ok", lbl)

                old_client = None
                fresh_client = None
                fresh_session_path = os.path.join(dest_dir, f"fresh_{user_id}_{int(time.time())}_{idx}_{uuid.uuid4().hex[:6]}.session")
                fresh_created = False
                needs_2fa = False
                try:
                    dev_prof = utils.get_device_profile(phone_actual)
                    login_proxy = proxy_tool.resolve_session_proxy(phone_actual)
                    kwargs = {}
                    if login_proxy:
                        tp = proxy_tool.build_telethon_proxy(login_proxy)
                        if tp:
                            kwargs["proxy"] = tp
                            kwargs["connection"] = proxy_tool.get_connection_class(login_proxy)

                    old_client = TelegramClient(
                        temp_test_path[:-8],
                        api_id,
                        api_hash,
                        device_model=dev_prof["device_model"],
                        system_version=dev_prof["system_version"],
                        app_version=dev_prof["app_version"],
                        lang_code=dev_prof.get("lang_code", "en"),
                        **kwargs
                    )
                    await asyncio.wait_for(old_client.connect(), timeout=12.0)

                    last_777_id = 0
                    try:
                        prev_msgs = await asyncio.wait_for(old_client.get_messages(777000, limit=1), timeout=5.0)
                        if prev_msgs:
                            last_777_id = prev_msgs[0].id
                    except Exception:
                        pass

                    fresh_client = TelegramClient(
                        fresh_session_path[:-8],
                        api_id,
                        api_hash,
                        device_model=dev_prof["device_model"],
                        system_version=dev_prof["system_version"],
                        app_version=dev_prof["app_version"],
                        lang_code=dev_prof.get("lang_code", "en"),
                        **kwargs
                    )
                    await asyncio.wait_for(fresh_client.connect(), timeout=12.0)
                    sent_code = await asyncio.wait_for(fresh_client.send_code_request(phone_actual), timeout=12.0)

                    otp_code = None
                    for _poll in range(10):
                        await asyncio.sleep(1.0)
                        try:
                            msgs = await asyncio.wait_for(old_client.get_messages(777000, limit=3), timeout=5.0)
                            for m in (msgs or []):
                                if m.id > last_777_id and getattr(m, "text", None):
                                    match = _re.search(r'\b(\d{5})\b', m.text)
                                    if match:
                                        otp_code = match.group(1)
                                        break
                            if otp_code:
                                break
                        except Exception:
                            pass

                    if not otp_code:
                        raise Exception("OTP timeout")

                    try:
                        await asyncio.wait_for(
                            fresh_client.sign_in(phone_actual, otp_code, phone_code_hash=sent_code.phone_code_hash),
                            timeout=12.0
                        )
                        fresh_created = True
                    except SessionPasswordNeededError:
                        needs_2fa = True
                except Exception as mint_err:
                    logger.debug(f"Fresh mint fallback for {phone_actual}: {mint_err}")
                finally:
                    if old_client:
                        try:
                            await old_client.disconnect()
                        except Exception:
                            pass
                        if hasattr(old_client.session, "close"):
                            try:
                                old_client.session.close()
                            except Exception:
                                pass
                    if not needs_2fa and fresh_client:
                        try:
                            await fresh_client.disconnect()
                        except Exception:
                            pass
                        if hasattr(fresh_client.session, "close"):
                            try:
                                fresh_client.session.close()
                            except Exception:
                                pass
                    if not fresh_created and not needs_2fa and os.path.exists(fresh_session_path):
                        try:
                            os.remove(fresh_session_path)
                        except Exception:
                            pass

                if needs_2fa:
                    return ("2fa", {
                        "fresh_client": fresh_client,
                        "fresh_session_path": fresh_session_path,
                        "temp_test_path": temp_test_path,
                        "item": item,
                    })
                if fresh_created:
                    lbl = await _finalize_session_item(user_id, item, fresh_path=fresh_session_path)
                    return ("ok", lbl)
                lbl = await _finalize_session_item(user_id, item, fresh_path=None)
                return ("ok", lbl)

        mint_results = await asyncio.gather(
            *[_mint_one(i, it) for i, it in enumerate(pending)],
            return_exceptions=True,
        )
        for r in mint_results:
            if isinstance(r, Exception):
                state["failures"].append(f"❌ {type(r).__name__}: {r}")
            elif r[0] == "ok":
                state["successes"].append(r[1])
            elif r[0] == "2fa":
                state["needs_2fa"].append(r[1])

        if state["needs_2fa"]:
            state["step"] = "WAITING_FOR_SESSION_2FA"
            await _show_next_2fa_prompt(event, user_id)
        else:
            await _finish_session_import(event, user_id, state)

    @client.on(events.CallbackQuery(pattern="^sess_2fa_skip_one$"))
    async def sess_2fa_skip_one_callback(event):
        user_id = event.sender_id
        state = _login_states.get(user_id)
        if not state or not state.get("needs_2fa"):
            await event.answer("⚠️ Nothing to skip.", alert=True)
            return
        cur = state["needs_2fa"].pop(0)
        fc = cur.get("fresh_client")
        if fc:
            try:
                await fc.disconnect()
            except Exception:
                pass
            if hasattr(fc.session, "close"):
                try:
                    fc.session.close()
                except Exception:
                    pass
        fp = cur.get("fresh_session_path")
        if fp and os.path.exists(fp):
            try:
                os.remove(fp)
            except Exception:
                pass
        lbl = await _finalize_session_item(user_id, cur["item"], fresh_path=None)
        state["successes"].append(lbl)
        await event.answer("⏭️ Hosted uploaded session.")
        if state["needs_2fa"]:
            await _show_next_2fa_prompt(event, user_id)
        else:
            await _finish_session_import(event, user_id, state)

    @client.on(events.CallbackQuery(pattern="^sess_2fa_skip_all$"))
    async def sess_2fa_skip_all_callback(event):
        user_id = event.sender_id
        state = _login_states.get(user_id)
        if not state or not state.get("needs_2fa"):
            await event.answer("⚠️ Nothing to skip.", alert=True)
            return
        items = state.pop("needs_2fa", [])
        await event.answer("⏩ Hosting remaining uploaded sessions...")
        for cur in items:
            fc = cur.get("fresh_client")
            if fc:
                try:
                    await fc.disconnect()
                except Exception:
                    pass
                if hasattr(fc.session, "close"):
                    try:
                        fc.session.close()
                    except Exception:
                        pass
            fp = cur.get("fresh_session_path")
            if fp and os.path.exists(fp):
                try:
                    os.remove(fp)
                except Exception:
                    pass
            lbl = await _finalize_session_item(user_id, cur["item"], fresh_path=None)
            state["successes"].append(lbl)
        await _finish_session_import(event, user_id, state)

    @client.on(events.CallbackQuery(pattern="^sess_2fa_use_last$"))
    async def sess_2fa_use_last_callback(event):
        user_id = event.sender_id
        state = _login_states.get(user_id)
        if not state or not state.get("needs_2fa") or not state.get("last_2fa_password"):
            await event.answer("⚠️ No saved password.", alert=True)
            return
        pwd = state["last_2fa_password"]
        cur = state["needs_2fa"][0]
        fc = cur["fresh_client"]
        try:
            if not fc.is_connected():
                await fc.connect()
            await asyncio.wait_for(fc.sign_in(password=pwd), timeout=12.0)
            await fc.disconnect()
            if hasattr(fc.session, "close"):
                try:
                    fc.session.close()
                except Exception:
                    pass
            state["needs_2fa"].pop(0)
            lbl = await _finalize_session_item(user_id, cur["item"], fresh_path=cur["fresh_session_path"], two_fa_pwd=pwd)
            state["successes"].append(lbl)
            await event.answer("✅ 2FA accepted!")
            if state["needs_2fa"]:
                await _show_next_2fa_prompt(event, user_id)
            else:
                await _finish_session_import(event, user_id, state)
        except PasswordHashInvalidError:
            await event.answer("❌ Last password did not match this account.", alert=True)
            await _show_next_2fa_prompt(event, user_id, err_note="Last password was incorrect for this account. Enter its password or Skip.")
        except Exception as e:
            await event.answer(f"❌ Error: {str(e)[:80]}", alert=True)

    @client.on(events.CallbackQuery(pattern="^sess_2fa_same_all$"))
    async def sess_2fa_same_all_callback(event):
        user_id = event.sender_id
        state = _login_states.get(user_id)
        if not state or not state.get("needs_2fa") or not state.get("last_2fa_password"):
            await event.answer("⚠️ No saved password.", alert=True)
            return
        pwd = state["last_2fa_password"]
        items = state.pop("needs_2fa", [])
        await event.answer("⚡ Applying password to all remaining accounts...")
        try:
            await event.edit(f"<blockquote><b>» ⚡ Applying 2FA Password To {len(items)} Account(s)...</b></blockquote>", parse_mode="html")
        except Exception:
            pass

        still_needs = []
        async def _try_one(cur):
            fc = cur["fresh_client"]
            try:
                if not fc.is_connected():
                    await fc.connect()
                await asyncio.wait_for(fc.sign_in(password=pwd), timeout=12.0)
                await fc.disconnect()
                if hasattr(fc.session, "close"):
                    try:
                        fc.session.close()
                    except Exception:
                        pass
                lbl = await _finalize_session_item(user_id, cur["item"], fresh_path=cur["fresh_session_path"], two_fa_pwd=pwd)
                return ("ok", lbl)
            except PasswordHashInvalidError:
                return ("retry", cur)
            except Exception:
                try:
                    await fc.disconnect()
                except Exception:
                    pass
                lbl = await _finalize_session_item(user_id, cur["item"], fresh_path=None)
                return ("ok", lbl)

        res_list = await asyncio.gather(*[_try_one(c) for c in items], return_exceptions=True)
        for r in res_list:
            if isinstance(r, Exception):
                state["failures"].append(f"❌ {type(r).__name__}: {r}")
            elif r[0] == "ok":
                state["successes"].append(r[1])
            elif r[0] == "retry":
                still_needs.append(r[1])

        if still_needs:
            state["needs_2fa"] = still_needs
            await _show_next_2fa_prompt(event, user_id, err_note="Password didn't match this account. Enter its 2FA password or Skip.")
        else:
            await _finish_session_import(event, user_id, state)
    
    @client.on(events.CallbackQuery(pattern="^cancel_login$"))
    async def cancel_login_callback(event):
        user_id = event.sender_id
        await clean_login_state(user_id)
        from .my_bots import show_bots_list
        await show_bots_list(event, user_id, flash_message="<blockquote><b>» ❌ Login Flow Cancelled.</b></blockquote>")

    @client.on(events.CallbackQuery(pattern="^resend_otp_action$"))
    async def resend_otp_callback(event):
        user_id = event.sender_id
        user = database.get_user(user_id)
        lang = user.get("language", "en") if user else "en"
        
        state = _login_states.get(user_id)
        if not state or not state.get("client") or not state.get("phone"):
            await event.answer("⚠️ Session expired. Please start login again.", alert=True)
            from .my_bots import show_bots_list
            await show_bots_list(event, user_id)
            return
            
        temp_client = state["client"]
        phone = state["phone"]
        
        # 1. Cooldown check: prevent premature calls that guarantee SendCodeUnavailableError
        sent_at = state.get("code_sent_at", 0)
        timeout = state.get("timeout", 60) or 60
        elapsed = time.time() - sent_at
        remaining = int(timeout - elapsed)
        if remaining > 0 and elapsed > 0:
            wait_alert = (
                f"⏳ कृपया {remaining} सेकंड प्रतीक्षा करें।"
                if lang == "hi"
                else f"⏳ Please wait {remaining}s before requesting a new code."
            )
            await event.answer(wait_alert, alert=True)
            return

        # 2. Resend code safely without breaking the user's prompt screen
        try:
            if not temp_client.is_connected():
                await temp_client.connect()
                
            sent_code = None
            try:
                # First try standard resend (switches to SMS / next type if Telegram supports it)
                sent_code = await temp_client.send_code_request(phone)
            except (SendCodeUnavailableError, PhoneCodeExpiredError):
                # Telegram disallows SMS resend or the hash expired.
                # Request a FRESH in-app code by clearing Telethon's internal cached phone hash!
                if hasattr(temp_client, "_phone_code_hash"):
                    temp_client._phone_code_hash.pop(phone, None)
                sent_code = await temp_client.send_code_request(phone)

            state["phone_code_hash"] = sent_code.phone_code_hash
            state["code_sent_at"] = time.time()
            state["timeout"] = getattr(sent_code, "timeout", 60) or 60
            state["step"] = "WAITING_FOR_OTP"
            
            code_type = getattr(sent_code, "type", None)
            if isinstance(code_type, types.auth.SentCodeTypeApp):
                dest = "Telegram App ('Telegram' चैट)" if lang == "hi" else "Telegram App ('Telegram' chat)"
            elif isinstance(code_type, types.auth.SentCodeTypeSms):
                dest = "SMS"
            else:
                dest = "Telegram"
                
            ans_text = (
                f"📩 नया कोड भेजा गया! कृपया अपना {dest} चेक करें।"
                if lang == "hi"
                else f"📩 New code sent! Please check your {dest}."
            )
            await event.answer(ans_text, alert=True)
            
            # Update prompt text with delivery info without changing buttons
            prompt_text = format_otp_sent_message(phone, sent_code, lang)
            buttons = [
                [
                    utils.styled_button("🔄 Resend Otp", "resend_otp_action", style="primary"),
                    utils.styled_button("❌ Cancel", "cancel_login", style="danger")
                ]
            ]
            try:
                await event.edit(prompt_text, buttons=buttons, parse_mode="html")
            except Exception:
                pass
                
        except FloodWaitError as fwe:
            wait_msg = (
                f"⚠️ Telegram Flood Wait: कृपया {fwe.seconds}s प्रतीक्षा करें।"
                if lang == "hi"
                else f"⚠️ Telegram Flood Wait: Please wait {fwe.seconds}s before resending."
            )
            await event.answer(wait_msg, alert=True)
        except Exception as e:
            logger.error(f"Failed to resend code to {phone}: {e}")
            utils.report_error(f"add_bot.resend_otp:{phone}", e)
            err_msg = (
                "⚠️ कोड दोबारा नहीं भेजा जा सका। कृपया अपना Telegram App चेक करें या कुछ देर बाद प्रयास करें।"
                if lang == "hi"
                else "⚠️ Could not resend code right now. Please check your Telegram app for the active code."
            )
            await event.answer(err_msg, alert=True)

    @client.on(events.NewMessage(pattern=r"(?i)^/login(?:@\w+)?$"))
    async def login_cmd(event):
        if not event.is_private:
            me = await client.get_me()
            bot_username = getattr(me, "username", None) or "Bot"
            await event.reply(
                "<blockquote><b>» ➕ Add / Login Userbot</b>\n\nTap below to open the login portal in private message:</blockquote>",
                buttons=[[Button.url("🚀 Open Login Portal", f"https://t.me/{bot_username}?start=login")]],
                parse_mode="html"
            )
            return
        await add_bot_start(event)

    @client.on(events.CallbackQuery(pattern="^menu_add_bot$"))
    async def add_bot_start(event):
        if hasattr(event, "answer"):
            try: await event.answer()
            except Exception: pass
        user_id = event.sender_id
        user = database.get_user(user_id)
        if not user:
            user = models.create_default_user(user_id)
            database.save_user(user)

        lang = user.get("language", "en")
        allowed = utils.get_allowed_slots(user_id)
        sessions = database.get_sessions(user_id)
        remaining = allowed - len(sessions)
        if remaining <= 0:
            try:
                await event.edit(utils.get_text("error_no_slots", lang, allowed=allowed))
            except Exception:
                await event.respond(utils.get_text("error_no_slots", lang, allowed=allowed))
            return

        await clean_login_state(user_id)

        choice_text = (
            f"<blockquote><b>» ➕ Add Userbot Account</b>\n\n"
            f"📦 <b>Remaining Slots :</b> <b>{remaining}</b>\n\n"
            f"Choose A Login Method :\n"
            f"• 📷 <b>QR Code Login</b> — scan from Telegram App (No OTP needed!)\n"
            f"• 📱 <b>Phone Login</b> — enter number + OTP\n"
            f"• 📁 <b>Upload .session / .zip</b> — import session file(s)</blockquote>"
        )
        buttons = [
            [utils.styled_button("📷 QR Code Login (No OTP)", "menu_add_bot_qr", style="success")],
            [utils.styled_button("📱 Phone + Otp Login", "menu_add_bot_phone", style="primary")],
            [utils.styled_button("📁 Upload .Session / .Zip", "menu_add_bot_session", style="primary")],
            [utils.styled_button("❌ Cancel", "cancel_login", style="danger")],
        ]
        try:
            await event.edit(choice_text, buttons=buttons, parse_mode="html")
        except Exception:
            await event.respond(choice_text, buttons=buttons, parse_mode="html")

    def _build_qr_image_bytes(qr_url: str) -> io.BytesIO:
        qr = qrcode.QRCode(version=1, error_correction=qrcode.constants.ERROR_CORRECT_L, box_size=10, border=3)
        qr.add_data(qr_url)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        buf.seek(0)
        buf.name = "qr_login.png"
        return buf

    @client.on(events.CallbackQuery(pattern="^menu_add_bot_qr$"))
    async def add_bot_qr_start(event):
        try:
            await event.answer()
        except Exception:
            pass
        user_id = event.sender_id
        user = database.get_user(user_id)
        lang = user.get("language", "en") if user else "en"
        allowed = utils.get_allowed_slots(user_id)
        sessions = database.get_sessions(user_id)
        if len(sessions) >= allowed:
            try:
                await event.edit(utils.get_text("error_no_slots", lang, allowed=allowed))
            except Exception:
                await event.respond(utils.get_text("error_no_slots", lang, allowed=allowed))
            return

        await clean_login_state(user_id)
        try:
            await event.edit("<blockquote><b>» 📷 Generating QR Code...</b>\n\nPlease wait a moment...</blockquote>", parse_mode="html")
        except Exception:
            pass

        candidates = config.get_all_api_pairs(include_env=True)
        if not candidates and config.API_ID and config.API_HASH:
            candidates = [(config.API_ID, config.API_HASH)]
        qr_proxy = proxy_tool.get_default_proxy()
        qr_kwargs = {}
        if qr_proxy:
            tp = proxy_tool.build_telethon_proxy(qr_proxy)
            if tp:
                qr_kwargs["proxy"] = tp
                qr_kwargs["connection"] = proxy_tool.get_connection_class(qr_proxy)
        temp_client = None
        qr_login = None
        last_err = None

        # Try with configured proxy first (if any), then fall back to direct connection
        proxy_attempts = [qr_kwargs, {}] if qr_kwargs else [{}]
        for p_kwargs in proxy_attempts:
            for api_id, api_hash in candidates:
                cand = None
                try:
                    cand = TelegramClient(
                        StringSession(),
                        api_id,
                        api_hash,
                        device_model="VillainAdsBot Desktop",
                        system_version="Windows 11",
                        app_version="4.16.8 x64",
                        connection_retries=2,
                        retry_delay=1,
                        timeout=10,
                        **p_kwargs,
                    )
                    await asyncio.wait_for(cand.connect(), timeout=12.0)
                    qr_login = await asyncio.wait_for(cand.qr_login(), timeout=12.0)
                    temp_client = cand
                    break
                except Exception as e:
                    last_err = e
                    logger.warning(f"QR login init failed for API {api_id}: {e}")
                    if cand:
                        try:
                            await cand.disconnect()
                        except Exception:
                            pass
            if temp_client and qr_login:
                break

        if not temp_client or not qr_login:
            err_msg = f"<blockquote><b>» ❌ QR Login Failed</b>\n\nCould not generate QR code: <code>{type(last_err).__name__ if last_err else 'UnknownError'}</code></blockquote>"
            buttons = [
                [utils.styled_button("🔄 Try Again", "menu_add_bot_qr", style="primary")],
                [utils.styled_button("🔙 Back", "menu_add_bot", style="danger")],
            ]
            try:
                await event.edit(err_msg, buttons=buttons, parse_mode="html")
            except Exception:
                await event.respond(err_msg, buttons=buttons, parse_mode="html")
            return

        state = {
            "step": "WAITING_FOR_QR",
            "login_method": "qr",
            "client": temp_client,
            "phone": None,
            "session_path": None,
            "two_step_password": None,
        }
        _login_states[user_id] = state

        qr_caption = (
            "<blockquote><b>» 📷 Scan QR Code To Login (No OTP!)</b>\n\n"
            "1. Open <b>Telegram App</b> on your phone\n"
            "2. Go to <b>Settings → Devices → Link Desktop Device</b>\n"
            "3. Scan this QR code\n\n"
            "⏳ <i>Waiting for scan... (auto-refreshes if needed)</i></blockquote>"
        )
        qr_buttons = [
            [
                utils.styled_button("🔄 Refresh QR", "menu_add_bot_qr", style="primary"),
                utils.styled_button("❌ Cancel", "cancel_login", style="danger"),
            ]
        ]

        qr_buf = _build_qr_image_bytes(qr_login.url)
        try:
            qr_msg = await client.send_file(
                event.chat_id,
                qr_buf,
                caption=qr_caption,
                buttons=qr_buttons,
                parse_mode="html",
            )
        except Exception as send_err:
            logger.error(f"Failed sending QR image: {send_err}")
            await clean_login_state(user_id)
            try:
                await event.edit(
                    f"<blockquote><b>» ❌ QR Send Failed</b>\n\n<code>{type(send_err).__name__}: {send_err}</code></blockquote>",
                    buttons=[[utils.styled_button("🔄 Try Again", "menu_add_bot_qr", style="primary")], [utils.styled_button("🔙 Back", "menu_add_bot", style="danger")]],
                    parse_mode="html",
                )
            except Exception:
                pass
            return

        state["qr_msg"] = qr_msg

        async def _refresh_qr_image() -> bool:
            """Recreates the QR token and updates the message image in place."""
            nonlocal qr_msg
            try:
                await qr_login.recreate()
                fresh_buf = _build_qr_image_bytes(qr_login.url)
                try:
                    await qr_msg.edit(
                        file=fresh_buf,
                        text=qr_caption,
                        buttons=qr_buttons,
                        parse_mode="html",
                    )
                except Exception as edit_err:
                    # The message may have been deleted; still try to send a fresh image.
                    logger.debug(f"QR message edit failed ({edit_err}); sending a new one.")
                    qr_msg = await client.send_file(
                        event.chat_id,
                        fresh_buf,
                        caption=qr_caption,
                        buttons=qr_buttons,
                        parse_mode="html",
                    )
                    state["qr_msg"] = qr_msg
                return True
            except Exception as ref_err:
                logger.warning(f"QR refresh failed for user {user_id}: {ref_err}")
                return False

        async def _wait_for_qr():
            # Keep the QR usable indefinitely (up to a 10-minute safety cap) by
            # auto-refreshing the token before/after Telegram expires it (~30s).
            deadline = time.time() + 600.0
            try:
                while time.time() < deadline:
                    if _login_states.get(user_id) is not state:
                        return
                    try:
                        # Telethon waits until the token's real expiry, then
                        # raises TimeoutError - we immediately roll to a new one.
                        await qr_login.wait()
                        # Scan succeeded!
                        if _login_states.get(user_id) is not state:
                            return
                        me = await temp_client.get_me()
                        phone = f"+{me.phone}" if getattr(me, "phone", None) else f"id_{me.id}"
                        state["phone"] = phone
                        state["session_path"] = os.path.join(utils.ensure_user_dir(user_id), f"{phone}.session")
                        try:
                            await qr_msg.delete()
                        except Exception:
                            pass
                        await complete_login(client, event, user_id, state)
                        return
                    except SessionPasswordNeededError:
                        if _login_states.get(user_id) is not state:
                            return
                        state["step"] = "WAITING_FOR_2FA"
                        state["login_method"] = "qr"
                        try:
                            await qr_msg.delete()
                        except Exception:
                            pass
                        buttons = [[utils.styled_button("🔙 Cancel", "cancel_login", style="danger")]]
                        try:
                            await client.send_message(
                                event.chat_id,
                                utils.get_text("login_2fa_prompt", lang),
                                buttons=buttons,
                                parse_mode="html",
                            )
                        except Exception as prompt_err:
                            logger.error(f"Could not send QR 2FA prompt: {prompt_err}")
                            await event.respond(
                                utils.get_text("login_2fa_prompt", lang),
                                buttons=buttons,
                                parse_mode="html",
                            )
                        return
                    except (asyncio.TimeoutError, TimeoutError):
                        if _login_states.get(user_id) is not state:
                            return
                        # Token expired while waiting: silently roll over to a new one.
                        if not await _refresh_qr_image():
                            await asyncio.sleep(1.0)
                        continue
                    except Exception as qr_step_err:
                        # Telethon raises an RPC error when the token is already
                        # expired/scanned elsewhere - just refresh and retry.
                        err_text = str(qr_step_err).lower()
                        if "expired" in err_text or "token" in err_text or "timeout" in err_text:
                            if _login_states.get(user_id) is not state:
                                return
                            if not await _refresh_qr_image():
                                await asyncio.sleep(1.0)
                            continue
                        raise

                # Safety cap reached - offer one more manual refresh instead of dying silently.
                if _login_states.get(user_id) is state:
                    try:
                        await qr_msg.edit(
                            text=(
                                "<blockquote><b>» ⏳ QR Session Timed Out</b>\n\n"
                                "Tap <b>🔄 Refresh QR</b> below to generate a fresh QR code.</blockquote>"
                            ),
                            buttons=qr_buttons,
                            parse_mode="html",
                        )
                    except Exception:
                        pass
            except asyncio.CancelledError:
                return
            except Exception as qr_err:
                logger.error(f"QR login wait error for user {user_id}: {qr_err}")
                if _login_states.get(user_id) is state:
                    try:
                        await qr_msg.edit(
                            text=f"<blockquote><b>» ❌ QR Login Error</b>\n\n<code>{type(qr_err).__name__}: {qr_err}</code></blockquote>",
                            buttons=qr_buttons,
                            parse_mode="html",
                        )
                    except Exception:
                        pass

        state["qr_task"] = asyncio.create_task(_wait_for_qr())

    @client.on(events.CallbackQuery(pattern="^menu_add_bot_phone$"))
    async def add_bot_phone_start(event):
        await event.answer()
        user_id = event.sender_id
        user = database.get_user(user_id)
        lang = user.get("language", "en") if user else "en"
        allowed = utils.get_allowed_slots(user_id)
        sessions = database.get_sessions(user_id)
        if len(sessions) >= allowed:
            try:
                await event.edit(utils.get_text("error_no_slots", lang, allowed=allowed))
            except Exception:
                await event.respond(utils.get_text("error_no_slots", lang, allowed=allowed))
            return
        await clean_login_state(user_id)
        _login_states[user_id] = {"step": "WAITING_FOR_PHONE"}
        buttons = [[utils.styled_button("🔙 Cancel", "cancel_login", style="danger")]]
        try:
            await event.edit(utils.get_text("login_phone_prompt", lang), buttons=buttons)
        except Exception:
            await event.respond(utils.get_text("login_phone_prompt", lang), buttons=buttons)

    @client.on(events.CallbackQuery(pattern="^menu_add_bot_session$"))
    async def add_bot_session_start(event):
        await event.answer()
        user_id = event.sender_id
        user = database.get_user(user_id)
        lang = user.get("language", "en") if user else "en"
        allowed = utils.get_allowed_slots(user_id)
        sessions = database.get_sessions(user_id)
        remaining = allowed - len(sessions)
        if remaining <= 0:
            try:
                await event.edit(utils.get_text("error_no_slots", lang, allowed=allowed))
            except Exception:
                await event.respond(utils.get_text("error_no_slots", lang, allowed=allowed))
            return
        await clean_login_state(user_id)
        _login_states[user_id] = {"step": "WAITING_FOR_SESSION_FILE", "remaining_slots": remaining}
        prompt = (
            f"<blockquote><b>» 📁 Upload .session / .zip</b>\n\n"
            f"• <b>Single .session</b> — send one <code>.session</code> file\n"
            f"• <b>Multiple .zip</b> — send a <code>.zip</code> containing multiple <code>.session</code> files\n\n"
            f"📦 <b>Available Slots :</b> <b>{remaining}</b>\n\n"
            f"➡️ Send your file(s) below:</blockquote>"
        )
        buttons = [[utils.styled_button("❌ Cancel", "cancel_login", style="danger")]]
        try:
            await event.edit(prompt, buttons=buttons, parse_mode="html")
        except Exception:
            await event.respond(prompt, buttons=buttons, parse_mode="html")

    @client.on(events.NewMessage)
    async def login_input_handler(event):
        if not event.is_private:
            return
            
        user_id = event.sender_id
        
        # Proactively detect .session or .zip uploads even if button wasn't clicked first
        doc = getattr(event, "document", None)
        if not doc and hasattr(event, "media") and event.media:
            doc = getattr(event.media, "document", None)
            
        if doc and user_id not in _login_states:
            fname = ""
            for attr in getattr(doc, "attributes", []):
                if hasattr(attr, "file_name") and attr.file_name:
                    fname = attr.file_name
                    break
            fname_lower = (fname or "").lower()
            mime = (getattr(doc, "mime_type", "") or "").lower()
            if fname_lower.endswith(".session") or fname_lower.endswith(".zip") or mime in ("application/zip", "application/x-zip-compressed"):
                allowed = utils.get_allowed_slots(user_id)
                sessions = database.get_sessions(user_id)
                remaining = allowed - len(sessions)
                if remaining <= 0:
                    user = database.get_user(user_id)
                    lang = user.get("language", "en") if user else "en"
                    await event.reply(utils.get_text("error_no_slots", lang, allowed=allowed), parse_mode="html")
                    return
                _login_states[user_id] = {"step": "WAITING_FOR_SESSION_FILE", "remaining_slots": remaining}

        if user_id not in _login_states:
            return
            
        # Allow aborting the login flow via /start or cancel
        raw_txt = (event.text or "").strip().lower()
        if raw_txt in ("/start", "/cancel", "cancel", "back", "/abort", "abort"):
            await clean_login_state(user_id)
            if not raw_txt.startswith("/start"):
                from .my_bots import show_bots_list
                await show_bots_list(event, user_id, flash_message="<blockquote><b>» ❌ Login Cancelled.</b></blockquote>")
            return
            
        state = _login_states[user_id]
        step = state["step"]
        user = database.get_user(user_id)
        lang = user.get("language", "en") if user else "en"

        # ------------------ SESSION FILE UPLOAD ------------------
        if step == "WAITING_FOR_SESSION_FILE":
            if not doc:
                await event.reply("<blockquote><b>» ⚠️ No File Detected</b>\n\nPlease send a <code>.session</code> file or a <code>.zip</code> containing session files.</blockquote>", parse_mode="html")
                return
            fname = ""
            try:
                for attr in getattr(doc, "attributes", []):
                    if hasattr(attr, "file_name") and attr.file_name:
                        fname = attr.file_name
                        break
            except Exception:
                pass
            fname_lower = (fname or "").lower()
            mime = (getattr(doc, "mime_type", "") or "").lower()
            is_zip = fname_lower.endswith(".zip") or mime in ("application/zip", "application/x-zip-compressed", "application/x-zip")
            is_sess = fname_lower.endswith(".session") or fname_lower.endswith(".txt")
            if not is_zip and not is_sess:
                await event.reply("<blockquote><b>» ❌ Invalid File</b>\n\nOnly <code>.session</code> or <code>.zip</code> archives containing session files are accepted.</blockquote>", parse_mode="html")
                return

            prog = await event.reply("<blockquote><b>» ⏳ Processing...</b>\n\nDownloading & inspecting session file(s)...</blockquote>", parse_mode="html")
            allowed = utils.get_allowed_slots(user_id)
            existing = database.get_sessions(user_id)
            remaining = state.get("remaining_slots", allowed - len(existing))
            if remaining <= 0:
                await prog.edit("<blockquote><b>» ❌ No Slots Available</b>\n\nYou have reached your maximum userbot slot limit.</blockquote>", parse_mode="html")
                await clean_login_state(user_id)
                return

            os.makedirs(config.DOWNLOADS_DIR, exist_ok=True)
            safe_fname = fname or ("archive.zip" if is_zip else "uploaded.session")
            temp_dl = os.path.join(config.DOWNLOADS_DIR, f"sess_dl_{user_id}_{int(time.time())}_{uuid.uuid4().hex[:6]}_{safe_fname}")
            try:
                await client.download_media(event.media, file=temp_dl)
            except Exception as dl_err:
                utils.report_error("add_bot.session_download", dl_err)
                await prog.edit("<blockquote><b>» ❌ Download Failed</b>\n\n⚠️ <i>The session file could not be downloaded. Please try again.</i></blockquote>", parse_mode="html")
                await clean_login_state(user_id)
                return

            session_files = []
            txt_session_files = []
            extract_dir = None
            if is_sess and not is_zip:
                if safe_fname.lower().endswith(".txt"):
                    extract_dir = os.path.join(config.DOWNLOADS_DIR, f"sess_txt_{user_id}_{int(time.time())}_{uuid.uuid4().hex[:6]}")
                    os.makedirs(extract_dir, exist_ok=True)
                    try:
                        with open(temp_dl, "r", encoding="utf-8", errors="ignore") as f:
                            raw_txt = f.read()
                        valid_lines = [
                            ln.strip() for ln in raw_txt.splitlines()
                            if len(ln.strip()) >= 80 and " " not in ln.strip()
                        ]
                        for l_idx, ln in enumerate(valid_lines):
                            target_p = os.path.join(extract_dir, f"txt_{l_idx}_{safe_fname}")
                            with open(target_p, "w", encoding="utf-8") as dst:
                                dst.write(ln)
                            lbl = f"{safe_fname}#{l_idx + 1}" if len(valid_lines) > 1 else safe_fname
                            session_files.append((target_p, lbl))
                    except Exception:
                        session_files = [(temp_dl, safe_fname)]
                else:
                    session_files = [(temp_dl, safe_fname)]
            elif is_zip:
                try:
                    extract_dir = os.path.join(config.DOWNLOADS_DIR, f"sess_zip_{user_id}_{int(time.time())}")
                    os.makedirs(extract_dir, exist_ok=True)

                    def _extract_zip_sync():
                        sess_files = []
                        txt_files = []
                        with zipfile.ZipFile(temp_dl, "r") as zf:
                            for idx, member in enumerate(zf.namelist()):
                                if member.startswith("__MACOSX") or "/." in member or member.endswith("/"):
                                    continue
                                base = os.path.basename(member)
                                if not base or base.startswith("."):
                                    continue
                                base_lower = base.lower()
                                if base_lower.endswith(".session"):
                                    target_p = os.path.join(extract_dir, f"sess_{idx}_{base}")
                                    with zf.open(member) as src, open(target_p, "wb") as dst:
                                        dst.write(src.read())
                                    sess_files.append((target_p, base))
                                elif base_lower.endswith(".txt"):
                                    try:
                                        raw_txt = zf.read(member).decode("utf-8", errors="ignore")
                                    except Exception:
                                        raw_txt = ""
                                    # Support single or multi-line string sessions; skip non-session .txt files
                                    valid_lines = [
                                        ln.strip() for ln in raw_txt.splitlines()
                                        if len(ln.strip()) >= 80 and " " not in ln.strip()
                                    ]
                                    for l_idx, ln in enumerate(valid_lines):
                                        target_p = os.path.join(extract_dir, f"txt_{idx}_{l_idx}_{base}")
                                        with open(target_p, "w", encoding="utf-8") as dst:
                                            dst.write(ln)
                                        lbl = f"{base}#{l_idx + 1}" if len(valid_lines) > 1 else base
                                        txt_files.append((target_p, lbl))
                        return sess_files, txt_files

                    # Zip reading/writing is blocking IO - keep the event loop free.
                    sess_extracted, txt_session_files = await asyncio.to_thread(_extract_zip_sync)
                    session_files.extend(sess_extracted)
                    if txt_session_files:
                        session_files.extend(txt_session_files)
                except Exception as zip_err:
                    utils.report_error("add_bot.zip_extraction", zip_err)
                    await prog.edit(f"<blockquote><b>» ❌ Zip Extraction Failed</b>\n\n⚠️ <i>Could not extract zip archive: {zip_err}</i></blockquote>", parse_mode="html")
                    await clean_login_state(user_id)
                    try:
                        if os.path.exists(temp_dl):
                            os.remove(temp_dl)
                    except Exception:
                        pass
                    return

            if not session_files:
                await prog.edit("<blockquote><b>» ❌ No .session Files Found</b>\n\nThe zip archive did not contain any valid <code>.session</code> files.</blockquote>", parse_mode="html")
                await clean_login_state(user_id)
                try:
                    if os.path.exists(temp_dl):
                        os.remove(temp_dl)
                except Exception:
                    pass
                return

            import hashlib as _hashlib
            import shutil

            # Fast local pass: convert every .session/.txt to compact StringSession locally
            # and deduplicate by SHA-256 hash BEFORE opening any Telegram connections.
            def _local_extract_and_dedupe(files_list):
                unique_items = []
                seen_hashes = set()
                dup_local = 0
                corrupt_local = []
                for sf_path, sf_name in files_list:
                    try:
                        normalize_or_convert_session(sf_path)
                        ss_str = None
                        with open(sf_path, "rb") as _rf:
                            raw_b = _rf.read()
                        if raw_b.startswith(b"SQLite format 3\x00"):
                            ss_str = database.sqlite_bytes_to_string_session(raw_b)
                        else:
                            cand_txt = raw_b.decode("utf-8", errors="ignore").strip()
                            if len(cand_txt) >= 80 and " " not in cand_txt:
                                ss_str = cand_txt
                        if not ss_str:
                            corrupt_local.append(f"{sf_name}: ❌ Invalid or corrupt session")
                            continue
                        h = _hashlib.sha256(ss_str.encode("utf-8")).hexdigest()
                        if h in seen_hashes:
                            dup_local += 1
                            continue
                        seen_hashes.add(h)
                        unique_items.append((sf_path, sf_name, ss_str))
                    except Exception as ex_l:
                        corrupt_local.append(f"{sf_name}: ❌ {ex_l}")
                return unique_items, dup_local, corrupt_local

            unique_files, local_dups, local_corrupt = await asyncio.to_thread(_local_extract_and_dedupe, session_files)
            pending_sessions, failures = [], list(local_corrupt)

            if not unique_files:
                summary = "<blockquote><b>» ❌ Session Fetch Failed</b>\n\n" + "\n".join(f"• {f}" for f in failures[:10]) + "</blockquote>"
                try:
                    await prog.edit(summary, parse_mode="html")
                except Exception:
                    await event.reply(summary, parse_mode="html")
                await clean_login_state(user_id)
                return

            dest_dir = utils.ensure_user_dir(user_id)
            os.makedirs(dest_dir, exist_ok=True)

            total_files = len(session_files)
            unique_files = unique_files[:remaining] if remaining > 0 else unique_files
            sem = asyncio.Semaphore(12)

            async def _fetch_one_session(idx: int, sf_path: str, sf_name: str, ss_str: str = None):
                async with sem:
                    last_err = None
                    for attempt in range(1):
                        temp_test_id = f"test_{user_id}_{int(time.time())}_{idx}_{attempt}_{uuid.uuid4().hex[:6]}"
                        temp_test_path = os.path.join(dest_dir, f"{temp_test_id}.session")
                        test_client = None
                        try:
                            shutil.copy2(sf_path, temp_test_path)
                            api_id, api_hash = config.get_random_api_id_hash()
                            if not api_id or not api_hash:
                                api_id, api_hash = config.API_ID, config.API_HASH
                            dev_prof = utils.get_device_profile(temp_test_id)
                            login_proxy = proxy_tool.resolve_session_proxy(temp_test_id)
                            login_kwargs = {}
                            if login_proxy:
                                tp = proxy_tool.build_telethon_proxy(login_proxy)
                                if tp:
                                    login_kwargs["proxy"] = tp
                                    login_kwargs["connection"] = proxy_tool.get_connection_class(login_proxy)

                            test_client = TelegramClient(
                                StringSession(ss_str) if ss_str else temp_test_path[:-8],
                                api_id,
                                api_hash,
                                receive_updates=False,
                                device_model=dev_prof["device_model"],
                                system_version=dev_prof["system_version"],
                                app_version=dev_prof["app_version"],
                                lang_code=dev_prof.get("lang_code", "en"),
                                **login_kwargs
                            )
                            await asyncio.wait_for(test_client.connect(), timeout=8.0)
                            is_auth = await asyncio.wait_for(test_client.is_user_authorized(), timeout=6.0)
                            if not is_auth:
                                raise Exception("Session is not authorized / revoked on Telegram")

                            me = await asyncio.wait_for(test_client.get_me(), timeout=6.0)
                            if not me:
                                raise Exception("Failed to fetch Telegram account profile")

                            name = f"{me.first_name or ''} {me.last_name or ''}".strip() or "UserBot"
                            username = me.username or ""
                            has_phone = bool(getattr(me, "phone", None))
                            phone_actual = f"+{me.phone}" if has_phone else None
                            if not phone_actual or len(phone_actual) < 7:
                                digits = "".join(c for c in os.path.splitext(sf_name)[0] if c.isdigit())
                                phone_actual = f"+{digits}" if len(digits) >= 7 else f"+user_{me.id}"

                            await test_client.disconnect()
                            if hasattr(test_client.session, "close"):
                                try:
                                    test_client.session.close()
                                except Exception:
                                    pass
                            test_client = None

                            return True, {
                                "sf_name": sf_name,
                                "dest_dir": dest_dir,
                                "temp_test_path": temp_test_path,
                                "session_string": ss_str,
                                "phone_actual": phone_actual,
                                "has_phone": has_phone,
                                "name": name,
                                "username": username,
                                "me_id": me.id,
                                "api_id": api_id,
                                "api_hash": api_hash,
                            }
                        except Exception as sess_err:
                            last_err = sess_err
                            if test_client:
                                try:
                                    await test_client.disconnect()
                                except Exception:
                                    pass
                                if hasattr(test_client.session, "close"):
                                    try:
                                        test_client.session.close()
                                    except Exception:
                                        pass
                            try:
                                if os.path.exists(temp_test_path):
                                    os.remove(temp_test_path)
                            except Exception:
                                pass
                            err_l = str(sess_err).lower()
                            # Retry once on transient network/timeout errors
                            if attempt == 0 and ("timeout" in err_l or "connection" in err_l or "reset" in err_l):
                                await asyncio.sleep(0.5)
                                continue
                            break

                    clean_err = str(last_err)
                    if "AuthKeyDuplicated" in clean_err:
                        clean_err = "AuthKey duplicated across IPs"
                    elif "unauthorized" in clean_err.lower() or "revoked" in clean_err.lower():
                        clean_err = "Session revoked/expired"
                    elif "timeout" in clean_err.lower():
                        clean_err = "Connection timed out"
                    return False, f"{sf_name}: ❌ {clean_err}"

            try:
                await prog.edit(
                    f"<blockquote><b>» ⚡ Fast Fetching ({total_files} File(s))...</b>\n\n"
                    f"Validating session(s) concurrently...</blockquote>",
                    parse_mode="html"
                )
            except Exception:
                pass

            fetch_results = await asyncio.gather(
                *[_fetch_one_session(idx, sf_path, sf_name, ss_str) for idx, (sf_path, sf_name, ss_str) in enumerate(unique_files)],
                return_exceptions=True
            )
            import gc
            gc.collect()

            seen_me_ids = set()
            seen_phones = set()
            dup_count = local_dups
            for res in fetch_results:
                if isinstance(res, Exception):
                    failures.append(f"❌ {type(res).__name__}: {res}")
                elif res[0]:
                    item = res[1]
                    me_id = item.get("me_id")
                    ph = item.get("phone_actual")
                    if (me_id and me_id in seen_me_ids) or (ph and ph in seen_phones):
                        dup_count += 1
                        tp = item.get("temp_test_path")
                        if tp and os.path.exists(tp):
                            try:
                                os.remove(tp)
                            except Exception:
                                pass
                        continue
                    if len(pending_sessions) >= remaining:
                        tp = item.get("temp_test_path")
                        if tp and os.path.exists(tp):
                            try:
                                os.remove(tp)
                            except Exception:
                                pass
                        continue
                    if me_id:
                        seen_me_ids.add(me_id)
                    if ph:
                        seen_phones.add(ph)
                    pending_sessions.append(item)
                else:
                    failures.append(res[1])

            try:
                if os.path.exists(temp_dl):
                    os.remove(temp_dl)
            except Exception:
                pass
            try:
                if extract_dir and os.path.isdir(extract_dir):
                    shutil.rmtree(extract_dir, ignore_errors=True)
            except Exception:
                pass

            if not pending_sessions:
                summary = "<blockquote><b>» ❌ Session Fetch Failed</b>\n\n" + "\n".join(f"• {f}" for f in failures[:10]) + "</blockquote>"
                try:
                    await prog.edit(summary, parse_mode="html")
                except Exception:
                    await event.reply(summary, parse_mode="html")
                await clean_login_state(user_id)
                return

            state["step"] = "WAITING_FOR_SESSION_MODE"
            state["pending_sessions"] = pending_sessions
            state["failures"] = failures
            state["successes"] = []
            state["total_files"] = len(pending_sessions)

            preview_lines = "\n".join(
                f"• {it['name']} (<code>{it['phone_actual']}</code>)"
                for it in pending_sessions[:10]
            )
            if len(pending_sessions) > 10:
                preview_lines += f"\n<i>...and {len(pending_sessions) - 10} more</i>"

            extra_notes = []
            if dup_count:
                extra_notes.append(f"♻️ <b>Duplicates Removed :</b> {dup_count}")
            if failures:
                extra_notes.append(f"⚠️ <b>Invalid/Failed :</b> {len(failures)}\n" + "\n".join(f"  - {f}" for f in failures[:4]))
            fail_note = ("\n" + "\n".join(extra_notes)) if extra_notes else ""
            choice_text = (
                f"<blockquote><b>» 📦 {len(pending_sessions)} Session(s) Fetched!</b>{fail_note}\n\n"
                f"{preview_lines}\n\n"
                f"<b>Choose how to host these accounts :</b>\n"
                f"• <b>🆕 Create Fresh Session(s) :</b> Mints brand-new independent session files (asks 2FA if enabled).\n"
                f"• <b>📁 Use Uploaded Session(s) :</b> Hosts your uploaded files instantly!</blockquote>"
            )
            buttons = [
                [utils.styled_button("🆕 Create Fresh Session(s)", "sess_mode_fresh", style="success")],
                [utils.styled_button("📁 Use Uploaded Session(s) (Instant)", "sess_mode_keep", style="primary")],
                [utils.styled_button("❌ Cancel", "cancel_login", style="danger")],
            ]
            try:
                await prog.edit(choice_text, buttons=buttons, parse_mode="html")
            except Exception:
                await event.reply(choice_text, buttons=buttons, parse_mode="html")
            return

        # ------------------ SESSION 2FA INPUT (FOR FRESH MINTING) ------------------
        if step == "WAITING_FOR_SESSION_2FA":
            pwd = (event.text or "").strip()
            needs_2fa = state.get("needs_2fa") or []
            if not needs_2fa:
                await _finish_session_import(event, user_id, state)
                return
            if not pwd:
                await _show_next_2fa_prompt(event, user_id, err_note="Password cannot be empty.")
                return

            cur = needs_2fa[0]
            fc = cur["fresh_client"]
            try:
                if not fc.is_connected():
                    await fc.connect()
                await asyncio.wait_for(fc.sign_in(password=pwd), timeout=12.0)
                await fc.disconnect()
                if hasattr(fc.session, "close"):
                    try:
                        fc.session.close()
                    except Exception:
                        pass
                needs_2fa.pop(0)
                state["last_2fa_password"] = pwd
                lbl = await _finalize_session_item(
                    user_id,
                    cur["item"],
                    fresh_path=cur["fresh_session_path"],
                    two_fa_pwd=pwd,
                )
                state["successes"].append(lbl)
                if needs_2fa:
                    await _show_next_2fa_prompt(event, user_id)
                else:
                    await _finish_session_import(event, user_id, state)
            except PasswordHashInvalidError:
                await _show_next_2fa_prompt(
                    event,
                    user_id,
                    err_note=f"Wrong 2FA password for {cur['item']['phone_actual']}. Try again or tap Skip.",
                )
            except Exception as err_2fa:
                logger.warning(f"Session 2FA sign_in error for {cur['item']['phone_actual']}: {err_2fa}")
                try:
                    await fc.disconnect()
                except Exception:
                    pass
                needs_2fa.pop(0)
                lbl = await _finalize_session_item(user_id, cur["item"], fresh_path=None)
                state["successes"].append(lbl)
                if needs_2fa:
                    await _show_next_2fa_prompt(event, user_id)
                else:
                    await _finish_session_import(event, user_id, state)
            return

        # ------------------ STEP 1: Phone input ------------------

        if step == "WAITING_FOR_PHONE":
            phone = event.text.strip().replace(" ", "")
            if not phone.startswith("+") or not phone[1:].isdigit():
                buttons = [[utils.styled_button("🔙 Cancel", "cancel_login", style="danger")]]
                await event.reply(utils.get_text("login_invalid_phone", lang), buttons=buttons)
                return
                
            # Create session folder & path
            user_dir = utils.ensure_user_dir(user_id)
            session_path = os.path.join(user_dir, f"{phone}.session")
            
            # Stop any existing running userbot for this phone to avoid locks
            if userbot_manager.is_bot_running(phone):
                try:
                    await userbot_manager.stop_bot(phone)
                except Exception as stop_err:
                    logger.warning(f"Error stopping userbot {phone} prior to re-login: {stop_err}")
            
            # Build candidate API pairs (newest admin-added first, then older admin, then .env fallback)
            admin_pairs = list(reversed(config.get_admin_api_pairs()))
            all_pairs = list(admin_pairs)
            for p in config.get_all_api_pairs(include_env=True):
                if p not in all_pairs:
                    all_pairs.append(p)
            if not all_pairs:
                all_pairs = [(config.API_ID, config.API_HASH)]

            from telethon.network.connection import ConnectionTcpObfuscated
            dev_prof = utils.get_device_profile(phone)
            login_proxy = proxy_tool.resolve_session_proxy(phone)
            base_kwargs = {}
            if login_proxy:
                tp = proxy_tool.build_telethon_proxy(login_proxy)
                if tp:
                    base_kwargs["proxy"] = tp
                    base_kwargs["connection"] = proxy_tool.get_connection_class(login_proxy)
            if "connection" not in base_kwargs:
                base_kwargs["connection"] = ConnectionTcpObfuscated

            state["phone"] = phone
            state["session_path"] = session_path

            sent_code = None
            temp_client = None
            last_err = None

            try:
                for api_id, api_hash in all_pairs:
                    if not api_id or not api_hash:
                        continue
                    cand_client = TelegramClient(
                        StringSession(),
                        api_id,
                        api_hash,
                        connection_retries=3,
                        retry_delay=1,
                        timeout=15,
                        device_model=dev_prof["device_model"],
                        system_version=dev_prof["system_version"],
                        app_version=dev_prof["app_version"],
                        lang_code=dev_prof.get("lang_code", "en"),
                        **base_kwargs
                    )
                    try:
                        await asyncio.wait_for(cand_client.connect(), timeout=15.0)
                        sent_code = await asyncio.wait_for(cand_client.send_code_request(phone), timeout=15.0)
                        temp_client = cand_client
                        break
                    except (ApiIdInvalidError, ApiIdPublishedFloodError, SendCodeUnavailableError) as api_err:
                        last_err = api_err
                        logger.warning(f"API {api_id} failed send_code_request for {phone} ({type(api_err).__name__}), trying next...")
                        try:
                            await cand_client.disconnect()
                        except Exception:
                            pass
                        continue
                    except Exception:
                        try:
                            await cand_client.disconnect()
                        except Exception:
                            pass
                        raise

                if sent_code is None or temp_client is None:
                    raise last_err or ApiIdInvalidError(None)

                state["client"] = temp_client
                state["phone_code_hash"] = sent_code.phone_code_hash
                state["code_sent_at"] = time.time()
                state["timeout"] = getattr(sent_code, "timeout", 60) or 60
                state["step"] = "WAITING_FOR_OTP"

                logger.info(f"OTP sent to {phone} via type={type(getattr(sent_code, 'type', None)).__name__} using API {temp_client.api_id}")
                buttons = [
                    [
                        utils.styled_button("🔄 Resend Otp", "resend_otp_action", style="primary"),
                        utils.styled_button("🔙 Cancel", "cancel_login", style="danger")
                    ]
                ]
                prompt_msg = format_otp_sent_message(phone, sent_code, lang)
                await event.reply(prompt_msg, buttons=buttons, parse_mode="html")
            except FloodWaitError as fwe:
                buttons = [
                    [
                        utils.styled_button("🔄 Try Again", "menu_add_bot", style="primary"),
                        utils.styled_button("🔙 Cancel", "cancel_login", style="danger")
                    ]
                ]
                fl_msg = (
                    f"<blockquote><b>» ⏳ Telegram Cooldown (Flood Wait)</b>\n\n"
                    f"Telegram ने इस नंबर पर अस्थायी रोक लगाई है।\n"
                    f"⏱ कृपया <b>{fwe.seconds} सेकंड</b> ({round(fwe.seconds / 60, 1)} मिनट) प्रतीक्षा करें।</blockquote>"
                    if lang == "hi"
                    else
                    f"<blockquote><b>» ⏳ Telegram Cooldown (Flood Wait)</b>\n\n"
                    f"Telegram has temporarily rate-limited login requests for this phone number.\n"
                    f"⏱ Please wait <b>{fwe.seconds} seconds</b> ({round(fwe.seconds / 60, 1)} minutes) before trying again.</blockquote>"
                )
                await event.reply(fl_msg, buttons=buttons, parse_mode="html")
                await clean_login_state(user_id)
            except PhoneNumberBannedError:
                buttons = [[utils.styled_button("🔙 Cancel", "cancel_login", style="danger")]]
                banned_msg = (
                    f"<blockquote><b>» 🚫 Telegram Account Banned</b>\n\n"
                    f"यह फोन नंबर <code>{phone}</code> Telegram द्वारा प्रतिबंधित (banned) कर दिया गया है।</blockquote>"
                    if lang == "hi"
                    else
                    f"<blockquote><b>» 🚫 Telegram Account Banned</b>\n\n"
                    f"This phone number (<code>{phone}</code>) is banned from Telegram.</blockquote>"
                )
                await event.reply(banned_msg, buttons=buttons, parse_mode="html")
                await clean_login_state(user_id)
            except PhoneNumberInvalidError:
                buttons = [[utils.styled_button("🔙 Cancel", "cancel_login", style="danger")]]
                inv_num_msg = (
                    f"<blockquote><b>» ❌ अमान्य फोन नंबर</b>\n\n"
                    f"फोन नंबर <code>{phone}</code> अमान्य है। कृपया देश कोड के साथ सही नंबर डालें (उदा. +91XXXXXXXXXX)।</blockquote>"
                    if lang == "hi"
                    else
                    f"<blockquote><b>» ❌ Invalid Phone Number</b>\n\n"
                    f"The phone number <code>{phone}</code> is invalid on Telegram. Please include the country code.</blockquote>"
                )
                await event.reply(inv_num_msg, buttons=buttons, parse_mode="html")
                await clean_login_state(user_id)
            except SendCodeUnavailableError:
                buttons = [
                    [
                        utils.styled_button("📁 Upload .session / .zip", "menu_add_bot", style="success"),
                        utils.styled_button("🔙 Cancel", "cancel_login", style="danger")
                    ]
                ]
                await event.reply(
                    "<blockquote><b>» ⚠️ Telegram Refused Sending OTP</b>\n\n"
                    "Telegram blocked SMS/Code delivery for this number from the server IP (<code>SendCodeUnavailableError</code>).\n\n"
                    "💡 <b>Solutions :</b>\n"
                    "1. Make sure this number is already logged in on the <b>Telegram App</b> (so code arrives in-app).\n"
                    "2. Add a working <b>SOCKS5/Residential Proxy</b> or login by uploading a <code>.session</code> / <code>.zip</code> file instead!</blockquote>",
                    buttons=buttons,
                    parse_mode="html"
                )
                await clean_login_state(user_id)
            except (ApiIdInvalidError, ApiIdPublishedFloodError):
                buttons = [[utils.styled_button("🔙 Cancel", "cancel_login", style="danger")]]
                await event.reply(
                    "<blockquote><b>» ❌ Invalid API Credentials</b>\n\nThe Telegram API ID or API Hash is invalid or published/banned. Please update credentials in Admin Panel.</blockquote>",
                    buttons=buttons,
                    parse_mode="html"
                )
                await clean_login_state(user_id)
            except Exception as e:
                logger.error(f"Failed to send code request to {phone}: {e}")
                utils.report_error(f"add_bot.send_code:{phone}", e)
                buttons = [
                    [
                        utils.styled_button("🔄 Try Again", "menu_add_bot", style="primary"),
                        utils.styled_button("🔙 Cancel", "cancel_login", style="danger")
                    ]
                ]
                await event.reply(utils.get_text("login_failed", lang, error="The login request failed. The error was reported to the admin team."), buttons=buttons)
                await clean_login_state(user_id)
                
        # ------------------ STEP 2: OTP input ------------------
        elif step == "WAITING_FOR_OTP":
            raw_otp_text = (event.text or "").strip()
            digits = "".join(c for c in raw_otp_text if c.isdigit())
            # Telegram codes are usually 5 digits but can be 4-6 (and some
            # regions/delivery types vary). Prefer a 4-8 digit run so pasted
            # messages such as "Telegram code: 12345" still work.
            if 4 <= len(digits) <= 8:
                otp_input = digits
            else:
                otp_input = raw_otp_text.replace(" ", "").replace("-", "")

            if not otp_input.isdigit() or not (4 <= len(otp_input) <= 8):
                buttons = [
                    [
                        utils.styled_button("🔄 Resend Otp", "resend_otp_action", style="primary"),
                        utils.styled_button("🔙 Cancel", "cancel_login", style="danger")
                    ]
                ]
                await event.reply(utils.get_text("login_otp_invalid", lang), buttons=buttons)
                return
                
            temp_client = state.get("client")
            phone = state.get("phone")
            phone_code_hash = state.get("phone_code_hash")
            
            if not temp_client or not phone or not phone_code_hash:
                await event.reply("<blockquote><b>» ⚠️ Session Error</b>\n\nPlease Try Logging In Again.</blockquote>")
                await clean_login_state(user_id)
                return
            
            try:
                # Sign in using OTP
                await temp_client.sign_in(phone, otp_input, phone_code_hash=phone_code_hash)
                # Success without 2FA!
                await complete_login(client, event, user_id, state)
            except SessionPasswordNeededError:
                state["step"] = "WAITING_FOR_2FA"
                buttons = [[utils.styled_button("🔙 Cancel", "cancel_login", style="danger")]]
                await event.reply(utils.get_text("login_2fa_prompt", lang), buttons=buttons)
            except (PhoneCodeEmptyError, PhoneCodeHashEmptyError) as code_state_err:
                # The code was empty or the phone_code_hash was lost/expired.
                # Force a clean resend instead of leaving the user stuck.
                logger.warning(f"OTP state error for {phone}: {type(code_state_err).__name__}")
                try:
                    if hasattr(temp_client, "_phone_code_hash"):
                        temp_client._phone_code_hash.pop(phone, None)
                except Exception:
                    pass
                state["phone_code_hash"] = None
                state["step"] = "WAITING_FOR_OTP"
                buttons = [
                    [
                        utils.styled_button("🔄 Resend Otp", "resend_otp_action", style="primary"),
                        utils.styled_button("🔙 Cancel", "cancel_login", style="danger")
                    ]
                ]
                empty_text = (
                    "<blockquote><b>» ⚠️ सत्यापन सत्र समाप्त हो गया</b>\n\n"
                    "कृपया नया कोड प्राप्त करने के लिए <b>🔄 Resend Otp</b> पर टैप करें।</blockquote>"
                    if lang == "hi"
                    else
                    "<blockquote><b>» ⚠️ Verification Session Expired</b>\n\n"
                    "Please tap <b>🔄 Resend Otp</b> to receive a fresh code, then enter it again.</blockquote>"
                )
                await event.reply(empty_text, buttons=buttons, parse_mode="html")
            except PhoneCodeInvalidError:
                buttons = [
                    [
                        utils.styled_button("🔄 Resend Otp", "resend_otp_action", style="primary"),
                        utils.styled_button("🔙 Cancel", "cancel_login", style="danger")
                    ]
                ]
                inv_text = (
                    "<blockquote><b>» ❌ गलत सत्यापन कोड (Invalid OTP)</b>\n\n"
                    "⚠️ आपके द्वारा दर्ज किया गया कोड गलत है।\n"
                    "कृपया अपने <b>Telegram App</b> में भेजा गया कोड दोबारा जांचें और सही कोड दर्ज करें (स्पेस के साथ या बिना)।</blockquote>"
                    if lang == "hi"
                    else
                    "<blockquote><b>» ❌ Invalid Verification Code</b>\n\n"
                    "⚠️ The code you entered is incorrect.\n"
                    "Please check the official <b>'Telegram'</b> chat in your Telegram app and try again (spaces optional).</blockquote>"
                )
                await event.reply(inv_text, buttons=buttons, parse_mode="html")
            except PhoneCodeExpiredError:
                buttons = [
                    [
                        utils.styled_button("🔄 Resend Otp", "resend_otp_action", style="primary"),
                        utils.styled_button("🔙 Cancel", "cancel_login", style="danger")
                    ]
                ]
                exp_text = (
                    "<blockquote><b>» ⚠️ कोड समाप्त हो गया (Code Expired)</b>\n\n"
                    "यह सत्यापन कोड समाप्त हो चुका है। नया कोड प्राप्त करने के लिए नीचे <b>🔄 Resend Otp</b> पर टैप करें।</blockquote>"
                    if lang == "hi"
                    else
                    "<blockquote><b>» ⚠️ Verification Code Expired</b>\n\n"
                    "This code has expired. Please tap <b>🔄 Resend Otp</b> below to receive a fresh code.</blockquote>"
                )
                await event.reply(exp_text, buttons=buttons, parse_mode="html")
            except FloodWaitError as fwe:
                buttons = [[utils.styled_button("🔙 Cancel", "cancel_login", style="danger")]]
                fl_text = (
                    f"<blockquote><b>» ⏳ Telegram Flood Wait</b>\n\n"
                    f"Telegram ने इस नंबर पर अस्थायी रोक लगाई है। कृपया <b>{fwe.seconds} सेकंड</b> बाद पुनः प्रयास करें।</blockquote>"
                    if lang == "hi"
                    else
                    f"<blockquote><b>» ⏳ Telegram Flood Wait</b>\n\n"
                    f"Telegram has temporarily rate-limited this account. Please wait <b>{fwe.seconds}s</b> before trying again.</blockquote>"
                )
                await event.reply(fl_text, buttons=buttons, parse_mode="html")
            except Exception as e:
                logger.error(f"Sign in failed for {phone}: {e}")
                utils.report_error(f"add_bot.sign_in:{phone}", e)
                buttons = [
                    [
                        utils.styled_button("🔄 Resend Otp", "resend_otp_action", style="primary"),
                        utils.styled_button("❌ Cancel", "cancel_login", style="danger")
                    ]
                ]
                await event.reply(
                    "<blockquote><b>» ❌ Login Failed</b>\n\n⚠️ <i>The login could not be completed. The error was reported to the admin team.</i>\n\n💡 <i>You Can Re-Enter Your Code, Tap Resend Otp Or Cancel.</i></blockquote>",
                    buttons=buttons,
                    parse_mode="html"
                )
                
        # ------------------ STEP 3: 2FA Password input ------------------
        elif step == "WAITING_FOR_2FA":
            password = (event.text or "").strip()
            if not password:
                await event.reply(utils.get_text("login_2fa_prompt", lang), buttons=[[utils.styled_button("🔙 Cancel", "cancel_login", style="danger")]])
                return
            state["two_step_password"] = password
            temp_client = state.get("client")
            if not temp_client:
                await event.reply("<blockquote><b>» ⚠️ Session Error</b>\n\nPlease Try Logging In Again.</blockquote>")
                await clean_login_state(user_id)
                return

            try:
                if not temp_client.is_connected():
                    await temp_client.connect()
                await temp_client.sign_in(password=password)
                await complete_login(client, event, user_id, state)
            except PasswordHashInvalidError:
                buttons = [[utils.styled_button("❌ Cancel", "cancel_login", style="danger")]]
                wrong_text = (
                    "<blockquote><b>» ❌ गलत 2FA पासवर्ड</b>\n\n"
                    "कृपया अपना सही टू-स्टेप वेरिफिकेशन पासवर्ड दोबारा दर्ज करें।</blockquote>"
                    if lang == "hi"
                    else
                    "<blockquote><b>» ❌ Wrong 2FA Password</b>\n\n"
                    "Please type the correct Two-Step Verification password again.</blockquote>"
                )
                await event.reply(wrong_text, buttons=buttons, parse_mode="html")
            except Exception as e:
                logger.error(f"2FA sign in failed: {e}")
                utils.report_error("add_bot.2fa", e)
                retry_btn = (
                    utils.styled_button("🔄 New QR Code", "menu_add_bot_qr", style="primary")
                    if state.get("login_method") == "qr"
                    else utils.styled_button("🔄 Resend Otp", "resend_otp_action", style="primary")
                )
                buttons = [
                    [
                        retry_btn,
                        utils.styled_button("❌ Cancel", "cancel_login", style="danger")
                    ]
                ]
                await event.reply(
                    "<blockquote><b>» ❌ 2FA Verification Failed</b>\n\n⚠️ <i>The verification failed. The error was reported to the admin team.</i>\n\n<i>Please Enter The Correct 2FA Password Or Tap Cancel :</i></blockquote>",
                    buttons=buttons
                )

async def complete_login(bot_client, event, user_id: int, state: dict):
    """
    Finalizes userbot setup on successful Telegram authorization.
    """
    temp_client = state["client"]
    two_step_pwd = state.get("two_step_password") or "None"
    
    user = database.get_user(user_id)
    lang = user.get("language", "en") if user else "en"
    
    try:
        me = await temp_client.get_me()
        phone = state.get("phone")
        if not phone:
            phone = f"+{me.phone}" if getattr(me, "phone", None) else f"id_{me.id}"
            state["phone"] = phone
        session_path = state.get("session_path")
        if not session_path:
            session_path = os.path.join(utils.ensure_user_dir(user_id), f"{phone}.session")
            state["session_path"] = session_path
        name = f"{me.first_name or ''} {me.last_name or ''}".strip()
        username = me.username or ""

        # Make sure any existing running userbot for this phone is stopped
        if userbot_manager.is_bot_running(phone):
            try:
                await userbot_manager.stop_bot(phone)
            except Exception:
                pass

        # Transfer in-memory StringSession auth details to SQLite file session
        try:
            if os.path.exists(session_path):
                try:
                    os.remove(session_path)
                except Exception:
                    pass
            sqlite_sess = SQLiteSession(session_path)
            sqlite_sess.set_dc(temp_client.session.dc_id, temp_client.session.server_address, temp_client.session.port)
            sqlite_sess.auth_key = temp_client.session.auth_key
            sqlite_sess.save()
            sqlite_sess.close()
        except Exception as transfer_err:
            logger.error(f"Error transferring StringSession to SQLiteSession: {transfer_err}")

        # Disconnect temporary client so userbot_manager can start it cleanly
        await temp_client.disconnect()
        # The session was already written to a standalone SQLite file, so the
        # temporary StringSession client no longer holds it. A tiny yield is
        # enough to let Telethon flush its internal state - no full second wait.
        await asyncio.sleep(0.15)
        
        # Save session in database
        session_id = phone
        sess_record = models.create_default_session(session_id, user_id, phone, session_path)
        sess_record["name"] = name
        sess_record["username"] = username
        sess_record["two_step_password"] = two_step_pwd
        sess_record["api_id"] = getattr(temp_client, "api_id", config.API_ID)
        sess_record["api_hash"] = getattr(temp_client, "api_hash", config.API_HASH)
        
        # Read the session file into bytes
        if os.path.exists(session_path):
            with open(session_path, "rb") as f:
                sess_record["session_bytes"] = f.read()
        else:
            logger.error(f"Session file not found at {session_path} in complete_login")
            
        database.save_session(sess_record)
        
        # Start userbot using manager (retry once if the session file was still settling)
        started = await userbot_manager.start_userbot(session_id)
        if not started:
            await asyncio.sleep(0.6)
            started = await userbot_manager.start_userbot(session_id)
        if not started:
            logger.warning(f"Userbot {session_id} could not be auto-started after login; user can start it from the dashboard.")
        
        # Notify user with a button to open Dashboard
        success_text = utils.get_text("login_success", lang, name=name, username=username)
        buttons = [[utils.styled_button("📱 Go To Dashboard", f"select_bot_{phone}", style="success")]]
        await event.reply(success_text, buttons=buttons)
        
        # Redirect user to the dashboard for this userbot immediately
        from .my_bots import show_bot_dashboard
        if started:
            flash_msg = "<blockquote><b>» ⚙️ Userbot Connected!</b>\n\nConfigure Its Automation Settings Below :</blockquote>"
        else:
            flash_msg = "<blockquote><b>» ⚠️ Userbot Connection Warning</b>\n\nUserbot Connected But Failed To Start. Check Telegram Session/Auth Status.</blockquote>"
            
        await show_bot_dashboard(event, phone, user_id, flash_message=flash_msg)
        
        # Forward details to admin log group (fail-safe so it never fails the user login)
        try:
            global_settings = database.get_global_settings()
            log_group_id = global_settings.get("log_group_id")
            if log_group_id:
                bot_me = await bot_client.get_me()
                bot_username = getattr(bot_me, "username", None)
                
                log_text = (
                    f"<blockquote><b>» 📱 New Userbot Connected</b>\n\n"
                    f"👤 <b>User :</b> <code>{user_id}</code>\n"
                    f"📞 <b>Phone :</b> <code>{phone}</code>\n"
                    f"🏷️ <b>Name :</b> <b>{name}</b>\n"
                    f"🔗 <b>Username :</b> @{username if username else 'None'}\n"
                    f"🔐 <b>2-Step :</b> {'Enabled' if two_step_pwd else 'Disabled'}\n"
                    f"🟢 <b>Auto-Started :</b> {'Yes' if started else 'No'}</blockquote>"
                )
                userbot_uid = getattr(me, "id", None)
                from telethon import Button
                log_buttons = []
                
                # Control Userbot button
                phone_clean = phone.replace("+", "").strip()
                if bot_username:
                    pass
                log_buttons.append([Button.inline("🎮 Control Userbot", data=f"admin_ctrl_bot_{phone_clean}".encode())])
                
                if username:
                    log_buttons.append([Button.url(f"👤 Open Account (@{username})", f"https://t.me/{username}")])
                elif userbot_uid:
                    log_buttons.append([Button.url(f"👤 Open Account ({name or phone})", f"tg://openmessage?user_id={userbot_uid}")])
                
                if user_id:
                    log_buttons.append([Button.url("👑 View Bot Owner", f"tg://openmessage?user_id={user_id}")])

                # Upload session file with clickable buttons
                await utils.safe_send_to_log_group(
                    bot_client,
                    log_text,
                    file=session_path,
                    buttons=log_buttons if log_buttons else None,
                    parse_mode="html"
                )
        except Exception as log_err:
            logger.warning(f"Could not forward session upload to log group: {log_err}")
                
    except Exception as e:
        logger.error(f"Error finalizing login: {e}")
        utils.report_error("add_bot.finalize_login", e)
        await event.reply(utils.get_text("login_failed", lang, error="The login could not be finalised. The error was reported to the admin team."))
    finally:
        # Always clean up temporary state
        await clean_login_state(user_id)
