"""Regression tests for confirmed Telegram destructive actions."""

import asyncio
import types

import pytest

from bot import telegram_bot as telegram_bot_module
from tests.test_bot_localization import _DummyQuery, _DummyUpdate, _make_bot

ADMIN = -100123456
VIDEO_ID = "dQw4w9WgXcQ"


def _callback_update(data: str, chat_id: int = ADMIN) -> _DummyUpdate:
    query = _DummyQuery(chat_id=chat_id)
    query.data = data
    update = _DummyUpdate("", chat_id=chat_id)
    update.callback_query = query
    update.effective_user = types.SimpleNamespace(id=chat_id)
    return update


def _dispatch(bot, data: str, chat_id: int = ADMIN) -> _DummyUpdate:
    update = _callback_update(data, chat_id=chat_id)

    async def _run():
        await bot._handle_callback(update, None)
        await asyncio.sleep(0)

    asyncio.run(_run())
    return update


def _buttons(markup):
    return [button for row in markup.inline_keyboard for button in row]


def _button(markup, label: str):
    return next(button for button in _buttons(markup) if button.text == label)


def _start_video_revoke(bot):
    update = _dispatch(bot, f"revoke:default:{VIDEO_ID}")
    markup = update.callback_query.edits[-1].get("reply_markup")
    assert markup is not None
    return update, markup


def _approved_video(bot, store):
    store.add_video(VIDEO_ID, "Test Video", "Test Channel", profile_id="default")
    store.update_status(VIDEO_ID, "approved", profile_id="default")


def test_video_revoke_waits_for_explicit_confirmation(tmp_path):
    bot, store = _make_bot(tmp_path, locale="en")
    try:
        _approved_video(bot, store)

        _, markup = _start_video_revoke(bot)

        assert store.get_video(VIDEO_ID)["status"] == "approved"
        labels = {button.text for button in _buttons(markup)}
        assert "Confirm" in labels
        assert "Cancel" in labels
    finally:
        store.close()


def test_video_revoke_confirm_applies_only_once(tmp_path):
    bot, store = _make_bot(tmp_path, locale="en")
    try:
        _approved_video(bot, store)
        changes = []
        bot.on_video_change = lambda: changes.append("change")
        _, markup = _start_video_revoke(bot)
        confirm_data = _button(markup, "Confirm").callback_data

        _dispatch(bot, confirm_data)
        assert store.get_video(VIDEO_ID)["status"] == "denied"
        assert changes == ["change"]

        _dispatch(bot, confirm_data)
        assert store.get_video(VIDEO_ID)["status"] == "denied"
        assert changes == ["change"]
    finally:
        store.close()


def test_video_revoke_cancel_and_stale_confirm_preserve_state(tmp_path):
    bot, store = _make_bot(tmp_path, locale="en")
    try:
        _approved_video(bot, store)
        changes = []
        bot.on_video_change = lambda: changes.append("change")
        _, markup = _start_video_revoke(bot)
        cancel_data = _button(markup, "Cancel").callback_data
        confirm_data = _button(markup, "Confirm").callback_data

        _dispatch(bot, cancel_data)
        assert store.get_video(VIDEO_ID)["status"] == "approved"
        assert changes == []

        _dispatch(bot, confirm_data)
        assert store.get_video(VIDEO_ID)["status"] == "approved"
        assert changes == []
    finally:
        store.close()


def test_video_confirmation_expires_without_revoking(tmp_path, monkeypatch):
    bot, store = _make_bot(tmp_path, locale="en")
    try:
        _approved_video(bot, store)
        now = [1000.0]
        monkeypatch.setattr(telegram_bot_module.time, "monotonic", lambda: now[0])
        _, markup = _start_video_revoke(bot)
        confirm_data = _button(markup, "Confirm").callback_data
        now[0] += 301

        update = _dispatch(bot, confirm_data)

        assert store.get_video(VIDEO_ID)["status"] == "approved"
        assert update.callback_query.answers == ["Confirmation expired or invalid."]
    finally:
        store.close()


def test_invalid_confirmation_is_safe(tmp_path):
    bot, store = _make_bot(tmp_path, locale="en")
    try:
        _approved_video(bot, store)

        update = _dispatch(bot, "confirm:not-a-real-token:confirm")

        assert store.get_video(VIDEO_ID)["status"] == "approved"
        assert update.callback_query.answers == ["Confirmation expired or invalid."]
    finally:
        store.close()


