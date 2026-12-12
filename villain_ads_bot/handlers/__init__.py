def register_all_handlers(client):
    """
    Registers all bot event handlers onto the client instance.
    """
    from villain_ads_bot.core import utils
    from telethon.tl.types import PeerUser, InputPeerUser, User
    
    client.parse_mode = "html"

    from . import start, callbacks, add_bot, my_bots, settings, admin, status, payments, payments_extended, player, group_manager
    
    # Register the callbacks handler first to intercept queries and display helper popups
    callbacks.register_handlers(client)
    
    # Register core command and workflow handlers
    start.register_handlers(client)
    add_bot.register_handlers(client)
    my_bots.register_handlers(client)
    settings.register_handlers(client)
    admin.register_handlers(client)
    status.register_handlers(client)
    payments.register_handlers(client)
    payments_extended.register_handlers(client)
    player.register_handlers(client)
    group_manager.register_handlers(client)

    # Safety net registered LAST so real handlers get the first chance to send
    # their own toast/alert. Telethon's answer() is idempotent, so if any
    # handler already answered this is a no-op; otherwise it stops the loading
    # spinner instantly instead of leaving the user waiting for a timeout.
    from telethon import events as _events

    @client.on(_events.CallbackQuery())
    async def _auto_answer_callbacks(event):
        try:
            await event.answer()
        except Exception:
            pass

