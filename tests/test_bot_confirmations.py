"""Regression tests for confirmed Telegram destructive actions."""

import asyncio
import types

import pytest

from bot import telegram_bot as telegram_bot_module
from data.video_store import VideoStore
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


def test_reapprove_makes_other_pending_revoke_confirmation_stale(tmp_path):
    bot, store = _make_bot(tmp_path, locale="en")
    try:
        _approved_video(bot, store)
        changes = []
        bot.on_video_change = lambda: changes.append("change")
        _, first_markup = _start_video_revoke(bot)
        _, second_markup = _start_video_revoke(bot)
        first_confirm = _button(first_markup, "Confirm").callback_data
        second_confirm = _button(second_markup, "Confirm").callback_data

        _dispatch(bot, first_confirm)
        assert store.get_video(VIDEO_ID)["status"] == "denied"
        store.update_status(VIDEO_ID, "approved", profile_id="default")
        assert store.get_video(VIDEO_ID)["status"] == "approved"

        update = _dispatch(bot, second_confirm)

        assert store.get_video(VIDEO_ID)["status"] == "approved"
        assert changes == ["change"]
        assert update.callback_query.answers == ["Confirmation expired or invalid."]
    finally:
        store.close()


def test_reapprove_through_another_store_invalidates_pending_revoke(tmp_path):
    bot, store = _make_bot(tmp_path, locale="en")
    other_store = VideoStore(str(tmp_path / "videos.db"))
    try:
        _approved_video(bot, store)
        original_decision = store.get_video(VIDEO_ID)["decided_at"]
        _, markup = _start_video_revoke(bot)
        confirm_data = _button(markup, "Confirm").callback_data

        # Model the admin and bot using separate connections, with SQLite's
        # second-resolution decision timestamp unchanged after revoke/reapprove.
        other_store.update_status(VIDEO_ID, "denied", profile_id="default")
        other_store.update_status(VIDEO_ID, "approved", profile_id="default")
        store.conn.execute(
            "UPDATE videos SET decided_at = ? WHERE video_id = ? AND profile_id = ?",
            (original_decision, VIDEO_ID, "default"),
        )
        store.conn.commit()

        update = _dispatch(bot, confirm_data)

        assert store.get_video(VIDEO_ID)["status"] == "approved"
        assert update.callback_query.answers == ["Confirmation expired or invalid."]
    finally:
        other_store.close()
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


def test_channel_status_ab_a_invalidates_pending_removal(tmp_path):
    bot, store = _make_bot(tmp_path, locale="en")
    try:
        _channel_setup(store, "unallow")
        original_added_at = store.get_channel_rows_with_ids("allowed")[0]["added_at"]
        cs = bot._child_store("default")
        _text, page = bot._render_channel_page("allowed", store=cs, profile_id="default")
        removal = next(b for b in _buttons(page) if b.text.startswith("Unallow"))
        update = _dispatch(bot, removal.callback_data)
        confirmation = update.callback_query.edits[-1].get("reply_markup")
        confirm_data = _button(confirmation, "Confirm").callback_data

        # The same row returns to the original visible state after two upserts.
        # A second-resolution added_at must not make the old confirmation valid.
        store.add_channel("Test:Channel", "blocked", channel_id="UCtest", profile_id="default")
        store.add_channel("Test:Channel", "allowed", channel_id="UCtest", profile_id="default")
        store.conn.execute(
            "UPDATE channels SET added_at = ? WHERE channel_name = ? AND profile_id = ?",
            (original_added_at, "Test:Channel", "default"),
        )
        store.conn.commit()

        update = _dispatch(bot, confirm_data)

        assert "Test:Channel" in store.get_channels("allowed")
        assert update.callback_query.answers == ["Confirmation expired or invalid."]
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


@pytest.mark.parametrize("profile_id", ["p" * 20, "p" * 50])
@pytest.mark.parametrize("action", ["unallow", "unblock"])
def test_channel_buttons_support_long_profile_and_channel_identifiers(tmp_path, profile_id, action):
    bot, store = _make_bot(tmp_path, locale="en")
    try:
        store.create_profile(profile_id, "Long profile")
        status = "allowed" if action == "unallow" else "blocked"
        channel_name = "🔥:Channel:" + "x" * 120
        store.add_channel(
            channel_name, status, channel_id="UC" + "z" * 80,
            handle="@" + "h" * 80, profile_id=profile_id,
        )
        if action == "unallow":
            store.add_video(
                VIDEO_ID, "Test Video", channel_name, channel_id="UC" + "z" * 80,
                profile_id=profile_id,
            )
        cs = bot._child_store(profile_id)
        _text, markup = bot._render_channel_page(status, store=cs, profile_id=profile_id)
        label = "Unallow" if action == "unallow" else "Unblock"
        button = next(b for b in _buttons(markup) if b.text.startswith(label))
        assert len(button.callback_data.encode("utf-8")) <= 64

        update = _dispatch(bot, button.callback_data)
        confirmation = update.callback_query.edits[-1].get("reply_markup")
        assert confirmation is not None
        _dispatch(bot, _button(confirmation, "Cancel").callback_data)
        assert channel_name in store.get_channels(status, profile_id=profile_id)
        if action == "unallow":
            assert store.get_video(VIDEO_ID, profile_id=profile_id) is not None

        _text, markup = bot._render_channel_page(status, store=cs, profile_id=profile_id)
        button = next(b for b in _buttons(markup) if b.text.startswith(label))
        update = _dispatch(bot, button.callback_data)
        confirmation = update.callback_query.edits[-1].get("reply_markup")
        _dispatch(bot, _button(confirmation, "Confirm").callback_data)
        assert channel_name not in store.get_channels(status, profile_id=profile_id)
        if action == "unallow":
            assert store.get_video(VIDEO_ID, profile_id=profile_id) is None
    finally:
        store.close()


