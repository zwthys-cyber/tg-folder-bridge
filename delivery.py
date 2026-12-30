"""Durable background delivery of one whole folder, using this bot's file_ids."""
import asyncio
import contextlib
import json
import os
import time
from telegram import InlineKeyboardButton as Button, InlineKeyboardMarkup as Keyboard
from telegram import InputMediaPhoto, InputMediaVideo, InputMediaDocument
from telegram.error import RetryAfter, BadRequest, Forbidden
from telegram.ext import ApplicationHandlerStop
from video_streaming import playable, originals, rejected as media_rejected
from catalog_ui import folder_details, favorite_button
from menu_actions import menu_guard, retire_menu
from delivery_pacing import DeliveryPacer
from catalog_context import safe_return_target, return_label


class DeliveryPaused(Exception):
    pass


def display_order(items):
    """Stable display-only partition; source metadata and existing plans stay intact."""
    def key(item):
        return 0 if item['kind']=='document' else (2 if item['kind']=='video' else 1)
    return sorted(items,key=key)


def batches(items):
    result=[]
    for item in items:
        family=item['kind']
        previous=result[-1][0]['kind'] if result else None
        if (not result or len(result[-1])>=10 or family!=previous
                or family not in {'photo','video','document'}):
            result.append([])
        result[-1].append(item)
    return result


