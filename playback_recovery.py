"""Recover only positive, unique receipts from the bot's private staging chat."""
import secrets
import time


def install(db):
    db.execute("""CREATE TABLE IF NOT EXISTS playback_intents(
        original_id TEXT PRIMARY KEY, phase TEXT NOT NULL, marker TEXT UNIQUE NOT NULL,
        size INTEGER NOT NULL, started REAL NOT NULL, checks INTEGER DEFAULT 0)""")


def begin(db, original, phase, size, info=None):
    marker = 'stream-' + phase + ':' + secrets.token_hex(16)
    with db:
        db.execute('INSERT OR REPLACE INTO playback_intents VALUES (?,?,?,?,?,0)',
                   (original, phase, marker, size, time.time()))
        db.execute('UPDATE playback_cache SET state=? WHERE original_id=?',
                   ('staging' if phase=='source' else 'uploading', original))
        if info:
            db.execute('UPDATE playback_cache SET width=?,height=?,duration=? WHERE original_id=?',
                       (info['width'],info['height'],info['duration'],original))
    return marker


def acknowledge(db, original, phase, mid, recovered=False):
    field = 'stage_message' if phase=='source' else 'upload_message'
    with db:
        db.execute('DELETE FROM playback_intents WHERE original_id=?',(original,))
        db.execute(f"""UPDATE playback_cache SET {field}=?,state=?,error='',next_at=0,
                       attempts=max(0,attempts-?) WHERE original_id=?""",
                   (mid,'queued' if recovered else 'working',int(recovered),original))


async def reconcile(db, client, owner, anchor):
    pending = db.execute("""SELECT i.* FROM playback_intents i JOIN playback_cache p USING(original_id)
        WHERE p.state='review' AND i.checks<3 AND i.started>?""",(time.time()-86400,)).fetchall()
    if not pending:
        return
    messages = await client.get_messages(owner,ids=list(range(max(1,anchor-96),anchor)))
    for intent in pending:
        matches = [m for m in messages if m and m.out and m.is_private and m.chat_id==owner
                   and m.raw_text==intent['marker'] and m.document and m.document.size==intent['size']
                   and m.date.timestamp() >= intent['started']-30]
        if len(matches)==1:
            acknowledge(db,intent['original_id'],intent['phase'],matches[0].id,True)
            print('streaming recovered phase='+intent['phase'],flush=True)
        else:
            with db:
                db.execute('UPDATE playback_intents SET checks=checks+1 WHERE marker=?',(intent['marker'],))


def error_code(error):
    # Do not log Telegram exception text, file IDs, paths or media names.
    if isinstance(error, ValueError) and str(error) in {
        'SingleVideoRejected','AlbumRejected','StreamFlagMissing','MediaToolFailed',
        'PlayableUploadReceiptInvalid','PlayableReferenceMissing','StagedSourceMismatch',
        'PlayableCopyValidationFailed','SeekFailed','IncompleteSourceDownload','MissingUploadReceipt',
        'VideoTooLongForPlayableCopy','InvalidVideoGeometryOrDuration','UnsupportedVideoSourceType'}:
        return str(error)
    return type(error).__name__