def test_confirmation_preserves_admin_authorization(tmp_path):
    bot, store = _make_bot(tmp_path, locale="en")
    try:
        _approved_video(bot, store)
        _, markup = _start_video_revoke(bot)
        confirm_data = _button(markup, "Confirm").callback_data

        denied = _dispatch(bot, confirm_data, chat_id=1)
        assert store.get_video(VIDEO_ID)["status"] == "approved"
        assert denied.callback_query.answers == ["This bot is for the parent/admin only."]

        _dispatch(bot, confirm_data)
        assert store.get_video(VIDEO_ID)["status"] == "denied"
    finally:
        store.close()


def _channel_setup(store, action: str):
    status = "allowed" if action == "unallow" else "blocked"
    store.add_channel("Test:Channel", status, channel_id="UCtest", profile_id="default")
    if action == "unallow":
        store.add_video(
            VIDEO_ID, "Test Video", "Test:Channel", channel_id="UCtest", profile_id="default",
        )
    return status


def _start_channel_removal(bot, action: str):
    update = _dispatch(bot, f"{action}:default:Test:Channel")
    markup = update.callback_query.edits[-1].get("reply_markup")
    assert markup is not None
    return update, markup


@pytest.mark.parametrize("action", ["unallow", "unblock"])
def test_channel_removal_waits_for_explicit_confirmation(tmp_path, action):
    bot, store = _make_bot(tmp_path, locale="en")
    try:
        status = _channel_setup(store, action)

        _, markup = _start_channel_removal(bot, action)

        assert "Test:Channel" in store.get_channels(status)
        if action == "unallow":
            assert store.get_video(VIDEO_ID) is not None
        labels = {button.text for button in _buttons(markup)}
        assert "Confirm" in labels and "Cancel" in labels
    finally:
        store.close()


@pytest.mark.parametrize("action", ["unallow", "unblock"])
def test_channel_removal_cancel_and_stale_confirm_preserve_state(tmp_path, action):
    bot, store = _make_bot(tmp_path, locale="en")
    try:
        status = _channel_setup(store, action)
        changes = []
        bot.on_channel_change = lambda profile_id="": changes.append(profile_id)
        _, markup = _start_channel_removal(bot, action)
        cancel_data = _button(markup, "Cancel").callback_data
        confirm_data = _button(markup, "Confirm").callback_data

        _dispatch(bot, cancel_data)
        assert "Test:Channel" in store.get_channels(status)
        _dispatch(bot, confirm_data)
        assert "Test:Channel" in store.get_channels(status)
        assert changes == []
        if action == "unallow":
            assert store.get_video(VIDEO_ID) is not None
    finally:
        store.close()


@pytest.mark.parametrize("action", ["unallow", "unblock"])
def test_channel_removal_confirm_applies_only_once(tmp_path, action):
    bot, store = _make_bot(tmp_path, locale="en")
    try:
        status = _channel_setup(store, action)
        changes = []
        bot.on_channel_change = lambda profile_id="": changes.append(profile_id)
        _, markup = _start_channel_removal(bot, action)
        confirm_data = _button(markup, "Confirm").callback_data

        _dispatch(bot, confirm_data)
        assert "Test:Channel" not in store.get_channels(status)
        assert changes == ["default"]
        if action == "unallow":
            assert store.get_video(VIDEO_ID) is None

        _dispatch(bot, confirm_data)
        assert changes == ["default"]
    finally:
        store.close()


def test_channel_confirmation_with_removed_target_does_not_delete_videos(tmp_path):
    bot, store = _make_bot(tmp_path, locale="en")
    try:
        _channel_setup(store, "unallow")
        _, markup = _start_channel_removal(bot, "unallow")
        confirm_data = _button(markup, "Confirm").callback_data
        store.remove_channel("Test:Channel", profile_id="default", channel_id="UCtest")

        _dispatch(bot, confirm_data)

        assert store.get_video(VIDEO_ID) is not None
    finally:
        store.close()


def _device_setup(store):
    token, _ = store.create_device_token("default", "Shield")
    token_id = store.list_device_tokens()[0]["id"]
    return token, token_id


def _start_device_revoke(bot, token_id: int):
    update = _dispatch(bot, f"dev_revoke:{token_id}")
    markup = update.callback_query.edits[-1].get("reply_markup")
    assert markup is not None
    return update, markup


def test_device_revoke_waits_for_explicit_confirmation(tmp_path):
    bot, store = _make_bot(tmp_path, locale="en")
    try:
        token, token_id = _device_setup(store)

        _, markup = _start_device_revoke(bot, token_id)

        assert store.resolve_device_token(token) is not None
        labels = {button.text for button in _buttons(markup)}
        assert "Confirm" in labels and "Cancel" in labels
    finally:
        store.close()