def test_all_channel_callbacks_fit_for_long_profile_ids(tmp_path):
    bot, store = _make_bot(tmp_path, locale="en")
    profile_id = "p" * 50
    try:
        store.create_profile(profile_id, "Long profile")
        for index in range(11):
            store.add_channel(f"Channel {index:02d}", "allowed", profile_id=profile_id)
        cs = bot._child_store(profile_id)
        bot._starter_channels = [
            {"handle": f"@channel{index}", "name": f"Channel {index:02d}", "category": None}
            for index in range(11)
        ]

        markups = [
            bot._render_channel_menu(store=cs, profile_id=profile_id)[1],
            bot._render_channel_page("allowed", store=cs, profile_id=profile_id)[1],
            bot._render_starter_message(store=cs, profile_id=profile_id)[1],
        ]
        for markup in markups:
            assert markup is not None
            for button in _buttons(markup):
                assert len(button.callback_data.encode("utf-8")) <= 64, button.callback_data

        # The next-page reference must still resolve to the original profile.
        page = markups[1]
        next_button = next(b for b in _buttons(page) if b.text == "Next ▶")
        update = _dispatch(bot, next_button.callback_data)
        assert update.callback_query.edits
        assert "Channel 10" in update.callback_query.edits[-1]["text"]
    finally:
        store.close()


@pytest.mark.parametrize("profile_id", ["kid:with:colon", "~p123"])
def test_unsafe_profile_ids_use_resolvable_callback_references(tmp_path, profile_id):
    bot, store = _make_bot(tmp_path, locale="en")
    try:
        store.create_profile(profile_id, "Unsafe ID")
        store.add_channel("Channel", "allowed", profile_id=profile_id)
        reference = bot._profile_callback_value(profile_id)

        assert reference.startswith("~p")
        assert reference != profile_id
        assert bot._resolve_callback_profile_refs(["child_sel", reference]) == [
            "child_sel", profile_id,
        ]

        cs = bot._child_store(profile_id)
        _text, markup = bot._render_channel_menu(store=cs, profile_id=profile_id)
        button = next(b for b in _buttons(markup) if (b.callback_data or "").startswith("chan_filter:"))
        update = _dispatch(bot, button.callback_data)
        assert update.callback_query.edits
    finally:
        store.close()


@pytest.mark.parametrize("mode", ["simple", "category"])
def test_switch_confirm_supports_profile_ids_containing_colons(tmp_path, mode):
    bot, store = _make_bot(tmp_path, locale="en")
    profile_id = "kid:with:colon"
    try:
        store.create_profile(profile_id, "Unsafe ID")
        cs = bot._child_store(profile_id)
        reference = bot._profile_callback_value(profile_id)
        if mode == "simple":
            cs.set_setting("edu_limit_minutes", "20")
            data = f"switch_confirm:{reference}:simple:60"
        else:
            cs.set_setting("daily_limit_minutes", "60")
            data = f"switch_confirm:{reference}:category:edu:20"

        update = _dispatch(bot, data)

        assert update.callback_query.edits
        if mode == "simple":
            assert cs.get_setting("daily_limit_minutes") == "60"
            assert cs.get_setting("edu_limit_minutes") == "0"
        else:
            assert cs.get_setting("daily_limit_minutes") == "0"
            assert cs.get_setting("edu_limit_minutes") == "20"
    finally:
        store.close()


def test_video_action_callbacks_fit_and_resolve_long_profile_ids(tmp_path):
    bot, store = _make_bot(tmp_path, locale="en")
    profile_id = "p" * 50
    sent = []

    class CaptureBot:
        async def send_message(self, **kwargs):
            sent.append(kwargs)

    try:
        store.create_profile(profile_id, "Long profile")
        store.add_video(VIDEO_ID, "Test Video", "Test Channel", profile_id=profile_id)
        bot._app = types.SimpleNamespace(bot=CaptureBot())

        asyncio.run(bot.notify_new_request(
            store.get_video(VIDEO_ID, profile_id=profile_id), profile_id=profile_id,
        ))

        assert sent
        markup = sent[0]["reply_markup"]
        for button in _buttons(markup):
            if button.callback_data:
                assert len(button.callback_data.encode("utf-8")) <= 64, button.callback_data
        approve = next(b for b in _buttons(markup) if (b.callback_data or "").startswith("approve_edu:"))
        _dispatch(bot, approve.callback_data)
        assert store.get_video(VIDEO_ID, profile_id=profile_id)["status"] == "approved"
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
