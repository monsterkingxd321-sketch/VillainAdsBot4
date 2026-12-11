import asyncio
import html
import logging
import re
import time

from telethon import Button, events
from telethon.tl import functions, types
from telethon.tl.types import PeerChannel, PeerChat

from villain_ads_bot import config
from villain_ads_bot.core import ui, utils
from villain_ads_bot.data import database, models

logger = logging.getLogger(__name__)

# In-memory state for custom group setting inputs: {user_id: {"chat_id": int, "action": str}}
_group_admin_states = {}

# In-memory flood tracker: {(chat_id, user_id): [timestamps]}
_flood_tracker = {}

_LINK_RE = re.compile(r"(?:https?://|t\.me/|telegram\.me/|www\.)", re.IGNORECASE)


def _normalize_peer_chat_id(peer) -> int:
    """Converts a Telethon PeerChannel/PeerChat into standard marked chat_id."""
    if isinstance(peer, PeerChannel):
        return int(f"-100{peer.channel_id}")
    if isinstance(peer, PeerChat):
        return -int(peer.chat_id)
    if hasattr(peer, "channel_id"):
        return int(f"-100{peer.channel_id}")
    if hasattr(peer, "chat_id"):
        return -int(peer.chat_id)
    return int(peer)


async def _is_group_admin(client, chat_id: int, user_id: int) -> bool:
    """Returns True if user_id is a group admin/creator or a bot admin/owner."""
    if not user_id:
        return False
    global_settings = database.get_global_settings() or {}
    if user_id in (global_settings.get("admins") or []) or user_id in config.ORIGINAL_ADMIN_IDS:
        return True
    try:
        perms = await client.get_permissions(chat_id, user_id)
        return bool(getattr(perms, "is_admin", False) or getattr(perms, "is_creator", False))
    except Exception:
        return False


async def _schedule_delete(client, chat_id: int, msg_id: int, delay_seconds: float):
    """Deletes a message after `delay_seconds` without blocking the event loop."""
    if delay_seconds <= 0:
        return
    try:
        await asyncio.sleep(delay_seconds)
        await client.delete_messages(chat_id, [msg_id])
    except Exception:
        pass


async def _resolve_target_user(client, event, arg: str = ""):
    """Resolves a target user from reply, mention/username, or numeric ID."""
    if event.is_reply:
        reply_msg = await event.get_reply_message()
        if reply_msg and reply_msg.sender_id:
            try:
                return await client.get_entity(reply_msg.sender_id)
            except Exception:
                return reply_msg.sender
    arg = (arg or "").strip()
    if arg:
        target = int(arg) if arg.lstrip("-").isdigit() else arg.lstrip("@")
        try:
            return await client.get_entity(target)
        except Exception:
            return None
    return None


def _build_group_panel_ui(chat_id: int, gs: dict, title: str = "Group Management") -> tuple[str, list]:
    """Builds the interactive Group Management Control Panel text & buttons."""
    auto_del = int(gs.get("auto_delete_minutes", 0) or 0)
    del_label = f"{auto_del}m" if auto_del > 0 else "OFF"

    req_notify = "🟢 ON" if gs.get("join_req_notify", True) else "🔴 OFF"
    req_dm = "🟢 ON" if gs.get("join_req_dm", True) else "🔴 OFF"
    req_auto = "🟢 ON" if gs.get("join_req_auto_approve", False) else "🔴 OFF"
    anti_link = "🟢 ON" if gs.get("anti_link", False) else "🔴 OFF"
    anti_flood = "🟢 ON" if gs.get("anti_flood", False) else "🔴 OFF"
    welcome_on = "🟢 ON" if gs.get("welcome_enabled", False) else "🔴 OFF"

    text = (
        f"{ui.card_open(f'🛡️ {html.escape(title)}', '', 'Top-Tier Group Control & Automation')}\n\n"
        f"<blockquote>"
        f"🗑️ <b>Auto-Delete Messages :</b> <code>{del_label}</code>\n"
        f"📩 <b>Join Req Card (Approve/Reject) :</b> {req_notify}\n"
        f"💬 <b>Join Req Auto-DM (No /start) :</b> {req_dm}\n"
        f"✅ <b>Auto-Approve Join Requests :</b> {req_auto}\n"
        f"🔗 <b>Anti-Link Protection :</b> {anti_link}\n"
        f"🛡️ <b>Anti-Flood Protection :</b> {anti_flood}\n"
        f"👋 <b>Group Welcome Message :</b> {welcome_on}"
        f"</blockquote>\n\n"
        f"<blockquote>💡 <i>Commands: /gsettings, /ghelp, /clean, /purge, /ban, /unban, /mute, /unmute, /kick, /warn, /pin</i></blockquote>"
        f"\n{ui.card_close()}"
    )

    buttons = [
        [
            utils.styled_button(f"🗑️ Auto-Delete: {del_label}", f"gm_delmenu_{chat_id}", style="primary"),
        ],
        [
            utils.styled_button(f"📩 Req Buttons: {req_notify}", f"gm_tgl_notify_{chat_id}", style="primary"),
            utils.styled_button(f"💬 Req Auto-DM: {req_dm}", f"gm_tgl_dm_{chat_id}", style="primary"),
        ],
        [
            utils.styled_button(f"✅ Auto-Approve: {req_auto}", f"gm_tgl_autoapp_{chat_id}", style="success"),
            utils.styled_button("📝 Set Custom DM", f"gm_setdm_{chat_id}", style="primary"),
        ],
        [
            utils.styled_button(f"🔗 Anti-Link: {anti_link}", f"gm_tgl_link_{chat_id}", style="primary"),
            utils.styled_button(f"🛡️ Anti-Flood: {anti_flood}", f"gm_tgl_flood_{chat_id}", style="primary"),
        ],
        [
            utils.styled_button(f"👋 Welcome: {welcome_on}", f"gm_tgl_welcome_{chat_id}", style="primary"),
            utils.styled_button("🧹 Clean 50 Msgs", f"gm_clean50_{chat_id}", style="danger"),
        ],
        [
            utils.styled_button("📖 Group Help Commands", f"gm_help_{chat_id}", style="primary"),
            utils.styled_button("❌ Close", f"gm_close_{chat_id}", style="danger"),
        ],
    ]
    return text, buttons


