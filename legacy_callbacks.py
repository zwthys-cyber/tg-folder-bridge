"""Adapt previously issued Cloudflare buttons to native server handlers."""
from telegram import InlineKeyboardButton, InlineKeyboardMarkup


def native_data(data):
    parts = (data or '').split(':')
    if len(parts) != 2 or not parts[1]:
        return None
    kind, arg = parts
    if kind in {'list', 'favorites'} and arg.isdecimal():
        return ('bridge_catalog:' if kind == 'list' else 'bridge_favorites:') + arg
    if kind in {'open', 'view'}:
        return 'bridge_' + kind + ':' + arg + ':1'
    if kind in {'fav', 'unfav'}:
        return 'bridge_' + kind + ':' + arg
    if kind == 'notice' and arg in {'on', 'off', 'settings'}:
        return 'bridge_notice:' + arg
    return None


class View:
    def __init__(self, original, **overrides):
        self.original, self.overrides = original, overrides

    def __getattr__(self, name):
        return self.overrides[name] if name in self.overrides else getattr(self.original, name)


def adapted_update(update, data):
    query = update.callback_query
    message = query.message
    markup = getattr(message, 'reply_markup', None)
    if markup:
        rows = [[InlineKeyboardButton(button.text, callback_data=translated)
                 if (translated := native_data(button.callback_data)) else button
                 for button in row] for row in markup.inline_keyboard]
        message = View(message, reply_markup=InlineKeyboardMarkup(rows))
    return View(update, callback_query=View(query, data=data, message=message))
