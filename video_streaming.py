"""Separate, durable playable copies; source files and delivery receipts stay intact."""
import json
from pathlib import Path

MAX_UPLOAD = 1900 * 1024**2
VIDEO_SUFFIXES = {'.mp4', '.mkv', '.mov', '.avi', '.webm', '.m4v', '.ts', '.mpeg', '.mpg', '.wmv'}


def ensure_schema(db):
    from playback_policy import install_policy
    install_policy(db)
    db.execute('CREATE TABLE IF NOT EXISTS playback_control (key TEXT PRIMARY KEY,value REAL NOT NULL)')
    db.execute('''CREATE TABLE IF NOT EXISTS playback_cache (
        original_id TEXT PRIMARY KEY, state TEXT NOT NULL DEFAULT 'queued',
        size INTEGER NOT NULL, original_kind TEXT NOT NULL DEFAULT 'document',
        playable_id TEXT, width INTEGER, height INTEGER,
        duration REAL, attempts INTEGER NOT NULL DEFAULT 0, next_at REAL DEFAULT 0,
        priority REAL DEFAULT 0, stage_message INTEGER, upload_message INTEGER,
        error TEXT DEFAULT '', updated REAL DEFAULT 0)''')


def candidate(item):
    return item['kind'] in {'video','document'} and (item['kind'] == 'video' or item.get('source_kind') == 'video'
            or Path(item.get('source_name') or '').suffix.lower() in VIDEO_SUFFIXES)


def seed(db, items, priority=0):
    with db:
        for item in items:
            if candidate(item) and item.get('file_size'):
                db.execute('INSERT OR IGNORE INTO playback_cache(original_id,size,original_kind,priority) VALUES(?,?,?,?)',
                           (item['file_id'], item['file_size'], item['kind'], priority))
                if priority:
                    db.execute("UPDATE playback_cache SET priority=max(priority,?) WHERE original_id=? AND state='queued'",
                               (priority, item['file_id']))


def playable(db, item):
    if item['kind'] not in {'document','video'}:
        return item
    row = db.execute("SELECT playable_id,width,height,duration FROM playback_cache WHERE original_id=? AND state='ready'",
                     (item['file_id'],)).fetchone()
    if not row:
        return item
    result = dict(item, _original=item)
    result.update(file_id=row['playable_id'], kind='video', supports_streaming=True,
                  width=row['width'], height=row['height'], duration=int(row['duration']))
    return result


def status(db):
    return dict(db.execute('SELECT state,count(*) FROM playback_cache GROUP BY state'))


def recover(db):
    with db:
        db.execute("UPDATE playback_cache SET state='review',error='VerificationInterrupted' WHERE state='verifying'")
        db.execute("UPDATE playback_cache SET state='review',error='UploadReceiptUnknown' WHERE state='uploading'")
        db.execute("UPDATE playback_cache SET state='queued' WHERE state='working'")
        db.execute("UPDATE playback_cache SET state='failed',error='RetryBudgetExhausted' WHERE state='queued' AND attempts>=3")


def probe_info(raw):
    document = json.loads(raw)
    video = next(x for x in document['streams'] if x['codec_type'] == 'video')
    audios = [x for x in document['streams'] if x['codec_type'] == 'audio']
    duration = float(document['format'].get('duration') or video.get('duration') or 0)
    if duration <= 0 or int(video['width']) <= 0 or int(video['height']) <= 0:
        raise ValueError('InvalidVideoGeometryOrDuration')
    compatible = video.get('codec_name') == 'h264' and video.get('pix_fmt') == 'yuv420p'
    audio_ok = not audios or audios[0].get('codec_name') == 'aac'
    return dict(duration=duration, width=int(video['width']), height=int(video['height']),
                video_copy=compatible, audio_copy=audio_ok, copy=compatible and audio_ok)


def ffmpeg_command(source, target, info, size, *, force_transcode=False, threads=1):
    command = ['ffmpeg', '-nostdin', '-v', 'error', '-y', '-threads', '1', '-filter_threads', '1', '-protocol_whitelist','file', '-i', str(source),
               '-map', '0:v:0', '-map', '0:a:0?', '-sn', '-dn']
    if info['copy'] and size <= MAX_UPLOAD and not force_transcode:
        command += ['-c', 'copy']
    elif info.get('video_copy') and size <= MAX_UPLOAD and not force_transcode:
        command += ['-c:v','copy','-c:a','aac','-b:a','128k']
    else:
        # ABR caps long/large files below the bot's 2 GiB upload limit.
        bitrate = min(4_000_000, int(MAX_UPLOAD * 8 * .85 / info['duration']) - 128_000)
        if bitrate < 100_000:
            raise ValueError('VideoTooLongForPlayableCopy')
        command += ['-c:v', 'libx264', '-preset', 'veryfast', '-threads', str(threads),
                    '-pix_fmt', 'yuv420p', '-vf',
                    "scale=w='min(iw,1920)':h='min(ih,1080)':force_original_aspect_ratio=decrease:force_divisible_by=2",
                    '-b:v', str(bitrate), '-maxrate', str(bitrate), '-bufsize', str(bitrate*2),
                    ]
        command += ['-c:a','copy'] if info.get('audio_copy') and size <= MAX_UPLOAD else ['-c:a','aac','-b:a','128k']
    return command + ['-movflags', '+faststart', '-f', 'mp4', str(target)]


def faststart(path):
    """Inspect top-level MP4 boxes without loading the video into memory."""
    with Path(path).open('rb') as stream:
        length = Path(path).stat().st_size
        while stream.tell() + 8 <= length:
            start = stream.tell()
            size = int.from_bytes(stream.read(4), 'big'); kind = stream.read(4)
            header = 8
            if size == 1:
                size = int.from_bytes(stream.read(8), 'big'); header = 16
            if size == 0:
                size = length-start
            if size < header or start+size > length:
                return False
            if kind == b'moov':
                return True
            if kind == b'mdat':
                return False
            stream.seek(start+size)
    return False


def rejected(error):
    return any(key in str(error).lower() for key in (
        'wrong file identifier', 'file_id_invalid', 'file reference expired',
        'wrong type of the web page content', 'media_invalid', 'file_reference_expired',
        'video_content_type_invalid', 'wrong type of file', 'media_empty'))


def originals(db, group):
    with db:
        for item in group:
            if '_original' in item:
                db.execute("""UPDATE playback_cache SET state='review',error='DeliveryRejected'
                              WHERE original_id=? AND playable_id=?""",
                           (item['_original']['file_id'],item['file_id']))
    return [x.get('_original',x) for x in group]
