"""Private catalog projections. Shared snapshots never contain user state."""
import re
import time
import uuid
from datetime import datetime
from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as K
from telegram.ext import ApplicationHandlerStop
from catalog_ui import catalog_page
from menu_actions import menu_guard, retire_menu

MODES={'asc':'编号升序','count':'文件最多','size':'容量最大','new':'未浏览','missing':'未取回','recent':'最近浏览'}


def number(row):
    m=re.search(r'(\d+)\s*$',row.get('title') or '')
    return int(m[1]) if m else -1


def remember(store,uid,job):
    with store.db:
        store.db.execute('INSERT OR REPLACE INTO folder_visits VALUES(?,?,?)',(uid,job,time.time()))


def marks(store,uid):
    def ids(sql):
        return {x[0] for x in store.db.execute(sql,(uid,))}
    return (ids('SELECT job FROM favorites WHERE owner=?'),
            ids("SELECT job FROM deliveries WHERE owner=? AND state='complete'"),
            dict(store.db.execute('SELECT job,at FROM folder_visits WHERE owner=?',(uid,))))


def sizes(store):
    def load():
        return dict(store.db.execute("""SELECT f.job,sum(coalesce(e.size,a.size,0))
            FROM files f LEFT JOIN source_entries e ON e.job=f.job AND e.source_chat=f.source_chat
            AND e.source_message=f.source_message LEFT JOIN archive_entries a ON a.job=f.job
            AND f.source_chat='archive:'||f.job AND a.position=f.source_message GROUP BY f.job"""))
    return store._public_cache('sizes',load)


