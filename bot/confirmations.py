"""Single-use, expiring confirmations for destructive Telegram actions."""

import secrets
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from bot.helpers import _edit_msg, _md, MD2


class ConfirmationMixin:
    """Keep confirmation state in the bot process, never in callback data.

    A token is bound to the originating chat and is consumed before an action
    runs.  This makes replay, cancellation, expiry, and stale callbacks safe.
    """

    CONFIRMATION_TTL = 300

    def _new_confirmation(self, chat_id, kind: str, args: tuple) -> str:
        if not hasattr(self, "_pending_confirmations"):
            self._pending_confirmations = {}
        now = time.monotonic()
        for token, pending in list(self._pending_confirmations.items()):
            if now - pending["_t"] > self.CONFIRMATION_TTL:
                del self._pending_confirmations[token]
        token = secrets.token_urlsafe(24)
        while token in self._pending_confirmations:
            token = secrets.token_urlsafe(24)
        self._pending_confirmations[token] = {
            "chat_id": str(chat_id),
            "kind": kind,
            "args": args,
            "_t": now,
        }
        return token

    def _take_confirmation(self, token: str, chat_id):
        pending = self._pending_confirmations.get(token)
        if not pending or pending["chat_id"] != str(chat_id):
            return None
        if time.monotonic() - pending["_t"] > self.CONFIRMATION_TTL:
            del self._pending_confirmations[token]
            return None
        # Consume synchronously, before the first await in an action handler.
        del self._pending_confirmations[token]
        return pending

    def _confirmation_keyboard(self, token: str) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup([[
            InlineKeyboardButton(
                self.tr("Confirm"), callback_data=f"confirm:{token}:confirm",
            ),
            InlineKeyboardButton(
                self.tr("Cancel"), callback_data=f"confirm:{token}:cancel",
            ),
        ]])

    async def _edit_confirmation_result(self, query, text: str) -> None:
        """Edit either a photo caption or a regular message."""
        try:
            await query.edit_message_caption(
                caption=_md(text), reply_markup=None, parse_mode=MD2,
            )
            return
        except Exception:
            pass
        await _edit_msg(query, _md(text), None)

    async def _cb_confirmation(self, query, token: str, choice: str) -> None:
        """Consume a confirmation and execute only its approved action."""
        if choice not in ("confirm", "cancel"):
            await query.answer(self.tr("Confirmation expired or invalid."))
            return
        pending = self._take_confirmation(token, query.message.chat_id)
        if pending is None:
            await query.answer(self.tr("Confirmation expired or invalid."))
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except Exception:
                pass
            return
        if choice == "cancel":
            await query.answer(self.tr("Cancelled."))
            await self._edit_confirmation_result(query, self.tr("Action cancelled."))
            return

        handler_name = {
            "video_revoke": "_apply_video_action",
            "channel_remove": "_apply_channel_remove",
            "device_revoke": "_apply_device_revoke",
        }.get(pending["kind"])
        if handler_name is None:
            await query.answer(self.tr("Confirmation expired or invalid."))
            return
        await getattr(self, handler_name)(query, *pending["args"])