class WholeDelivery:
    def delivery_concurrency(self):
        return max(1, min(8, int(os.getenv('DELIVERY_CONCURRENCY', '3'))))

    def delivery_event(self):
        if not hasattr(self, '_delivery_event'):
            self._delivery_event = asyncio.Event()
        return self._delivery_event

    def wake_deliveries(self):
        self.delivery_event().set()

    async def wait_delivery_budget(self, owner, intent):
        if not hasattr(self, '_delivery_pacer'):
            self._delivery_pacer = DeliveryPacer()
        await self._delivery_pacer.acquire(owner, intent)

    def delivery(self,sid,uid=None):
        row=self.store.db.execute('SELECT * FROM deliveries WHERE id=?',(sid,)).fetchone()
        return dict(row) if row and (uid is None or row['owner']==uid) else None

    def delivery_state(self,sid,state,pending=None,error=''):
        with self.store.db:
            if pending is None:
                self.store.db.execute('UPDATE deliveries SET state=?,error=? WHERE id=?',(state,error,sid))
            else:
                self.store.db.execute('UPDATE deliveries SET state=?,pending=?,error=? WHERE id=?',
                                      (state,json.dumps(pending) if pending else '',error,sid))
        if state == 'queued':
            self.wake_deliveries()

    def delivery_keys(self,row):
        sid=row['id'];job=self.store.get(row['job'])
        keys=[]
        if row['state'] in ('queued','running'):
            keys.append([Button('⏸ 暂停发送',callback_data=f'bridge_delivery:{sid}:stop')])
        if row['state']=='paused':
            keys.append([Button('▶️ 继续发送',callback_data=f'bridge_delivery:{sid}:resume')])
        elif row['state']=='uncertain':
            keys += [[Button('确认上一批已收到',callback_data=f'bridge_delivery:{sid}:received')],
                     [Button('确认未收到，重发上一批',callback_data=f'bridge_delivery:{sid}:retry')]]
        if job:
            keys.append([Button('📁 文件夹详情',callback_data=f"bridge_open:{job['id']}:1"),
                         favorite_button(job,self.store.is_favorite(row['owner'],job['id']))])
        target = safe_return_target(row.get('return_to'))
        if row['state']=='complete' and hasattr(self,'neighbors'):
            adjacent=self.neighbors(row['owner'],row['job'],target)
            if adjacent:keys.append(adjacent)
        keys.append([Button('📁 ' + return_label(target),callback_data=target)])
        return Keyboard(keys)

    async def delivery_status(self,bot,row):
        plan=json.loads(row['plan']);progress=self.store.view(row['id'],row['owner'])
        received=progress.received_count(plan)
        state={'queued':'已排队','running':'正在连续发送','stopping':'当前一批结束后停止',
               'paused':'已停止发送','uncertain':'上一批发送结果未确认','complete':'内容已发送完成'}.get(row['state'],row['state'])
        job=self.store.get(row['job']) or {}
        text=f"{job.get('title') or row['job']}\n{state}\n已确认发送 {received} / {len(plan)} 个文件"
        if row['state']=='uncertain':
            pending=json.loads(row['pending']) if row['pending'] else {}
            count=len(pending.get('items',[]))
            text+=f'\n请先检查聊天中的上一批（{count} 个媒体文件），确认后选择下方操作。' if count else '\n请检查上一条详情或完成提示是否收到，再选择下方操作。'
        elif row.get('error')=='RejectedMedia':
            text+='\n部分文件被 Telegram 拒绝，其他文件已发送。重试只会补发未确认的文件。'
        elif row.get('error'):
            text+='\n有内容暂时无法发送，可稍后继续或联系管理员。'
        result=await bot.send_message(row['owner'],text,reply_markup=self.delivery_keys(row))
        if row['state']=='queued' and isinstance(getattr(result,'message_id',None),int):
            self.store.db.execute('INSERT OR REPLACE INTO delivery_meters VALUES(?,?)',(row['id'],result.message_id))
            self.store.db.commit()

    async def queue_whole_folder(self,bot,uid,job,origin,return_to='bridge_catalog:1'):
        if not self.can_view(job,uid):
            await bot.send_message(uid,'文件夹尚未就绪或已移除。')
            return
        if job['state']!='complete' and not (job.get('audit_public') or job.get('partial_notice')):
            await bot.send_message(uid,'这个文件夹还在导入，完成后即可发送全部内容。')
            return
        existing=self.store.db.execute("SELECT * FROM deliveries WHERE owner=? AND job=? AND "
            "(origin=? OR state IN ('queued','running','stopping','paused','uncertain')) ORDER BY rowid DESC LIMIT 1",
            (uid,job['id'],origin)).fetchone()
        if existing:
            row=dict(existing)
            if row['state']=='paused':
                self.delivery_state(row['id'],'queued',pending={})
                row=self.delivery(row['id'],uid)
            await self.delivery_status(bot,row)
            return True
        busy=self.store.db.execute("SELECT * FROM deliveries WHERE owner=? AND state IN ('queued','running','stopping') LIMIT 1",(uid,)).fetchone()
        if busy:
            await bot.send_message(uid,'已有文件夹正在发送，请等待完成后再打开另一个。',
                                   reply_markup=self.delivery_keys(dict(busy)))
            return
        fields=('job','source_chat','source_message','file_id','kind','caption','source_kind','file_size','source_name')
        plan=[{key:item.get(key) for key in fields} for item in display_order(self.store.files(job['id']))]
        progress=self.store.start_view(uid,job['id'])
        with self.store.db:
            self.store.db.execute('INSERT OR REPLACE INTO playback_requests VALUES(?,?)',(job['id'],time.time()))
            self.store.db.execute('INSERT INTO deliveries(id,owner,job,origin,state,plan,return_to) VALUES(?,?,?,?,?,?,?)',
                                  (progress.id,uid,job['id'],origin,'queued',json.dumps(plan),safe_return_target(return_to)))
        self.wake_deliveries()
        ahead=self.store.db.execute("SELECT count(*) FROM deliveries WHERE id<>? AND state IN ('queued','running','stopping')",(progress.id,)).fetchone()[0]
        if ahead >= self.delivery_concurrency():
            await self.delivery_status(bot,self.delivery(progress.id,uid))
        return True

    def recover_deliveries(self):
        with self.store.db:
            self.store.db.execute("UPDATE deliveries SET state='uncertain' WHERE pending<>'' AND state IN ('running','stopping')")
            self.store.db.execute("UPDATE deliveries SET state='paused' WHERE state='stopping' AND pending=''")
            self.store.db.execute("UPDATE deliveries SET state='queued' WHERE state='running' AND pending=''")

    async def delivery_call(self,row,call):
        sid=row['id']
        while True:
            current=self.delivery(sid)
            if current['state']=='stopping':
                self.delivery_state(sid,'paused',pending={})
                raise DeliveryPaused
            try:
                return await call()
            except RetryAfter as error:
                # Explicit rejection: no media was accepted, so this retry is safe.
                self.delivery_state(sid,self.delivery(sid)['state'],pending={})
                delay=error.retry_after
                seconds=delay.total_seconds() if hasattr(delay,'total_seconds') else float(delay)
                await asyncio.sleep(seconds+1)
                if self.delivery(sid)['state']=='stopping':
                    self.delivery_state(sid,'paused',pending={})
                    raise DeliveryPaused
                await self.wait_delivery_budget(row['owner'], row['_intent'])
                if self.delivery(sid)['state']=='stopping':
                    self.delivery_state(sid,'paused',pending={})
                    raise DeliveryPaused
                # Restore intent immediately before the next network attempt.
                self.delivery_state(sid,'running',pending=row['_intent'])

    async def delivery_step(self,row,pending,call,accepted):
        sid=row['id']
        if self.delivery(sid)['state']=='stopping':raise DeliveryPaused
        await self.wait_delivery_budget(row['owner'], pending)
        if self.delivery(sid)['state']=='stopping':raise DeliveryPaused
        self.delivery_state(sid,'running',pending=pending)
        row['_intent']=pending
        await self.delivery_call(row,call)
        # Receipt and cleared intent commit together. A crash before this point is uncertain.
        with self.store.db:
            accepted()
            state='paused' if self.delivery(sid)['state']=='stopping' else 'running'
            self.store.db.execute("UPDATE deliveries SET pending='',state=? WHERE id=?",(state,sid))
        if state=='paused':raise DeliveryPaused

    async def send_delivery_batch(self,bot,uid,items):
        if len(items)>1:
            media_types={'photo':InputMediaPhoto,'video':InputMediaVideo,'document':InputMediaDocument}
            return await bot.send_media_group(chat_id=uid,media=[media_types[x['kind']](
                media=x['file_id'],caption=(x.get('caption') or '')[:1024],parse_mode=None, **({'supports_streaming':True} if '_original' in x else {})) for x in items])
        item=items[0];kind=item['kind']
        kwargs={'chat_id':uid,kind:item['file_id']}
        if '_original' in item:kwargs['supports_streaming']=True
        if kind!='video_note':kwargs.update(caption=(item.get('caption') or '')[:1024],parse_mode=None)
        return await getattr(bot,'send_'+kind)(**kwargs)

    def accepted_delivery_intent(self,row,pending):
        kind=pending['kind']
        # Use SQL here so the caller controls a single transaction with intent clearing.
        if kind=='detail':
            if row.get('_meter'):
                self.store.db.execute('INSERT OR REPLACE INTO delivery_meters VALUES(?,?)',(row['id'],row['_meter']))
            self.store.db.execute('UPDATE view_sessions SET detail_sent=1,sent_messages=sent_messages+1 WHERE id=? AND detail_sent=0',(row['id'],))
        elif kind=='media':
            items=pending['items']
            self.store.db.executemany('INSERT OR IGNORE INTO view_receipts VALUES(?,?,?)',
                [(row['id'],x['source_chat'],x['source_message']) for x in items])
            self.store.db.execute('UPDATE view_sessions SET sent_messages=sent_messages+? WHERE id=?',(len(items),row['id']))

    async def update_meter(self,bot,row,job,plan,progress,final=False):
        mid=row.get('_meter')
        if not mid or (not final and time.monotonic()-row.get('_tick',0)<3):
            return
        row['_tick']=time.monotonic()
        count=progress.received_count(plan)
        percent=count*100//max(1,len(plan))
        bar='▰'*(percent//10)+'▱'*(10-percent//10)
        label='✅ 已发送' if final and count==len(plan) else '⏸ 已暂停' if final else '正在发送'
        text=f"{job.get('title') or job['id']}\n{bar}  {percent}%\n{label} {count} / {len(plan)} · 剩余 {len(plan)-count}"
        keys=None if final else Keyboard([[Button('⏸ 暂停发送',callback_data=f"bridge_delivery:{row['id']}:stop")]])
        try:
            await bot.edit_message_text(chat_id=row['owner'],message_id=mid,text=text,reply_markup=keys)
        except RetryAfter as exc:
            delay=exc.retry_after
            row['_tick']+=delay.total_seconds() if hasattr(delay,'total_seconds') else float(delay)
        except Exception as exc:
            print('进度显示更新失败：'+type(exc).__name__,flush=True)

    async def execute_delivery(self,row):
        sid,uid=row['id'],row['owner'];job=self.store.get(row['job']);bot=self.app.bot
        if not self.can_view(job,uid):
            self.delivery_state(sid,'paused',pending={},error='FolderUnavailable')
            return
        plan=json.loads(row['plan']);progress=self.store.view(sid,uid)
        self.delivery_state(sid,'running')
        meter=self.store.db.execute('SELECT mid FROM delivery_meters WHERE session=?',(sid,)).fetchone()
        if meter and progress.details_sent:
            row['_meter']=meter[0]
        try:
            if not progress.details_sent:
                pending={'kind':'detail'}
                async def send_detail():
                    keys=Keyboard([[Button('⏸ 暂停发送',callback_data=f'bridge_delivery:{sid}:stop')]])
                    result=await bot.send_message(uid,folder_details(job,plan)+f'\n▱▱▱▱▱▱▱▱▱▱  0% · 0 / {len(plan)}',reply_markup=keys)
                    mid=getattr(result,'message_id',None)
                    if isinstance(mid,int):
                        row['_meter']=mid
                        row['_tick']=time.monotonic()
                await self.delivery_step(row,pending,send_detail,
                                         lambda:self.accepted_delivery_intent(row,pending))
            received={tuple(r) for r in self.store.db.execute('SELECT source_chat,source_message FROM view_receipts WHERE session=?',(sid,))}
            remaining=[x for x in plan if (x['source_chat'],x['source_message']) not in received]
            remaining=[playable(self.store.db,x) for x in remaining]
            rejected = 0
            groups = list(reversed(batches(remaining)))
            while groups:
                group = groups.pop()
                pending = {'kind':'media','items':group}
                try:
                    await self.delivery_step(row,pending,lambda:self.send_delivery_batch(bot,uid,group),
                                             lambda:self.accepted_delivery_intent(row,pending))
                    if groups:
                        await self.update_meter(bot,row,job,plan,progress)
                except BadRequest as error:
                    # Only split explicit media rejections. A timeout may have
                    # delivered the album and must retain its uncertain intent.
                    if not media_rejected(error):
                        raise
                    current = self.delivery(sid)
                    self.delivery_state(sid,current['state'],pending={})
                    if current['state']=='stopping':
                        raise DeliveryPaused
                    if any('_original' in x for x in group):
                        groups.extend(reversed(batches(originals(self.store.db,group))))
                    elif len(group)>1:
                        mid=len(group)//2
                        groups.extend((group[mid:],group[:mid]))
                    else:
                        rejected+=1
            await self.update_meter(bot,row,job,plan,progress,final=True)
            if rejected:
                self.delivery_state(sid,'paused',pending={},error='RejectedMedia')
                await self.delivery_status(bot,self.delivery(sid))
                return
            pending={'kind':'footer'}
            await self.delivery_step(row,pending,lambda:bot.send_message(uid,
                f'✅ 文件夹内容发送完成\n\n共发送 {progress.message_count} 条消息',
                reply_markup=self.delivery_keys(dict(row,state='complete'))),lambda:None)
            self.delivery_state(sid,'complete',pending={})
        except DeliveryPaused:
            await self.update_meter(bot,row,job,plan,progress,final=True)
            self.delivery_state(sid,'paused',pending={})
            await self.delivery_status(bot,self.delivery(sid))
        except asyncio.CancelledError:
            current=self.delivery(sid)
            self.delivery_state(sid,'uncertain' if current['pending'] else ('paused' if current['state']=='stopping' else 'queued'))
            raise
        except (BadRequest,Forbidden) as error:
            self.delivery_state(sid,'paused',pending={},error=type(error).__name__)
            print('连续发送暂停：'+type(error).__name__,flush=True)
            if not isinstance(error,Forbidden):
                await self.delivery_status(bot,self.delivery(sid))
        except Exception as error:
            current=self.delivery(sid)
            self.delivery_state(sid,'uncertain' if current['pending'] else 'paused',error=type(error).__name__)
            print('连续发送暂停：'+type(error).__name__,flush=True)
            with contextlib.suppress(Exception):
                await self.delivery_status(bot,self.delivery(sid))

    async def run_delivery(self, row):
        try:
            await self.execute_delivery(row)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            current = self.delivery(row['id'])
            self.delivery_state(row['id'], 'uncertain' if current['pending'] else 'paused',
                                error=type(error).__name__)
            print('连续发送状态通知失败：'+type(error).__name__, flush=True)

    async def delivery_loop(self):
        self.recover_deliveries()
        event = self.delivery_event()
        active = {}
        try:
            while True:
                event.clear()
                for sid, (owner, task) in list(active.items()):
                    if task.done():
                        await task
                        del active[sid]
                owners = {owner for owner, _ in active.values()}
                rows = self.store.db.execute("SELECT * FROM deliveries WHERE state='queued' ORDER BY rowid").fetchall()
                for row in rows:
                    if len(active) >= self.delivery_concurrency():
                        break
                    if row['owner'] in owners:
                        continue
                    with self.store.db:
                        claimed = self.store.db.execute("UPDATE deliveries SET state='running' WHERE id=? AND state='queued'",
                                                        (row['id'],)).rowcount
                    if not claimed:
                        continue
                    task = asyncio.create_task(self.run_delivery(dict(row)))
                    active[row['id']] = (row['owner'], task)
                    owners.add(row['owner'])
                    task.add_done_callback(lambda completed: event.set())
                # Queue writes and completed deliveries wake this immediately.
                await event.wait()
        finally:
            tasks = [task for _, task in active.values()]
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

    @menu_guard
    async def delivery_callback(self,update,context):
        query=update.callback_query
        parts=query.data.split(':')
        row=self.delivery(parts[1],update.effective_user.id) if len(parts)==3 else None
        if update.effective_chat.type!='private' or not row:
            await query.answer('此发送任务不可用',show_alert=True)
            raise ApplicationHandlerStop
        action=parts[2]
        if action=='stop':
            if row['state']=='queued':self.delivery_state(row['id'],'paused',pending={})
            elif row['state']=='running':self.delivery_state(row['id'],'stopping')
        elif action=='resume' and row['state']=='paused':
            self.delivery_state(row['id'],'queued',pending={})
        elif action in {'received','retry'} and row['state']=='uncertain':
            pending=json.loads(row['pending']) if row['pending'] else {}
            with self.store.db:
                if action=='received' and pending:self.accepted_delivery_intent(row,pending)
                state='complete' if action=='received' and pending.get('kind')=='footer' else 'queued'
                self.store.db.execute("UPDATE deliveries SET state=?,pending='' WHERE id=?",(state,row['id']))
        self.wake_deliveries()
        await query.answer()
        await self.delivery_status(context.bot,self.delivery(row['id']))
        await retire_menu(self,context.bot,update.effective_chat.id,query.message)
        raise ApplicationHandlerStop
