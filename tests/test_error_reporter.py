"""Offline test for the error reporter (fake bot client, no Telegram).

The reporter is intentionally file/memory only: errors are stored for the
admin panel download and are never delivered to Telegram.
"""
import asyncio
import logging

from villain_ads_bot.core import error_reporter

SENT = []


class FakeClient:
    async def send_message(self, chat_id, text, **kwargs):
        SENT.append((chat_id, text))
        return True


def fake_log_group_id():
    return -100123456


def fake_owner_ids():
    return [777000]


error_reporter.get_log_group_id = fake_log_group_id
error_reporter.get_owner_ids = fake_owner_ids
error_reporter.set_bot_client(FakeClient())
error_reporter.setup_error_reporter()


async def main():
    error_reporter._all_error_logs.clear()

    # 1. report() records the error in memory for the admin panel.
    error_reporter.report("test:context", ValueError("boom"))
    logs = error_reporter.get_error_logs_text()
    assert "test:context" in logs, logs
    assert "boom" in logs, logs
    assert error_reporter.get_error_logs_count() == 1
    print("1) report -> stored for admin panel OK")

    # 2. A logging ERROR record is captured.
    logging.getLogger("some.module").error("logging failure %s", "here")
    logs = error_reporter.get_error_logs_text()
    assert "logging failure here" in logs, logs
    assert "some.module" in logs, logs
    print("2) logger.error -> captured OK")

    # 3. The end user must never see the raw exception.
    from villain_ads_bot.core import utils
    msg = utils.user_safe_error("ctx", RuntimeError("secret internal detail"))
    assert "secret internal detail" not in msg, msg
    assert "reported to the admin team" in msg, msg
    print("3) user_safe_error hides internals OK")

    # 4. Telegram delivery is disabled - nothing must be sent.
    await error_reporter._flush_once()
    assert SENT == [], f"Telegram delivery must be disabled, got {SENT}"
    print("4) Telegram delivery disabled OK")

    # 5. The downloadable log contains the expected header.
    logs_text = error_reporter.get_error_logs_text()
    assert "VILLAIN ADS BOT - ERROR LOGS" in logs_text
    assert error_reporter.get_error_logs_count() > 0
    print("5) errorlogs.txt generation OK")

    print("\nALL ERROR REPORTER TESTS PASSED")


asyncio.run(main())