class PersonalCatalog:
    def personal_rows(self,uid,prefix):
        if prefix=='bridge_favorites':
            rows=self.favorite_rows(uid)
        elif prefix.startswith('bridge_search:'):
            session=self.search_sessions.get(prefix.split(':')[1])
            if not session or session[0]!=uid:
                raise ValueError('搜索已过期')
            rows=self.store.search_catalog(session[1],uid,owned=uid in self.owners)
        else:
            rows=self.store.catalog()
        rows=sorted(rows,key=number,reverse=True)
        if prefix.startswith('bridge_list:'):
            token=prefix.split(':')[1]
            if token in ('asc','count','size'):
                if token=='asc':
                    rows.sort(key=number)
                elif token=='count':
                    rows.sort(key=lambda x:x['file_count'],reverse=True)
                else:
                    totals=sizes(self.store)
                    rows.sort(key=lambda x:totals.get(x['id'],0),reverse=True)
            else:
                snap=getattr(self,'_lists',{}).get(token)
                if not snap or snap[0]!=uid:
                    raise ValueError('列表已过期，请重新打开')
                index={x['id']:x for x in rows}
                rows=[index[k] for k in snap[2] if k in index]
        return rows

    def new_list(self,uid,mode):
        if mode in ('asc','count','size'):
            return 'bridge_list:'+mode
        _,done,seen=marks(self.store,uid)
        rows=self.personal_rows(uid,'bridge_catalog')
        if mode=='recent':
            keys=[r['id'] for r in rows if r['id'] in seen]
            keys.sort(key=seen.get,reverse=True)
            keys=keys[:50]
        else:
            keys=[r['id'] for r in rows if r['id'] not in (seen if mode=='new' else done)]
        if not hasattr(self,'_lists'):
            self._lists={}
        if len(self._lists)>=256:
            self._lists.pop(next(iter(self._lists)))
        token=uuid.uuid4().hex[:12]
        self._lists[token]=(uid,mode,keys)
        return 'bridge_list:'+token

    def panel_text(self,uid,prefix='bridge_catalog',page=1):
        rows=self.personal_rows(uid,prefix)
        fav,done,seen=marks(self.store,uid)
        mode=''
        if prefix.startswith('bridge_list:'):
            token=prefix.split(':')[1]
            mode=token if token in MODES else self._lists[token][1]
        page=max(1,min(page,(len(rows)+9)//10))
        for i in range((page-1)*10,min(page*10,len(rows))):
            r=rows[i];k=r['id']
            stamp=r.get('source_created_at') or ''
            recent=stamp[:10]==datetime.now().date().isoformat()
            icon='⭐' if k in fav else '✅' if k in done else '👁' if k in seen else '🆕' if recent else '📁'
            extra=''
            if mode=='recent' and k in seen:
                extra=datetime.fromtimestamp(seen[k]).strftime(' · %m/%d %H:%M')
            elif mode=='size':
                extra=f" · {sizes(self.store).get(k,0)/1024**3:.2f} GB"
            rows[i]=dict(r,icon=icon,extra=extra)
        text,keyboard=catalog_page(rows,page,prefix,prefix=='bridge_favorites',ordered=True)
        lines=text.splitlines()
        if prefix=='bridge_catalog':
            stats=self.store.resource_stats()
            lines.insert(1,f"🖼 {stats['photos']:,} 张图片  ·  🎬 {stats['videos']:,} 个视频")
        if mode:
            lines[0]+=' · '+MODES[mode]
            if not rows:lines[-1]='暂无符合条件的文件夹'
        buttons=[list(line) for line in keyboard.inline_keyboard]
        if prefix=='bridge_favorites':
            buttons.pop()
        if mode and not any(b.callback_data.startswith('bridge_jump:') for line in buttons for b in line):
            buttons.append([B('📍 1/1 跳转',callback_data='bridge_jump:'+prefix)])
        buttons.append([B('🔍 搜索',callback_data='hub:search'),B('⭐ 收藏',callback_data='bridge_favorites:1'),
                        B('🕘 最近',callback_data='hub:recent')])
        tools=[B('排序与筛选',callback_data='hub:sort')]
        if prefix!='bridge_catalog' or page>1:
            tools.append(B('📁 全部',callback_data='bridge_catalog:1'))
        buttons.append(tools)
        if mode=='recent':
            buttons.append([B('清空最近浏览',callback_data='hub:confirm')])
        return '\n'.join(lines),K(buttons)

    def neighbors(self,uid,key,target):
        prefix=target.rsplit(':',1)[0]
        try:rows=self.personal_rows(uid,prefix)
        except ValueError:return []
        pos=next((i for i,r in enumerate(rows) if r['id']==key),None)
        if pos is None:return []
        return [B(label,callback_data=f"bridge_open:{rows[i]['id']}:1:{i//10+1}")
                for i,label in ((pos-1,'⬅️ 上一个'),(pos+1,'下一个 ➡️')) if 0<=i<len(rows)]

    @menu_guard
    async def hub_callback(self,update,context):
        q=update.callback_query
        if update.effective_chat.type!='private':raise ApplicationHandlerStop
        uid=update.effective_user.id
        action=q.data.split(':')[1]
        if action=='search':
            await q.answer('直接发送编号或关键词，例如 1095。',show_alert=True)
            raise ApplicationHandlerStop
        if action in ('sort','confirm'):
            if action=='sort':
                opts=[B('编号降序',callback_data='bridge_catalog:1')]+[B(v,callback_data='hub:'+k) for k,v in MODES.items() if k!='recent']
                keys=[opts[i:i+2] for i in range(0,len(opts),2)]
            else:
                keys=[[B('确认清空',callback_data='hub:clear'),B('取消',callback_data='hub:recent')]]
            await q.answer()
            await context.bot.send_message(uid,'选择排序或筛选方式' if action=='sort' else '清空你的浏览记录？未浏览标记也会重置。',reply_markup=K(keys))
            raise ApplicationHandlerStop
        if action=='clear':
            with self.store.db:self.store.db.execute('DELETE FROM folder_visits WHERE owner=?',(uid,))
            self._lists={k:v for k,v in getattr(self,'_lists',{}).items() if v[0]!=uid}
            action='recent'
        try:
            if q.data.startswith('bridge_list:'):
                prefix,raw=q.data.rsplit(':',1);page=int(raw)
            elif action in MODES:
                prefix=self.new_list(uid,action);page=1
            else:raise ValueError()
            text,keys=self.panel_text(uid,prefix,page)
        except ValueError:
            await q.answer('列表已过期，请发送 /start',show_alert=True)
            raise ApplicationHandlerStop
        await q.answer()
        if getattr(q.message,'photo',None):
            await context.bot.send_message(uid,text,reply_markup=keys)
            await retire_menu(self,context.bot,uid,q.message)
        elif q.message.text!=text or q.message.reply_markup!=keys:
            await q.edit_message_text(text,reply_markup=keys)
        raise ApplicationHandlerStop