async def _send_join_request_dm(client, req_user_id: int, chat_title: str, gs: dict):
    """DMs a user who requested to join a group without needing /start first."""
    try:
        user = database.get_user(req_user_id)
        if not user:
            user = models.create_default_user(req_user_id)
            user["language"] = user.get("language") or "en"
            user["tos_accepted"] = True
            database.save_user(user)

        lang = (user.get("language") or "en") if user else "en"
        me = await client.get_me()
        bot_username = getattr(me, "username", None) or "Bot"

        global_settings = database.get_global_settings() or {}
        support_channel = global_settings.get("support_channel") or "https://t.me/TheVillainActive"
        support_group = global_settings.get("support_group") or "https://t.me/+WzyoJkg4bzhlNTFl"

        custom_dm = gs.get("join_req_dm_text")
        if custom_dm:
            dm_text = custom_dm.replace("{group}", html.escape(chat_title))
        else:
            dm_text = (
                f"<blockquote><b>» ⚡ {html.escape(config.BOT_NAME)}</b>\n\n"
                f"👋 <b>Welcome!</b> Your join request for <b>{html.escape(chat_title)}</b> has been received.\n\n"
                f"{utils.get_text('premium_main_sub', lang)}\n"
                f"💡 <i>Tap any button below to get started immediately:</i></blockquote>"
            )

        buttons = [
            [
                utils.styled_button(utils.get_text("btn_add_bot", lang), "menu_add_bot", style="success"),
                utils.styled_button(utils.get_text("btn_my_bots", lang), "menu_my_bots", style="primary"),
            ],
            [
                utils.styled_button("🚀 Open Main Menu", "menu_start", style="primary"),
                Button.url("🔗 Open Bot", f"https://t.me/{bot_username}?start=true"),
            ],
            [
                Button.url("📢 Support Channel", support_channel),
                Button.url("💬 Support Group", support_group),
            ],
        ]

        await client.send_message(req_user_id, dm_text, buttons=buttons, parse_mode="html")
        logger.info(f"Sent join-request auto-DM to user {req_user_id} for chat {chat_title}")
    except Exception as e:
        logger.debug(f"Could not send join-request DM to {req_user_id}: {e}")


