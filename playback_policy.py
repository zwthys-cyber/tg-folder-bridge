"""Small queue lookups and verified playback identities, shared by bot and worker."""
import os
import time


def install_policy(db):
    db.execute('CREATE TABLE IF NOT EXISTS playback_requests(job TEXT PRIMARY KEY, touched REAL)')
    db.execute('CREATE TABLE IF NOT EXISTS playback_new(job TEXT PRIMARY KEY, touched REAL)')
    db.execute('CREATE TABLE IF NOT EXISTS playback_identity(original_id TEXT PRIMARY KEY, doc TEXT, digest TEXT, mode TEXT)')
    for field in ('doc','digest'):
        db.execute(f'CREATE INDEX IF NOT EXISTS playback_by_{field} ON playback_identity({field})')


def next_video(db,now):
    # Priorities expire. No writes to all 18k queue rows on a folder visit.
    folders=db.execute("""SELECT job FROM (
        SELECT job,3 tier,touched at FROM playback_requests WHERE touched>?
        UNION ALL SELECT job,2,max(at) FROM folder_visits WHERE at>? GROUP BY job
        UNION ALL SELECT job,1,abs(touched) FROM playback_new WHERE abs(touched)>?
        UNION ALL SELECT job,0,count(*) FROM favorites GROUP BY job
        ) ORDER BY tier DESC,at DESC LIMIT 32""",(now-3600,now-1800,now-86400))
    for (job,) in folders:
        row=db.execute("""SELECT p.* FROM files f JOIN playback_cache p ON f.file_id=p.original_id
            JOIN jobs j ON j.id=f.job WHERE f.job=? AND j.catalog_hidden=0
            AND (j.state='complete' OR length(j.partial_notice)>0 OR j.audit_public=1)
            AND p.state='queued' AND p.next_at<=? AND p.attempts<3 ORDER BY p.size LIMIT 1""",
            (job,now)).fetchone()
        if row:return row
    return db.execute("""SELECT * FROM playback_cache WHERE state='queued' AND next_at<=?
        AND attempts<3 ORDER BY priority DESC,size LIMIT 1""",(now,)).fetchone()


def resources(available,load):
    if available < 1024**3:return 0,20
    if available < 1152*1024**2 or load >= 2.5:return 1,20
    if load >= 1.9:return 1,9
    return 2,3


def reuse(db,row,doc,digest=None):
    with db:
        db.execute('INSERT OR REPLACE INTO playback_identity VALUES(?,?,?,NULL)',
                   (row['original_id'],doc,digest))
        match=db.execute("""SELECT p.playable_id,p.width,p.height,p.duration FROM playback_identity i
            JOIN playback_cache p USING(original_id) WHERE (i.doc=? OR i.digest=?) AND p.size=?
            AND i.mode IN ('native','remux','audio','verified_copy') AND p.state='ready' AND p.playable_id IS NOT NULL LIMIT 1""",(doc,digest,row['size'])).fetchone()
        if not match:return False
        db.execute("""UPDATE playback_cache SET state='ready',playable_id=?,width=?,height=?,duration=?,
            updated=?,error='' WHERE original_id=?""",(*match,time.time(),row['original_id']))
        db.execute("UPDATE playback_identity SET mode='verified_copy' WHERE original_id=?",(row['original_id'],))
        return True


def paused(db):
    return bool(db.execute("SELECT 1 FROM playback_control WHERE key='paused' AND value=1").fetchone())


def report(db):
    from video_streaming import status
    counts=status(db)
    total=sum(counts.values())
    ready=counts.get('ready',0)
    now=time.time()
    speed=db.execute("SELECT count(*) FROM playback_cache WHERE state IN ('ready','original') AND updated>?",(now-3600,)).fetchone()[0]
    modes=dict(db.execute("""SELECT mode,count(*) FROM playback_identity JOIN playback_cache USING(original_id)
        WHERE state='ready' GROUP BY mode"""))
    lines=['视频处理中心',f'已就绪 {ready:,} / {total:,}（{100*ready/max(1,total):.2f}%）',
           f"仅发原件 {counts.get('original',0):,} · 保留原画质",
           f"排队 {counts.get('queued',0):,} · 待核查 {counts.get('review',0)} · 失败 {counts.get('failed',0)}",
           f"原生复用 {modes.get('native',0)} · 重复复用 {modes.get('verified_copy',0)} · 仅转音频 {modes.get('audio',0)}",
           f'近一小时完成 {speed} 个']
    active=sum(counts.get(k,0) for k in ('working','staging','uploading','verifying'))
    lines.append(f'处理中 {active} · 系统负载 {os.getloadavg()[0]:.2f}')
    control=dict(db.execute('SELECT key,value FROM playback_control'))
    if paused(db):lines.append('已请求暂停，当前视频完成后生效')
    elif now-control.get('heartbeat',0)>120:lines.append('后台状态待确认')
    else:
        lines.append(f"最近调度 · {int(control.get('threads',0))} 线程 · 可用内存 {int(control.get('free_mb',0))} MB")
        if speed:lines.append(f"按近一小时速度，排队部分约需 {counts.get('queued',0)/speed/24:.1f} 天")
    lines.extend(f'{r[0]} · {r[1]} · {r[2]} 个' for r in db.execute("""SELECT state,error,count(*) FROM playback_cache
        WHERE state IN ('failed','review') GROUP BY state,error ORDER BY count(*) DESC LIMIT 8"""))
    return '\n'.join(lines)
