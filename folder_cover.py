"""Small display cover from the first image; originals are never modified."""
import asyncio
import io
import warnings
from pathlib import Path


def jpeg_cover(data):
    from PIL import Image, ImageOps
    from pillow_heif import register_heif_opener
    register_heif_opener()
    with warnings.catch_warnings():
        warnings.simplefilter('error', Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(data)) as source:
            if source.width * source.height > 40_000_000:
                raise ValueError('Cover exceeds pixel budget')
            image = ImageOps.exif_transpose(source)
            image.thumbnail((1600, 1600))
            output = io.BytesIO()
            image.convert('RGB').save(output, 'JPEG', quality=82, optimize=True)
    result = output.getvalue()
    if len(result) > 2*1024**2:
        raise ValueError('Cover exceeds byte budget')
    return result


async def image_cover(bot, items):
    for item in items:
        suffix = Path(item.get('source_name') or '').suffix.lower()
        is_image = (item.get('source_kind') == 'photo' or item['kind'] == 'photo'
                    or suffix in {'.jpg', '.jpeg', '.png', '.heic', '.heif', '.webp'})
        if not is_image:
            continue
        if item.get('preview_file_id'):
            return item['preview_file_id']
        if item['kind'] == 'photo':
            return item['file_id']
        # Saved images can be documents. A document file_id cannot be used
        # with sendPhoto, so upload a bounded JPEG display copy once.
        if item.get('file_size') is None or item['file_size'] > 20*1024**2:
            raise ValueError('Cover source exceeds download budget')
        file = await bot.get_file(item['file_id'], read_timeout=60)
        if file.file_size is None or file.file_size > 20*1024**2:
            raise ValueError('Cover source exceeds download budget')
        buffer = io.BytesIO()
        await file.download_to_memory(buffer, read_timeout=60)
        if buffer.tell() > 20*1024**2:
            raise ValueError('Cover source exceeds download budget')
        return await asyncio.to_thread(jpeg_cover, buffer.getvalue())
    return None


async def image_covers(bot, items, cached=None, first_photo=None, limit=2):
    """Return distinct source images in order, reusing this bot's photo cache."""
    cached = cached or {}
    result, seen = [], set()
    for item in items:
        suffix = Path(item.get('source_name') or '').suffix.lower()
        if not (item.get('source_kind') == 'photo' or item['kind'] == 'photo'
                or suffix in {'.jpg', '.jpeg', '.png', '.heic', '.heif', '.webp'}):
            continue
        source = item['file_id']
        if source in seen:
            continue
        seen.add(source)
        try:
            photo = cached.get(source)
            if not photo and not cached and len(seen) == 1:
                photo = first_photo
            photo = photo or await image_cover(bot, [item])
            if photo:
                result.append((source, photo))
        except Exception as error:
            print('预览图暂不可用：' + type(error).__name__, flush=True)
        if len(result) >= limit:
            break
    if not result and first_photo:
        result.append((None, first_photo))
    return result


def image_sources(items):
    seen = set()
    for item in items:
        suffix = Path(item.get('source_name') or '').suffix.lower()
        if (item.get('source_kind') == 'photo' or item['kind'] == 'photo'
                or suffix in {'.jpg', '.jpeg', '.png', '.heic', '.heif', '.webp'}):
            if item['file_id'] not in seen:
                seen.add(item['file_id'])
                yield item


def horizontal_cover(first, second):
    from PIL import Image, ImageOps
    images = []
    for data in (first, second):
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as source:
                if source.width * source.height > 40_000_000:
                    raise ValueError('Preview exceeds pixel budget')
                image = ImageOps.exif_transpose(source).convert('RGB')
                image.thumbnail((1600, 1600))
                images.append(image)
    gap = 8
    ratios = [image.width / image.height for image in images]
    height = max(1, min(*(image.height for image in images), int((2560-gap)/sum(ratios))))
    widths = [max(1, round(ratio*height)) for ratio in ratios]
    canvas = Image.new('RGB', (sum(widths)+gap, height), (18,18,18))
    left = 0
    for image, width in zip(images, widths):
        canvas.paste(image.resize((width,height),Image.Resampling.LANCZOS), (left,0))
        left += width + gap
    canvas.thumbnail((2560,1600))
    for quality in (88,82,74):
        output=io.BytesIO();canvas.save(output,'JPEG',quality=quality,optimize=True)
        if output.tell() <= 2*1024**2:
            return output.getvalue()
    raise ValueError('Combined preview exceeds byte budget')


async def horizontal_image_cover(bot, covers):
    async def data(photo):
        if isinstance(photo, bytes):
            return photo
        remote = await bot.get_file(photo, read_timeout=60)
        if remote.file_size is None or remote.file_size > 20*1024**2:
            raise ValueError('Preview source exceeds byte budget')
        output=io.BytesIO()
        await remote.download_to_memory(output, read_timeout=60)
        if output.tell() > 20*1024**2:
            raise ValueError('Preview source exceeds byte budget')
        return output.getvalue()
    first,second=await asyncio.gather(*(data(photo) for _,photo in covers[:2]))
    return await asyncio.to_thread(horizontal_cover,first,second)