def register_handlers(client):
    # ==================== 1. JOIN REQUEST HANDLER ====================
    @client.on(events.Raw(types=(types.UpdateBotChatInviteRequester,)))
    async def on_bot_join_request(event):
        try:
            chat_id = _normalize_peer_chat_id(event.peer)
            req_user_id = int(event.user_id)
            gs = database.get_group_settings(chat_id)

            chat_title = "This Group"
            try:
                chat_ent = await client.get_entity(chat_id)
                chat_title = getattr(chat_ent, "title", None) or chat_title
            except Exception:
                pass

            # 1. Auto-DM user without requiring /start
            if gs.get("join_req_dm", True):
                asyncio.create_task(_send_join_request_dm(client, req_user_id, chat_title, gs))

            # 2. Auto-Approve if enabled
            if gs.get("join_req_auto_approve", False):
                try:
                    peer_in = await client.get_input_entity(chat_id)
                    user_in = await client.get_input_entity(req_user_id)
                    await client(functions.messages.HideChatJoinRequestRequest(
                        peer=peer_in,
                        user_id=user_in,
                        approved=True,
                    ))
                    logger.info(f"Auto-approved join request for user {req_user_id} in {chat_id}")
                    return
                except Exception as app_err:
                    logger.warning(f"Auto-approve failed for {req_user_id} in {chat_id}: {app_err}")

            # 3. Send Join Request card to the group with Approve / Reject buttons
            if gs.get("join_req_notify", True):
                req_name = f"User {req_user_id}"
                req_username = None
                try:
                    u_ent = await client.get_entity(req_user_id)
                    fn = getattr(u_ent, "first_name", "") or ""
                    ln = getattr(u_ent, "last_name", "") or ""
                    req_name = f"{fn} {ln}".strip() or req_name
                    req_username = getattr(u_ent, "username", None)
                except Exception:
                    pass

                mention = f'<a href="tg://user?id={req_user_id}">{html.escape(req_name)}</a>'
                un_line = f"\n🔗 <b>Username :</b> @{req_username}" if req_username else ""
                bio_line = f"\n📝 <b>Bio :</b> <i>{html.escape(event.about[:120])}</i>" if getattr(event, "about", None) else ""
                inv_title = getattr(getattr(event, "invite", None), "title", None)
                inv_line = f"\n🎟️ <b>Invite Link :</b> <code>{html.escape(inv_title)}</code>" if inv_title else ""

                card_text = (
                    f"<blockquote><b>» 📩 New Join Request</b>\n\n"
                    f"👤 <b>User :</b> {mention}\n"
                    f"🆔 <b>User ID :</b> <code>{req_user_id}</code>"
                    f"{un_line}{bio_line}{inv_line}\n\n"
                    f"👇 <i>Admins can approve or reject below:</i></blockquote>"
                )
                buttons = [
                    [
                        utils.styled_button("✅ Approve", f"greq_app_{chat_id}_{req_user_id}", style="success"),
                        utils.styled_button("❌ Reject", f"greq_rej_{chat_id}_{req_user_id}", style="danger"),
                    ],
                    [
                        utils.styled_button("✅ Approve All", f"greq_appall_{chat_id}", style="success"),
                        utils.styled_button("⚙️ Settings", f"gpanel_{chat_id}", style="primary"),
                    ],
                ]
                await client.send_message(chat_id, card_text, buttons=buttons, parse_mode="html")
        except Exception as e:
            logger.error(f"Error handling join request: {e}")

    # ==================== 2. JOIN REQUEST CALLBACKS ====================
    @client.on(events.CallbackQuery(pattern=r"^greq_(app|rej)_(-?\d+)_(\d+)$"))
    async def greq_decision_callback(event):
        action = event.pattern_match.group(1)
        chat_id = int(event.pattern_match.group(2))
        target_uid = int(event.pattern_match.group(3))

        if not await _is_group_admin(client, chat_id, event.sender_id):
            await event.answer("❌ Only group admins can approve or reject requests.", alert=True)
            return

        approved = action == "app"
        try:
            peer_in = await client.get_input_entity(chat_id)
            user_in = await client.get_input_entity(target_uid)
            await client(functions.messages.HideChatJoinRequestRequest(
                peer=peer_in,
                user_id=user_in,
                approved=approved,
            ))
            admin_ent = await event.get_sender()
            admin_name = html.escape(getattr(admin_ent, "first_name", None) or "Admin")
            status_txt = "✅ <b>Approved</b>" if approved else "❌ <b>Rejected</b>"
            await event.answer("Approved!" if approved else "Rejected!", alert=False)
            edited = await event.edit(
                f"<blockquote><b>» 📩 Join Request {status_txt}</b>\n\n"
                f"🆔 <b>User ID :</b> <code>{target_uid}</code>\n"
                f"👮 <b>By :</b> {admin_name}</blockquote>",
                parse_mode="html",
            )
            if edited and hasattr(edited, "id"):
                asyncio.create_task(_schedule_delete(client, chat_id, edited.id, 15.0))
        except Exception as e:
            err_s = str(e).lower()
            if "hide_requester_missing" in err_s or "user_already_participant" in err_s:
                await event.answer("ℹ️ Request already handled.", alert=True)
                try:
                    await event.delete()
                except Exception:
                    pass
            else:
                await event.answer(f"❌ Failed: {str(e)[:120]}", alert=True)

    @client.on(events.CallbackQuery(pattern=r"^greq_appall_(-?\d+)$"))
    async def greq_approve_all_callback(event):
        chat_id = int(event.pattern_match.group(1))
        if not await _is_group_admin(client, chat_id, event.sender_id):
            await event.answer("❌ Only group admins can approve requests.", alert=True)
            return
        try:
            peer_in = await client.get_input_entity(chat_id)
            await client(functions.messages.HideAllChatJoinRequestsRequest(
                peer=peer_in,
                approved=True,
            ))
            await event.answer("✅ All pending join requests approved!", alert=True)
            edited = await event.edit(
                "<blockquote><b>» ✅ All Pending Join Requests Approved!</b></blockquote>",
                parse_mode="html",
            )
            if edited and hasattr(edited, "id"):
                asyncio.create_task(_schedule_delete(client, chat_id, edited.id, 15.0))
        except Exception as e:
            await event.answer(f"❌ Failed: {str(e)[:120]}", alert=True)

    # ==================== 3. GROUP SETTINGS PANEL & HELP ====================
    @client.on(events.NewMessage(pattern=r"(?i)^/(?:gsettings|manage|groupsettings)(?:@\w+)?$"))
    async def group_settings_cmd(event):
        if event.is_private:
            await event.reply(
                "<blockquote><b>» 🛡️ Group Management Panel</b>\n\n"
                "Add me to any group as <b>Admin</b> and send <code>/gsettings</code> or <code>/ghelp</code> inside the group!</blockquote>",
                parse_mode="html",
            )
            return

        chat_id = event.chat_id
        if not await _is_group_admin(client, chat_id, event.sender_id):
            msg = await event.reply("❌ <b>Only group admins can open group settings.</b>", parse_mode="html")
            asyncio.create_task(_schedule_delete(client, chat_id, msg.id, 10.0))
            return

        chat = await event.get_chat()
        title = getattr(chat, "title", "Group Management") or "Group Management"
        gs = database.get_group_settings(chat_id)
        text, buttons = _build_group_panel_ui(chat_id, gs, title)
        await event.reply(text, buttons=buttons, parse_mode="html")

    @client.on(events.NewMessage(pattern=r"(?i)^/(?:ghelp|help)(?:@\w+)?$"))
    async def group_help_cmd(event):
        if event.is_private:
            return
        chat_id = event.chat_id
        help_text = (
            f"<blockquote><b>» 🛡️ {html.escape(config.BOT_NAME)} — Group Management Help</b>\n\n"
            f"<b>⚙️ Control Panel & Automation:</b>\n"
            f"• <code>/gsettings</code> — Open Interactive Group Settings Panel\n"
            f"• <b>Auto-Delete Timer:</b> Delete all group messages after X minutes\n"
            f"• <b>Join Request Manager:</b> Approve/Reject buttons + Auto-DM without /start\n\n"
            f"<b>🧹 Message Cleanup:</b>\n"
            f"• <code>/clean [count]</code> — Delete last N messages (default 50)\n"
            f"• <code>/purge</code> — Reply to a message to delete everything after it\n"
            f"• <code>/del</code> — Delete replied message\n\n"
            f"<b>👮 Moderation Commands (Admins):</b>\n"
            f"• <code>/ban</code> / <code>/unban</code> — Ban or unban user\n"
            f"• <code>/kick</code> — Kick user from group\n"
            f"• <code>/mute [mins]</code> / <code>/unmute</code> — Mute or unmute user\n"
            f"• <code>/warn</code> / <code>/resetwarns</code> — Warn user (3 warns = mute)\n"
            f"• <code>/pin</code> / <code>/unpin</code> — Pin or unpin message\n"
            f"• <code>/id</code> — Get Chat & User IDs</blockquote>"
        )
        buttons = [[utils.styled_button("⚙️ Open Group Settings", f"gpanel_{chat_id}", style="primary")]]
        await event.reply(help_text, buttons=buttons, parse_mode="html")

    @client.on(events.CallbackQuery(pattern=r"^gpanel_(-?\d+)$"))
    async def gpanel_callback(event):
        chat_id = int(event.pattern_match.group(1))
        if not await _is_group_admin(client, chat_id, event.sender_id):
            await event.answer("❌ Only group admins can access settings.", alert=True)
            return
        chat = await event.get_chat()
        title = getattr(chat, "title", "Group Management") or "Group Management"
        gs = database.get_group_settings(chat_id)
        text, buttons = _build_group_panel_ui(chat_id, gs, title)
        try:
            await event.edit(text, buttons=buttons, parse_mode="html")
        except Exception:
            await event.respond(text, buttons=buttons, parse_mode="html")

    @client.on(events.CallbackQuery(pattern=r"^gm_close_(-?\d+)$"))
    async def gm_close_callback(event):
        chat_id = int(event.pattern_match.group(1))
        if not await _is_group_admin(client, chat_id, event.sender_id):
            await event.answer("❌ Only group admins can close this.", alert=True)
            return
        try:
            await event.delete()
        except Exception:
            pass

    @client.on(events.CallbackQuery(pattern=r"^gm_help_(-?\d+)$"))
    async def gm_help_callback(event):
        chat_id = int(event.pattern_match.group(1))
        if not await _is_group_admin(client, chat_id, event.sender_id):
            await event.answer("❌ Only group admins.", alert=True)
            return
        help_text = (
            "<blockquote><b>» 📖 Group Admin Commands</b>\n\n"
            "• <code>/gsettings</code> — Group Settings Panel\n"
            "• <code>/clean [count]</code> — Delete last N messages\n"
            "• <code>/purge</code> — Reply & delete all messages after\n"
            "• <code>/del</code> — Delete replied message\n"
            "• <code>/ban</code> / <code>/unban</code> / <code>/kick</code>\n"
            "• <code>/mute [mins]</code> / <code>/unmute</code>\n"
            "• <code>/warn</code> / <code>/resetwarns</code>\n"
            "• <code>/pin</code> / <code>/unpin</code> / <code>/id</code></blockquote>"
        )
        buttons = [[utils.styled_button("🔙 Back To Settings", f"gpanel_{chat_id}", style="primary")]]
        await event.edit(help_text, buttons=buttons, parse_mode="html")

    @client.on(events.CallbackQuery(pattern=r"^gm_delmenu_(-?\d+)$"))
    async def gm_delmenu_callback(event):
        chat_id = int(event.pattern_match.group(1))
        if not await _is_group_admin(client, chat_id, event.sender_id):
            await event.answer("❌ Only group admins.", alert=True)
            return
        gs = database.get_group_settings(chat_id)
        cur = int(gs.get("auto_delete_minutes", 0) or 0)
        cur_txt = f"{cur} minutes" if cur > 0 else "OFF"
        text = (
            f"<blockquote><b>» 🗑️ Group Auto-Delete Timer</b>\n\n"
            f"• <b>Current Timer :</b> <code>{cur_txt}</code>\n"
            f"• Every new message in this group will automatically be deleted after the selected time.\n\n"
            f"<i>Select a preset below or enter custom minutes:</i></blockquote>"
        )
        buttons = [
            [
                utils.styled_button("🔴 Turn OFF", f"gm_setdel_{chat_id}_0", style="danger"),
                utils.styled_button("1 Min", f"gm_setdel_{chat_id}_1", style="primary"),
                utils.styled_button("5 Min", f"gm_setdel_{chat_id}_5", style="primary"),
            ],
            [
                utils.styled_button("10 Min", f"gm_setdel_{chat_id}_10", style="primary"),
                utils.styled_button("30 Min", f"gm_setdel_{chat_id}_30", style="primary"),
                utils.styled_button("60 Min", f"gm_setdel_{chat_id}_60", style="primary"),
            ],
            [
                utils.styled_button("✏️ Custom Minutes", f"gm_customdel_{chat_id}", style="success"),
            ],
            [
                utils.styled_button("🔙 Back", f"gpanel_{chat_id}", style="danger"),
            ],
        ]
        await event.edit(text, buttons=buttons, parse_mode="html")

    @client.on(events.CallbackQuery(pattern=r"^gm_setdel_(-?\d+)_(\d+)$"))
    async def gm_setdel_callback(event):
        chat_id = int(event.pattern_match.group(1))
        mins = int(event.pattern_match.group(2))
        if not await _is_group_admin(client, chat_id, event.sender_id):
            await event.answer("❌ Only group admins.", alert=True)
            return
        gs = database.get_group_settings(chat_id)
        gs["auto_delete_minutes"] = mins
        database.save_group_settings(chat_id, gs)
        await event.answer(f"✅ Auto-delete set to {mins}m!" if mins else "✅ Auto-delete turned OFF!", alert=True)
        chat = await event.get_chat()
        title = getattr(chat, "title", "Group Management") or "Group Management"
        text, buttons = _build_group_panel_ui(chat_id, gs, title)
        await event.edit(text, buttons=buttons, parse_mode="html")

    @client.on(events.CallbackQuery(pattern=r"^gm_customdel_(-?\d+)$"))
    async def gm_customdel_callback(event):
        chat_id = int(event.pattern_match.group(1))
        if not await _is_group_admin(client, chat_id, event.sender_id):
            await event.answer("❌ Only group admins.", alert=True)
            return
        _group_admin_states[event.sender_id] = {"chat_id": chat_id, "action": "WAITING_AUTO_DEL_MINS"}
        await event.edit(
            "<blockquote><b>» ✏️ Custom Auto-Delete Minutes</b>\n\n"
            "Send a number of minutes (e.g. <code>2</code>, <code>15</code>, <code>120</code>, or <code>0</code> to disable):</blockquote>",
            buttons=[[utils.styled_button("🔙 Cancel", f"gm_delmenu_{chat_id}", style="danger")]],
            parse_mode="html",
        )

    @client.on(events.CallbackQuery(pattern=r"^gm_setdm_(-?\d+)$"))
    async def gm_setdm_callback(event):
        chat_id = int(event.pattern_match.group(1))
        if not await _is_group_admin(client, chat_id, event.sender_id):
            await event.answer("❌ Only group admins.", alert=True)
            return
        _group_admin_states[event.sender_id] = {"chat_id": chat_id, "action": "WAITING_JOIN_DM_TEXT"}
        await event.edit(
            "<blockquote><b>» 📝 Custom Join Request Auto-DM</b>\n\n"
            "Send the message that the bot will automatically DM to users when they request to join this group (even without pressing /start).\n\n"
            "• Send <code>default</code> to reset to the bot's default Start Message.\n"
            "• Use <code>{group}</code> to insert the group name.</blockquote>",
            buttons=[[utils.styled_button("🔙 Cancel", f"gpanel_{chat_id}", style="danger")]],
            parse_mode="html",
        )

    @client.on(events.CallbackQuery(pattern=r"^gm_tgl_(notify|dm|autoapp|link|flood|welcome)_(-?\d+)$"))
    async def gm_toggle_callback(event):
        key_short = event.pattern_match.group(1)
        chat_id = int(event.pattern_match.group(2))
        if not await _is_group_admin(client, chat_id, event.sender_id):
            await event.answer("❌ Only group admins.", alert=True)
            return

        key_map = {
            "notify": ("join_req_notify", True),
            "dm": ("join_req_dm", True),
            "autoapp": ("join_req_auto_approve", False),
            "link": ("anti_link", False),
            "flood": ("anti_flood", False),
            "welcome": ("welcome_enabled", False),
        }
        field, default_val = key_map[key_short]
        gs = database.get_group_settings(chat_id)
        gs[field] = not bool(gs.get(field, default_val))
        database.save_group_settings(chat_id, gs)
        await event.answer("✅ Updated!", alert=False)

        chat = await event.get_chat()
        title = getattr(chat, "title", "Group Management") or "Group Management"
        text, buttons = _build_group_panel_ui(chat_id, gs, title)
        await event.edit(text, buttons=buttons, parse_mode="html")

    @client.on(events.CallbackQuery(pattern=r"^gm_clean50_(-?\d+)$"))
    async def gm_clean50_callback(event):
        chat_id = int(event.pattern_match.group(1))
        if not await _is_group_admin(client, chat_id, event.sender_id):
            await event.answer("❌ Only group admins.", alert=True)
            return
        await event.answer("🧹 Cleaning recent messages...", alert=False)
        try:
            panel_msg_id = event.message_id
            msg_ids = []
            async for m in client.iter_messages(chat_id, limit=51):
                if m.id != panel_msg_id:
                    msg_ids.append(m.id)
            if msg_ids:
                await client.delete_messages(chat_id, msg_ids)
            notice = await client.send_message(chat_id, f"🧹 <b>Cleaned {len(msg_ids)} message(s)!</b>", parse_mode="html")
            asyncio.create_task(_schedule_delete(client, chat_id, notice.id, 8.0))
        except Exception as e:
            await event.answer(f"❌ Clean failed: {str(e)[:100]}", alert=True)

    # ==================== 4. GROUP CLEANUP & MODERATION COMMANDS ====================
    @client.on(events.NewMessage(pattern=r"(?i)^/(?:clean|delall)(?:\s+(\d+))?(?:@\w+)?$"))
    async def clean_msgs_cmd(event):
        if event.is_private:
            return
        chat_id = event.chat_id
        if not await _is_group_admin(client, chat_id, event.sender_id):
            return
        count_str = event.pattern_match.group(1)
        count = min(200, max(1, int(count_str))) if count_str else 50
        try:
            ids = [m.id async for m in client.iter_messages(chat_id, limit=count + 1)]
            if ids:
                await client.delete_messages(chat_id, ids)
            notice = await client.send_message(chat_id, f"🧹 <b>Deleted {len(ids)} message(s)!</b>", parse_mode="html")
            asyncio.create_task(_schedule_delete(client, chat_id, notice.id, 6.0))
        except Exception as e:
            err = await event.reply(f"❌ <b>Could not clean messages:</b> <code>{html.escape(str(e))}</code>", parse_mode="html")
            asyncio.create_task(_schedule_delete(client, chat_id, err.id, 8.0))

    @client.on(events.NewMessage(pattern=r"(?i)^/purge(?:@\w+)?$"))
    async def purge_cmd(event):
        if event.is_private or not event.is_reply:
            return
        chat_id = event.chat_id
        if not await _is_group_admin(client, chat_id, event.sender_id):
            return
        try:
            ids = list(range(event.reply_to_msg_id, event.id + 1))
            for i in range(0, len(ids), 100):
                await client.delete_messages(chat_id, ids[i : i + 100])
            notice = await client.send_message(chat_id, f"🧹 <b>Purged {len(ids)} message(s)!</b>", parse_mode="html")
            asyncio.create_task(_schedule_delete(client, chat_id, notice.id, 6.0))
        except Exception as e:
            await event.reply(f"❌ <b>Purge failed:</b> <code>{html.escape(str(e))}</code>", parse_mode="html")

    @client.on(events.NewMessage(pattern=r"(?i)^/del(?:@\w+)?$"))
    async def del_single_cmd(event):
        if event.is_private or not event.is_reply:
            return
        chat_id = event.chat_id
        if not await _is_group_admin(client, chat_id, event.sender_id):
            return
        try:
            await client.delete_messages(chat_id, [event.reply_to_msg_id, event.id])
        except Exception:
            pass

    @client.on(events.NewMessage(pattern=r"(?i)^/(ban|unban|kick|mute|unmute|warn|resetwarns|pin|unpin|id)(?:\s+(.+))?(?:@\w+)?$"))
    async def mod_commands_handler(event):
        if event.is_private:
            return
        cmd = event.pattern_match.group(1).lower()
        arg = (event.pattern_match.group(2) or "").strip()
        chat_id = event.chat_id

        if cmd == "id":
            reply_uid = None
            if event.is_reply:
                rm = await event.get_reply_message()
                reply_uid = getattr(rm, "sender_id", None)
            txt = (
                f"<blockquote><b>» 🆔 IDs</b>\n\n"
                f"• <b>Chat ID :</b> <code>{chat_id}</code>\n"
                f"• <b>Your ID :</b> <code>{event.sender_id}</code>"
                + (f"\n• <b>Replied User ID :</b> <code>{reply_uid}</code>" if reply_uid else "")
                + "</blockquote>"
            )
            await event.reply(txt, parse_mode="html")
            return

        if not await _is_group_admin(client, chat_id, event.sender_id):
            return

        if cmd == "pin":
            if not event.is_reply:
                await event.reply("⚠️ Reply to a message to pin it.")
                return
            try:
                await client.pin_message(chat_id, event.reply_to_msg_id, notify=True)
                await event.reply("📌 <b>Message pinned!</b>", parse_mode="html")
            except Exception as e:
                await event.reply(f"❌ <b>Pin failed:</b> <code>{html.escape(str(e))}</code>", parse_mode="html")
            return

        if cmd == "unpin":
            try:
                await client.unpin_message(chat_id, event.reply_to_msg_id if event.is_reply else None)
                await event.reply("📌 <b>Message unpinned!</b>", parse_mode="html")
            except Exception as e:
                await event.reply(f"❌ <b>Unpin failed:</b> <code>{html.escape(str(e))}</code>", parse_mode="html")
            return

        parts = arg.split()
        mute_mins = 0
        user_arg = arg
        if cmd == "mute" and parts:
            if parts[0].isdigit():
                mute_mins = int(parts[0])
                user_arg = " ".join(parts[1:])
            elif len(parts) > 1 and parts[-1].isdigit():
                mute_mins = int(parts[-1])
                user_arg = " ".join(parts[:-1])

        target_user = await _resolve_target_user(client, event, user_arg)
        if not target_user:
            await event.reply("⚠️ Reply to a user or provide their `@username` / `user_id`.", parse_mode="html")
            return

        t_id = target_user.id
        t_name = html.escape(getattr(target_user, "first_name", None) or str(t_id))
        t_mention = f'<a href="tg://user?id={t_id}">{t_name}</a>'

        try:
            if cmd == "ban":
                await client.edit_permissions(chat_id, t_id, view_messages=False)
                await event.reply(f"🚫 <b>Banned</b> {t_mention} (<code>{t_id}</code>).", parse_mode="html")
            elif cmd == "unban":
                await client.edit_permissions(chat_id, t_id, view_messages=True)
                await event.reply(f"✅ <b>Unbanned</b> {t_mention} (<code>{t_id}</code>).", parse_mode="html")
            elif cmd == "kick":
                await client.kick_participant(chat_id, t_id)
                await event.reply(f"👢 <b>Kicked</b> {t_mention} (<code>{t_id}</code>).", parse_mode="html")
            elif cmd == "mute":
                until = (time.time() + mute_mins * 60) if mute_mins > 0 else None
                await client.edit_permissions(chat_id, t_id, until_date=until, send_messages=False)
                dur = f" for <b>{mute_mins}m</b>" if mute_mins > 0 else ""
                await event.reply(f"🔇 <b>Muted</b> {t_mention}{dur}.", parse_mode="html")
            elif cmd == "unmute":
                await client.edit_permissions(chat_id, t_id, send_messages=True)
                await event.reply(f"🔊 <b>Unmuted</b> {t_mention}.", parse_mode="html")
            elif cmd == "warn":
                gs = database.get_group_settings(chat_id)
                warns = gs.setdefault("warns", {})
                w_count = int(warns.get(str(t_id), 0)) + 1
                warns[str(t_id)] = w_count
                if w_count >= 3:
                    warns[str(t_id)] = 0
                    database.save_group_settings(chat_id, gs)
                    await client.edit_permissions(chat_id, t_id, until_date=time.time() + 1800, send_messages=False)
                    await event.reply(
                        f"⚠️ {t_mention} reached <b>3/3 warnings</b> and has been <b>muted for 30 minutes</b>!",
                        parse_mode="html",
                    )
                else:
                    database.save_group_settings(chat_id, gs)
                    await event.reply(f"⚠️ <b>Warned</b> {t_mention} (<b>{w_count}/3</b>).", parse_mode="html")
            elif cmd == "resetwarns":
                gs = database.get_group_settings(chat_id)
                warns = gs.setdefault("warns", {})
                warns.pop(str(t_id), None)
                database.save_group_settings(chat_id, gs)
                await event.reply(f"✅ <b>Warnings reset</b> for {t_mention}.", parse_mode="html")
        except Exception as e:
            await event.reply(f"❌ <b>Action failed:</b> <code>{html.escape(str(e))}</code>", parse_mode="html")

    # ==================== 5. GROUP WELCOME (NEW MEMBERS) ====================
    @client.on(events.ChatAction)
    async def group_welcome_handler(event):
        if event.is_private:
            return
        if not (event.user_joined or event.user_added):
            return
        try:
            chat_id = event.chat_id
            gs = database.get_group_settings(chat_id)
            if not gs.get("welcome_enabled", False):
                return
            user = await event.get_user()
            if not user or getattr(user, "bot", False):
                return
            name = html.escape(getattr(user, "first_name", None) or "Member")
            mention = f'<a href="tg://user?id={user.id}">{name}</a>'
            chat = await event.get_chat()
            title = html.escape(getattr(chat, "title", None) or "the group")
            w_msg = await event.reply(
                f"<blockquote>👋 <b>Welcome {mention} to {title}!</b></blockquote>",
                parse_mode="html",
            )
            asyncio.create_task(_schedule_delete(client, chat_id, w_msg.id, 60.0))
        except Exception:
            pass

    # ==================== 6. AUTO-DELETE, ANTI-LINK, ANTI-FLOOD & INPUT STATE ====================
    @client.on(events.NewMessage)
    async def group_message_guard(event):
        if event.is_private:
            return
        chat_id = event.chat_id
        sender_id = event.sender_id

        if sender_id and sender_id in _group_admin_states:
            st = _group_admin_states[sender_id]
            if st.get("chat_id") == chat_id:
                _group_admin_states.pop(sender_id, None)
                raw = (event.text or "").strip()
                action = st.get("action")
                gs = database.get_group_settings(chat_id)
                if action == "WAITING_AUTO_DEL_MINS":
                    if raw.isdigit():
                        mins = int(raw)
                        gs["auto_delete_minutes"] = mins
                        database.save_group_settings(chat_id, gs)
                        m = await event.reply(
                            f"✅ <b>Auto-Delete set to {mins} minute(s)!</b>" if mins > 0 else "✅ <b>Auto-Delete disabled!</b>",
                            parse_mode="html",
                        )
                        asyncio.create_task(_schedule_delete(client, chat_id, m.id, 10.0))
                    else:
                        await event.reply("❌ Please send a valid number of minutes.", parse_mode="html")
                    return
                elif action == "WAITING_JOIN_DM_TEXT":
                    gs["join_req_dm_text"] = None if raw.lower() == "default" else raw
                    database.save_group_settings(chat_id, gs)
                    m = await event.reply(
                        "✅ <b>Custom Join Request DM updated!</b>" if raw.lower() != "default" else "✅ <b>Reset to default Start Message DM!</b>",
                        parse_mode="html",
                    )
                    asyncio.create_task(_schedule_delete(client, chat_id, m.id, 10.0))
                    return

        gs = database.get_group_settings(chat_id)

        auto_del_mins = int(gs.get("auto_delete_minutes", 0) or 0)
        if auto_del_mins > 0 and event.id:
            asyncio.create_task(_schedule_delete(client, chat_id, event.id, auto_del_mins * 60.0))

        if not sender_id:
            return

        need_link = bool(gs.get("anti_link", False))
        need_flood = bool(gs.get("anti_flood", False))
        if not (need_link or need_flood):
            return

        if await _is_group_admin(client, chat_id, sender_id):
            return

        if need_link and event.text and _LINK_RE.search(event.text):
            try:
                await event.delete()
                warn = await client.send_message(
                    chat_id,
                    f"🔗 <b>Links are not allowed here!</b> (<a href='tg://user?id={sender_id}'>User</a>)",
                    parse_mode="html",
                )
                asyncio.create_task(_schedule_delete(client, chat_id, warn.id, 8.0))
                return
            except Exception:
                pass

        if need_flood:
            now = time.time()
            fkey = (chat_id, sender_id)
            stamps = [t for t in _flood_tracker.get(fkey, []) if now - t < 5.0]
            stamps.append(now)
            _flood_tracker[fkey] = stamps
            if len(stamps) >= 6:
                _flood_tracker[fkey] = []
                try:
                    await event.delete()
                    await client.edit_permissions(chat_id, sender_id, until_date=now + 300, send_messages=False)
                    warn = await client.send_message(
                        chat_id,
                        f"🛡️ <b>Anti-Flood:</b> <a href='tg://user?id={sender_id}'>User</a> muted for <b>5 minutes</b>.",
                        parse_mode="html",
                    )
                    asyncio.create_task(_schedule_delete(client, chat_id, warn.id, 10.0))
                except Exception:
                    pass

