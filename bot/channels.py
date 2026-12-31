"""Channel management mixin: /channel command, starter channels, inline callbacks."""

import logging
from urllib.parse import quote

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes

from bot.helpers import _md, _esc, _answer_bg, _nav_row, _edit_msg, MD2

logger = logging.getLogger(__name__)


class ChannelMixin:
    """Channel management methods extracted from TubeTamerBot."""

    _CHANNEL_PAGE_SIZE = 10
    _STARTER_PAGE_SIZE = 10

    async def _cmd_channel(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._check_admin(update):
            return

        async def _inner(update, context, cs, profile):
            args = context.args or []
            if not args:
                await self._channel_list(update, store=cs)
                return
            sub = args[0].lower()
            rest = args[1:]

            if sub == "allow":
                await self._channel_allow(update, rest, store=cs)
            elif sub == "unallow":
                await self._channel_unallow(update, rest, store=cs)
            elif sub == "block":
                await self._channel_block(update, rest, store=cs)
            elif sub == "unblock":
                await self._channel_unblock(update, rest, store=cs)
            elif sub == "cat":
                await self._channel_set_cat(update, rest, store=cs)
            elif sub == "starter":
                await self._channel_starter(update, store=cs)
            else:
                await update.effective_message.reply_text(
                    self.tr("Usage: /channel allow|unallow|block|unblock|cat|starter <name>")
                )

        await self._with_child_context(update, context, _inner, allow_all=True)

    # --- Starter channels ---

    async def _channel_starter(self, update: Update, store=None) -> None:
        """Handle /channel starter — show importable starter channels."""
        if not self._starter_channels:
            await update.effective_message.reply_text(self.tr("No starter channels configured."))
            return
        s = store or self.video_store
        pid = getattr(s, 'profile_id', 'default')
        text, markup = self._render_starter_message(store=s, profile_id=pid)
        await update.effective_message.reply_text(
            text, parse_mode=MD2, reply_markup=markup, disable_web_page_preview=True,
        )

    def _render_starter_message(self, page: int = 0, store=None, profile_id: str = "default",
                                onboard: bool = False, onboard_name: str = "") -> tuple[str, InlineKeyboardMarkup | None]:
        """Build starter channels message with per-channel Import buttons and pagination."""
        s = store or self.video_store
        existing = s.get_channel_handles_set()
        callback_profile = self._profile_callback_value(profile_id)
        total = len(self._starter_channels)
        ps = self._STARTER_PAGE_SIZE
        start = page * ps
        end = min(start + ps, total)
        total_pages = (total + ps - 1) // ps

        if onboard_name:
            header = f"**{self.tr('Starter Channels for {name}', name=onboard_name)}** ({total})"
        else:
            header = f"**{self.tr('Starter Channels')}** ({total})"
        if total_pages > 1:
            header += self.tr(" · pg {page}/{total}", page=page + 1, total=total_pages)
        lines = [header, ""]
        buttons = []
        for idx in range(start, end):
            ch = self._starter_channels[idx]
            handle = ch["handle"]
            name = ch["name"]
            cat = ch.get("category") or ""
            desc = ch.get("description") or ""
            url = f"https://www.youtube.com/{handle}"
            cat_badge = f" [{self.cat_label(cat, short=True)}]" if cat else ""
            lines.append(f"[{name}]({url}){cat_badge}")
            if desc:
                lines.append(f"_{desc}_")
            if handle.lower() in existing:
                lines.append(f"\u2705 _{self.tr('imported')}_\n")
            else:
                lines.append("")
                buttons.append([InlineKeyboardButton(
                    self.tr("Import: {name}", name=name), callback_data=f"starter_import:{callback_profile}:{idx}",
                )])

        nav = _nav_row(page, total, ps, f"starter_page:{callback_profile}",
                       back_label=self.tr("Back"), next_label=self.tr("Next"))
        if nav:
            buttons.append(nav)
        if onboard:
            buttons.append([InlineKeyboardButton(f"\u2190 {self.tr('Back to Setup')}", callback_data="onboard_chan_back")])
        markup = InlineKeyboardMarkup(buttons) if buttons else None
        return _md("\n".join(lines)), markup

    def _is_onboard_active(self, chat_id: int) -> bool:
        """Check if the setup hub onboard wizard is active for this chat."""
        state = self._pending_wizard.get(chat_id, {})
        return state.get("step", "").startswith("onboard_") or state.get("hub_message_id") is not None

    async def _cb_starter_page(self, query, profile_id: str, page: int) -> None:
        """Handle starter channels pagination."""
        _answer_bg(query)
        cs = self._child_store(profile_id)
        onboard = self._is_onboard_active(query.message.chat_id)
        name = self._profile_name(profile_id) if onboard else ""
        text, markup = self._render_starter_message(page, store=cs, profile_id=profile_id, onboard=onboard, onboard_name=name)
        await _edit_msg(query, text, markup, disable_preview=True)

    async def _cb_starter_import(self, query, profile_id: str, idx: int) -> None:
        """Handle Import button press from starter channels message."""
        if idx < 0 or idx >= len(self._starter_channels):
            await query.answer(self.tr("Invalid channel."))
            return
        cs = self._child_store(profile_id)
        ch = self._starter_channels[idx]
        handle = ch["handle"]
        name = ch["name"]
        cat = ch.get("category")

        # Idempotency: already imported?
        existing = cs.get_channel_handles_set()
        already = handle.lower() in existing
        if not already:
            # Resolve channel_id from @handle before inserting
            cid = None
            try:
                from youtube.extractor import resolve_channel_handle
                info = await resolve_channel_handle(handle)
                if info:
                    cid = info.get("channel_id")
                    # Use YouTube's canonical name if available
                    if info.get("channel_name"):
                        name = info["channel_name"]
            except Exception:
                pass  # proceed without channel_id; backfill loop will retry
            cs.add_channel(name, "allowed", channel_id=cid, handle=handle, category=cat)
            if self.on_channel_change:
                self.on_channel_change(profile_id)

        # Acknowledge callback in background (non-blocking)
        msg = self.tr("Already imported: {name}", name=name) if already else self.tr("Imported: {name}", name=name)
        _answer_bg(query, msg)

        # Re-render the message immediately
        page = idx // self._STARTER_PAGE_SIZE
        onboard = self._is_onboard_active(query.message.chat_id)
        name = self._profile_name(profile_id) if onboard else ""
        text, markup = self._render_starter_message(page, store=cs, profile_id=profile_id, onboard=onboard, onboard_name=name)
        await _edit_msg(query, text, markup, disable_preview=True)

    # --- Allow / block / remove ---

    async def _channel_allow(self, update: Update, args: list[str], store=None) -> None:
        await self._channel_resolve_and_add(update, args, "allowed", store=store)

    async def _channel_unallow(self, update: Update, args: list[str], store=None) -> None:
        await self._channel_remove(update, args, "unallow", store=store)

    async def _channel_block(self, update: Update, args: list[str], store=None) -> None:
        await self._channel_resolve_and_add(update, args, "blocked", store=store)

    async def _channel_resolve_and_add(self, update: Update, args: list[str], status: str, store=None) -> None:
        """Resolve a @handle via yt-dlp and add to channel list."""
        s = store or self.video_store
        pid = getattr(s, 'profile_id', 'default')
        verb = "allow" if status == "allowed" else "block"
        example = "@LEGO" if status == "allowed" else "@Slurry"
        if not args:
            await update.effective_message.reply_text(self.tr("Usage: /channel {verb} @handle\nExample: /channel {verb} {example}", verb=verb, example=example))
            return
        raw = args[0]
        if not raw.startswith("@"):
            await update.effective_message.reply_text(
                self.tr("Please use the channel's @handle (e.g. {example}).\nYou can find it on the channel's YouTube page.", example=example)
            )
            return
        await update.effective_message.reply_text(self.tr("Looking up {raw} on YouTube...", raw=raw))
        from youtube.extractor import resolve_channel_handle
        info = await resolve_channel_handle(raw)
        if not info or not info.get("channel_name"):
            await update.effective_message.reply_text(self.tr("Couldn't find a channel for {raw}. Check the spelling or try the full @handle from YouTube.", raw=raw))
            return
        channel_name = info["channel_name"]
        channel_id = info.get("channel_id")
        handle = info.get("handle")
        cat = None
        if status == "allowed" and len(args) > 1 and args[1].lower() in ("edu", "fun"):
            cat = args[1].lower()
        s.add_channel(channel_name, status, channel_id=channel_id, handle=handle, category=cat)
        if self.on_channel_change:
            self.on_channel_change(pid)
        if status == "allowed":
            cat_label = self.cat_label(cat) if cat else self.tr("No category")
            await update.effective_message.reply_text(
                self.tr("Added to allowlist: {channel} ({handle})\nCategory: {category}", channel=channel_name, handle=raw, category=cat_label)
            )
        else:
            await update.effective_message.reply_text(self.tr("Blocked: {channel}\nVideos from this channel will be auto-denied.", channel=channel_name))

    async def _channel_unblock(self, update: Update, args: list[str], store=None) -> None:
        await self._channel_remove(update, args, "unblock", store=store)

    async def _channel_remove(self, update: Update, args: list[str], verb: str, store=None) -> None:
        """Ask for confirmation before removing a channel from allow/block list."""
        s = store or self.video_store
        pid = getattr(s, 'profile_id', 'default')
        if not args:
            await update.effective_message.reply_text(self.tr("Usage: /channel {verb} <channel name>", verb=verb))
            return
        channel = " ".join(args)
        target = self._channel_removal_target(s, verb, channel)
        if target is None:
            await update.effective_message.reply_text(self.tr("Channel not in list: {channel}. Use /channel to see all channels.", channel=channel))
            return
        name, ch_id = target[0], target[1] or ""
        row = self._channel_removal_row(s, verb, target)
        if row is None:
            await update.effective_message.reply_text(
                self.tr("Channel not in list: {channel}. Use /channel to see all channels.", channel=channel)
            )
            return
        token = self._new_confirmation(
            update.effective_chat.id, "channel_remove",
            (verb, pid, name, ch_id, True, row["id"], self._channel_confirmation_state(row)),
        )
        prompt = self._channel_removal_prompt(verb, name)
        await update.effective_message.reply_text(
            _md(prompt), parse_mode=MD2, reply_markup=self._confirmation_keyboard(token),
        )

    async def _channel_set_cat(self, update: Update, args: list[str], store=None) -> None:
        """Handle /channel cat <name> edu|fun."""
        s = store or self.video_store
        pid = getattr(s, 'profile_id', 'default')
        if len(args) < 2:
            await update.effective_message.reply_text(self.tr("Usage: /channel cat <name> edu|fun\n\nThis sets which time budget the channel's videos count against."))
            return
        cat = args[-1].lower()
        if cat not in ("edu", "fun"):
            await update.effective_message.reply_text(self.tr("Category must be edu (Educational) or fun (Entertainment)."))
            return
        raw = " ".join(args[:-1])
        channel = s.resolve_channel_name(raw) or raw
        # Check channel is actually allowed (not blocked)
        allowed_names = {name.lower() for name, *_ in s.get_channels_with_ids("allowed")}
        if channel.lower() not in allowed_names:
            blocked_names = {name.lower() for name, *_ in s.get_channels_with_ids("blocked")}
            if channel.lower() in blocked_names:
                await update.effective_message.reply_text(
                    _md(self.tr("**{channel}** is blocked, not allowed\\. Unblock it first, then allow with a category\\.",
                                channel=_esc(channel))),
                    parse_mode=MD2,
                )
            else:
                await update.effective_message.reply_text(self.tr("Channel not in allowlist: {channel}. Use /channel to see all channels.", channel=raw))
            return
        if s.set_channel_category(channel, cat):
            # Look up channel_id for stable matching
            ch_id = ""
            for name, cid, _h, _c in s.get_channels_with_ids("allowed"):
                if name.lower() == channel.lower():
                    ch_id = cid or ""
                    break
            s.set_channel_videos_category(channel, cat, channel_id=ch_id)
            cat_label = self.cat_label(cat)
            if self.on_channel_change:
                self.on_channel_change(pid)
            await update.effective_message.reply_text(
                _md(self.tr("**{channel}** -> {category}\nExisting videos from this channel updated too.",
                            channel=_esc(channel), category=_esc(cat_label))),
                parse_mode=MD2,
            )
        else:
            await update.effective_message.reply_text(self.tr("Channel not in list: {channel}. Use /channel to see all channels.", channel=raw))

    # --- Channel list rendering + callbacks ---

    def _render_channel_menu(self, store=None, profile_id: str = "default") -> tuple[str, InlineKeyboardMarkup | None]:
        """Build the channel menu with Allowed/Blocked buttons and summary stats."""
        s = store or self.video_store
        allowed = s.get_channels_with_ids("allowed")
        blocked = s.get_channels_with_ids("blocked")
        callback_profile = self._profile_callback_value(profile_id)
        if not allowed and not blocked:
            return self.tr("No channels configured."), None
        total = len(allowed) + len(blocked)
        edu_count = sum(1 for _, _, _, cat in allowed + blocked if cat == "edu")
        fun_count = sum(1 for _, _, _, cat in allowed + blocked if cat == "fun")
        uncat = total - edu_count - fun_count
        ctx = self._ctx_label({"display_name": self._profile_name(profile_id)}) if len(self._get_profiles()) > 1 else ""
        lines = [f"**{self.tr('Channels')}{ctx}** ({total})\n"]
        if allowed:
            lines.append(self.tr("Allowed: {count}", count=len(allowed)))
        if blocked:
            lines.append(self.tr("Blocked: {count}", count=len(blocked)))
        cat_parts = []
        if edu_count:
            cat_parts.append(self.tr("{count} {category}", count=edu_count, category=self.cat_label("edu", short=True)))
        if fun_count:
            cat_parts.append(self.tr("{count} {category}", count=fun_count, category=self.cat_label("fun", short=True)))
        if uncat:
            cat_parts.append(self.tr("{count} uncategorized", count=uncat))
        if cat_parts:
            lines.append(self.tr("Categories: {categories}", categories=", ".join(cat_parts)))
        text = _md("\n".join(lines))
        row = []
        if allowed:
            row.append(InlineKeyboardButton(
                self.tr("Allowed ({count})", count=len(allowed)), callback_data=f"chan_filter:{callback_profile}:allowed",
            ))
        if blocked:
            row.append(InlineKeyboardButton(
                self.tr("Blocked ({count})", count=len(blocked)), callback_data=f"chan_filter:{callback_profile}:blocked",
            ))
        return text, InlineKeyboardMarkup([row]) if row else None

    def _render_channel_page(self, status: str, page: int = 0, store=None, profile_id: str = "default") -> tuple[str, InlineKeyboardMarkup | None]:
        """Build text + inline buttons for a page of the channel list filtered by status."""
        s = store or self.video_store
        entries = s.get_channel_rows_with_ids(status)
        if not entries:
            return self.tr("No {status} channels.", status=self.tr(status)), None

        total = len(entries)
        callback_profile = self._profile_callback_value(profile_id)
        page_size = self._CHANNEL_PAGE_SIZE
        start = page * page_size
        end = min(start + page_size, total)
        page_entries = entries[start:end]

        label = self.tr("Allowed") if status == "allowed" else self.tr("Blocked")
        lines = [f"**{label} {self.tr('Channels')}** ({total})\n"]
        buttons = []
        for row in page_entries:
            ch = row["channel_name"]
            cid = row["channel_id"]
            handle = row["handle"]
            cat = row["category"]
            cat_tag = f" [{self.cat_label(cat, short=True)}]" if cat else ""
            if cid:
                url = f"https://www.youtube.com/channel/{cid}"
            elif handle:
                url = f"https://www.youtube.com/{handle}"
            else:
                url = f"https://www.youtube.com/results?search_query={quote(ch)}"
            handle_tag = f" `{handle}`" if handle else ""
            lines.append(f"  [{ch}]({url}){handle_tag}{cat_tag}")
            btn_label = self.tr("Unallow: {name}", name=ch) if status == "allowed" else self.tr("Unblock: {name}", name=ch)
            btn_action = "unallow" if status == "allowed" else "unblock"
            # The database row ID is stable and short even when names or profile IDs are not.
            buttons.append([InlineKeyboardButton(
                btn_label, callback_data=f"channel_remove:{btn_action}:{row['id']}"
            )])

        nav = _nav_row(page, total, page_size, f"chan_page:{callback_profile}:{status}",
                       back_label=self.tr("Back"), next_label=self.tr("Next"))
        if nav:
            buttons.append(nav)
        # Back to menu
        buttons.append([InlineKeyboardButton(f"\U0001f4cb {self.tr('Channels')}", callback_data=f"chan_menu:{callback_profile}")])

        text = _md("\n".join(lines))
        markup = InlineKeyboardMarkup(buttons) if buttons else None
        return text, markup

    async def _channel_list(self, update: Update, store=None) -> None:
        s = store or self.video_store
        pid = getattr(s, 'profile_id', 'default')
        text, markup = self._render_channel_menu(store=s, profile_id=pid)
        await update.effective_message.reply_text(
            text, parse_mode=MD2, disable_web_page_preview=True,
            reply_markup=markup,
        )

    async def _cb_channel_filter(self, query, profile_id: str, status: str) -> None:
        """Handle Allowed/Blocked button press from channel menu."""
        _answer_bg(query)
        cs = self._child_store(profile_id)
        text, markup = self._render_channel_page(status, 0, store=cs, profile_id=profile_id)
        await _edit_msg(query, text, markup, disable_preview=True)

    async def _cb_channel_menu(self, query, profile_id: str = "default") -> None:
        """Handle back-to-menu button press."""
        _answer_bg(query)
        cs = self._child_store(profile_id)
        text, markup = self._render_channel_menu(store=cs, profile_id=profile_id)
        await _edit_msg(query, text, markup, disable_preview=True)

    async def _cb_channel_page(self, query, profile_id: str, status: str, page: int) -> None:
        """Handle channel list pagination."""
        _answer_bg(query)
        cs = self._child_store(profile_id)
        text, markup = self._render_channel_page(status, page, store=cs, profile_id=profile_id)
        await _edit_msg(query, text, markup, disable_preview=True)

    async def _cb_starter_prompt(self, query, choice: str) -> None:
        """Handle Yes/No from first-run welcome message."""
        _answer_bg(query, self.tr("Got it!") if choice == "no" else "")
        if choice == "yes":
            cs = self._child_store("default")
            text, markup = self._render_starter_message(store=cs, profile_id="default")
            await _edit_msg(query, text, markup, disable_preview=True)
        else:
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except Exception:
                pass

    def _channel_removal_target(self, cs, action: str, ch_name: str):
        """Resolve a callback target without changing any channel state."""
        ch_rows = cs.get_channels_with_ids(
            "allowed" if action == "unallow" else "blocked"
        )
        for row in ch_rows:
            if row[0].lower() == ch_name.lower():
                return row
        # A long callback may contain a truncated channel name.  Complete it
        # only when exactly one current channel matches.
        if len(ch_name.encode()) >= 40:
            matches = [row for row in ch_rows if row[0].lower().startswith(ch_name.lower())]
            if len(matches) == 1:
                return matches[0]
        # Preserve support for callbacks containing a handle or channel ID.
        for row in ch_rows:
            if ((row[2] and row[2].lower() == ch_name.lower())
                    or (row[1] and row[1] == ch_name)):
                return row
        return None

    def _channel_removal_row(self, cs, action: str, target):
        """Return the full row for a resolved legacy name/handle target."""
        if target is None:
            return None
        name, ch_id = target[0], target[1] or ""
        for row in cs.get_channel_rows_with_ids(
            "allowed" if action == "unallow" else "blocked"
        ):
            if (row["channel_name"].lower() == name.lower()
                    and (row["channel_id"] or "") == ch_id):
                return row
        return None

    def _channel_removal_prompt(self, action: str, name: str) -> str:
        if action == "unallow":
            return self.tr(
                "Remove **{channel}** from the allowlist? Videos from this channel will be deleted from the catalog.",
                channel=_esc(name),
            )
        return self.tr("Unblock **{channel}**?", channel=_esc(name))

    @staticmethod
    def _channel_confirmation_state(row: dict) -> tuple:
        return (
            row.get("id"), row.get("profile_id"), row.get("status"), row.get("channel_name"),
            row.get("channel_id"), row.get("handle"), row.get("category"), row.get("added_at"),
            row.get("status_version"),
        )

    async def _cb_channel_remove_by_id(self, query, action: str, row_id: int) -> None:
        """Ask for confirmation using an unambiguous, length-safe channel row ID."""
        row = self.video_store.get_channel_row_by_id(row_id)
        expected_status = "allowed" if action == "unallow" else "blocked"
        if row is None or row["status"] != expected_status:
            await query.answer(self.tr("Confirmation expired or invalid."))
            return
        name = row["channel_name"]
        token = self._new_confirmation(
            query.message.chat_id, "channel_remove",
            (action, row["profile_id"], name, row["channel_id"] or "", False,
             row_id, self._channel_confirmation_state(row)),
        )
        await _edit_msg(
            query, _md(self._channel_removal_prompt(action, name)),
            self._confirmation_keyboard(token), disable_preview=True,
        )

    async def _cb_channel_remove(self, query, action: str, profile_id: str, ch_name: str) -> None:
        """Ask for confirmation before unallow/unblock inline actions."""
        cs = self._child_store(profile_id)
        target = self._channel_removal_target(cs, action, ch_name)
        if target is None:
            _answer_bg(query, self.tr("Not found: {name}", name=ch_name))
            return
        name, ch_id = target[0], target[1] or ""
        row = self._channel_removal_row(cs, action, target)
        if row is None:
            _answer_bg(query, self.tr("Not found: {name}", name=ch_name))
            return
        token = self._new_confirmation(
            query.message.chat_id, "channel_remove",
            (action, profile_id, name, ch_id, False, row["id"], self._channel_confirmation_state(row)),
        )
        prompt = self._channel_removal_prompt(action, name)
        await _edit_msg(
            query, _md(prompt), self._confirmation_keyboard(token), disable_preview=True,
        )

    async def _apply_channel_remove(
        self, query, action: str, profile_id: str, ch_name: str, ch_id: str,
        command: bool = False, row_id: int | None = None, expected_state: tuple | None = None,
    ) -> None:
        """Apply a confirmed removal only if the original target is unchanged."""
        cs = self._child_store(profile_id)
        if row_id is not None:
            current = self.video_store.get_channel_row_by_id(row_id)
            if (current is None or current["profile_id"] != profile_id
                    or self._channel_confirmation_state(current) != expected_state):
                await query.answer(self.tr("Confirmation expired or invalid."))
                return
            name = current["channel_name"]
            ch_id = current["channel_id"] or ""
            removed = cs.remove_channel_row(row_id)
        else:
            target = self._channel_removal_target(cs, action, ch_name)
            if (target is None or target[0].lower() != ch_name.lower()
                    or (target[1] or "") != ch_id):
                _answer_bg(query, self.tr("Not found: {name}", name=ch_name))
                return
            name, ch_id = target[0], target[1] or ""
            removed = cs.remove_channel(name, channel_id=ch_id)
        if removed:
            deleted = 0
            if action == "unallow":
                deleted = cs.delete_channel_videos(name, channel_id=ch_id)
            if self.on_channel_change:
                self.on_channel_change(profile_id)
            _answer_bg(query, self.tr("Removed: {name}", name=name))
            if command:
                label = "Removed from allowlist" if action == "unallow" else "Unblocked"
                extra = self.tr(" Deleted {count} {word} from catalog.",
                                count=deleted, word=self.tr("video") if deleted == 1 else self.tr("videos")) if deleted else ""
                await _edit_msg(
                    query,
                    _md(self.tr("{label}: {channel}.{extra}", label=self.tr(label), channel=_esc(name), extra=extra)),
                    None,
                )
            else:
                await self._update_channel_list_message(query, profile_id=profile_id)
        else:
            _answer_bg(query, self.tr("Not found: {name}", name=name))

    async def _update_channel_list_message(self, query, profile_id: str = "default") -> None:
        """Refresh back to channel menu after unallow/unblock."""
        cs = self._child_store(profile_id)
        text, markup = self._render_channel_menu(store=cs, profile_id=profile_id)
        await _edit_msg(query, text, markup, disable_preview=True)