def test_device_revoke_cancel_and_stale_confirm_preserve_state(tmp_path):
    bot, store = _make_bot(tmp_path, locale="en")
    try:
        token, token_id = _device_setup(store)
        _, markup = _start_device_revoke(bot, token_id)
        cancel_data = _button(markup, "Cancel").callback_data
        confirm_data = _button(markup, "Confirm").callback_data

        _dispatch(bot, cancel_data)
        assert store.resolve_device_token(token) is not None
        _dispatch(bot, confirm_data)
        assert store.resolve_device_token(token) is not None
    finally:
        store.close()


def test_device_revoke_confirm_applies_only_once(tmp_path):
    bot, store = _make_bot(tmp_path, locale="en")
    try:
        token, token_id = _device_setup(store)
        _, markup = _start_device_revoke(bot, token_id)
        confirm_data = _button(markup, "Confirm").callback_data

        _dispatch(bot, confirm_data)
        assert store.resolve_device_token(token) is None
        assert store.list_device_tokens() == []

        _dispatch(bot, confirm_data)
        assert store.resolve_device_token(token) is None
        assert store.list_device_tokens() == []
    finally:
        store.close()


def _command_update(text: str) -> _DummyUpdate:
    update = _DummyUpdate(text, chat_id=ADMIN)
    update.effective_user = types.SimpleNamespace(id=ADMIN)
    return update


def _start_revoke_command(bot):
    update = _command_update(f"/revoke_{VIDEO_ID}")
    asyncio.run(bot._cmd_revoke(update, None))
    return update


def _start_channel_command(bot, action: str):
    update = _command_update(f"/channel {action} Test:Channel")
    context = types.SimpleNamespace(args=[action, "Test:Channel"])
    asyncio.run(bot._cmd_channel(update, context))
    return update


def test_revoke_command_waits_for_explicit_confirmation(tmp_path):
    bot, store = _make_bot(tmp_path, locale="en")
    try:
        _approved_video(bot, store)

        update = _start_revoke_command(bot)

        assert store.get_video(VIDEO_ID)["status"] == "approved"
        markup = update.message.replies[-1][1].get("reply_markup")
        assert markup is not None
        labels = {button.text for button in _buttons(markup)}
        assert "Confirm" in labels and "Cancel" in labels
    finally:
        store.close()


def test_revoke_command_cancel_preserves_state(tmp_path):
    bot, store = _make_bot(tmp_path, locale="en")
    try:
        _approved_video(bot, store)
        update = _start_revoke_command(bot)
        markup = update.message.replies[-1][1]["reply_markup"]

        _dispatch(bot, _button(markup, "Cancel").callback_data)

        assert store.get_video(VIDEO_ID)["status"] == "approved"
    finally:
        store.close()


@pytest.mark.parametrize("action", ["unallow", "unblock"])
def test_channel_command_waits_for_explicit_confirmation(tmp_path, action):
    bot, store = _make_bot(tmp_path, locale="en")
    try:
        status = _channel_setup(store, action)

        update = _start_channel_command(bot, action)

        assert "Test:Channel" in store.get_channels(status)
        markup = update.message.replies[-1][1].get("reply_markup")
        assert markup is not None
        labels = {button.text for button in _buttons(markup)}
        assert "Confirm" in labels and "Cancel" in labels
    finally:
        store.close()


@pytest.mark.parametrize("action", ["unallow", "unblock"])
def test_channel_command_cancel_preserves_state(tmp_path, action):
    bot, store = _make_bot(tmp_path, locale="en")
    try:
        status = _channel_setup(store, action)
        update = _start_channel_command(bot, action)
        markup = update.message.replies[-1][1]["reply_markup"]

        _dispatch(bot, _button(markup, "Cancel").callback_data)

        assert "Test:Channel" in store.get_channels(status)
        if action == "unallow":
            assert store.get_video(VIDEO_ID) is not None
    finally:
        store.close()


def test_revoke_command_confirm_applies(tmp_path):
    bot, store = _make_bot(tmp_path, locale="en")
    try:
        _approved_video(bot, store)
        update = _start_revoke_command(bot)
        markup = update.message.replies[-1][1]["reply_markup"]

        _dispatch(bot, _button(markup, "Confirm").callback_data)

        assert store.get_video(VIDEO_ID)["status"] == "denied"
    finally:
        store.close()


@pytest.mark.parametrize("action", ["unallow", "unblock"])
def test_channel_command_confirm_applies(tmp_path, action):
    bot, store = _make_bot(tmp_path, locale="en")
    try:
        status = _channel_setup(store, action)
        update = _start_channel_command(bot, action)
        markup = update.message.replies[-1][1]["reply_markup"]

        _dispatch(bot, _button(markup, "Confirm").callback_data)

        assert "Test:Channel" not in store.get_channels(status)
        if action == "unallow":
            assert store.get_video(VIDEO_ID) is None
    finally:
        store.close()
