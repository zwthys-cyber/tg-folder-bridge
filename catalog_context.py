"""Keep a folder card linked to the exact list page that opened it."""
import re


def safe_return_target(value):
    if isinstance(value, str) and re.fullmatch(
            r'bridge_(?:catalog|favorites|list:[A-Za-z0-9_]{1,16}):[1-9][0-9]{0,5}|'
            r'bridge_search:[A-Za-z0-9_-]{1,24}:[1-9][0-9]{0,5}', value):
        return value
    return 'bridge_catalog:1'


def return_label(target):
    if target.startswith('bridge_list:'):
        return '返回筛选列表'
    if target.startswith('bridge_favorites:'):
        return '返回收藏列表'
    if target.startswith('bridge_search:'):
        return '返回搜索结果'
    return '返回第 '+target.split(':')[-1]+' 页'


def origin_target(message, uid=None, search_sessions=None):
    text = getattr(message, 'text', None) or getattr(message, 'caption', None) or ''
    markup = getattr(message, 'reply_markup', None)
    buttons = [button for row in (markup.inline_keyboard if markup else []) for button in row]
    page = re.search(r'第\s*([1-9][0-9]{0,5})\s*/\s*[0-9]+\s*页', text)
    if page and text.startswith(('📁 文件夹列表', '⭐ 我的收藏', '搜索：')):
        for button in buttons:
            data=getattr(button,'callback_data',None) or ''
            if data.startswith('bridge_jump:bridge_list:'):
                return safe_return_target(data.split(':',1)[1]+':'+page[1])
        prefix = 'bridge_favorites' if text.startswith('⭐ 我的收藏') else 'bridge_catalog'
        if text.startswith('搜索：'):
            prefix = None
            for button in buttons:
                data = getattr(button, 'callback_data', None) or ''
                if data.startswith('bridge_jump:bridge_search:'):
                    prefix = data.split(':', 1)[1]
                    break
                if data.startswith('bridge_search:'):
                    prefix = data.rsplit(':', 1)[0]
            if prefix is None:
                query = text[3:].split('\n\n📁 文件夹列表', 1)[0]
                prefix = next(('bridge_search:' + token for token, session in (search_sessions or {}).items()
                               if session[0] == uid and session[1] == query), None)
            if prefix is None:
                return 'bridge_catalog:1'
        return safe_return_target(prefix + ':' + page[1])
    for button in buttons:
        if re.fullmatch(r'(?:📁 )?返回第 [0-9]+ 页',button.text):
            return safe_return_target(getattr(button,'callback_data',None))
        if button.text.removeprefix('📁 ') in {'返回筛选列表','文件夹列表', '返回收藏列表', '返回搜索结果'}:
            return safe_return_target(getattr(button, 'callback_data', None))
    return 'bridge_catalog:1'
