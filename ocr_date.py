"""Дата графіка з заголовка картинки ('... на 19.12.2026р.') через Windows OCR."""
import asyncio
import io
import re
from datetime import date

from PIL import Image

DATE_RE = re.compile(r"(\d{1,2})\s*[.,]\s*(\d{1,2})\s*[.,]\s*(20\d\d)")


async def _ocr(im):
    from winrt.windows.graphics.imaging import BitmapDecoder
    from winrt.windows.media.ocr import OcrEngine
    from winrt.windows.storage.streams import DataWriter, InMemoryRandomAccessStream

    buf = io.BytesIO()
    im.save(buf, "PNG")
    stream = InMemoryRandomAccessStream()
    writer = DataWriter(stream)
    writer.write_bytes(buf.getvalue())
    await writer.store_async()
    await writer.flush_async()
    stream.seek(0)
    decoder = await BitmapDecoder.create_async(stream)
    bitmap = await decoder.get_software_bitmap_async()
    engine = OcrEngine.try_create_from_user_profile_languages()
    if engine is None:
        raise RuntimeError("Windows OCR: немає мовного пакета")
    return (await engine.recognize_async(bitmap)).text


def image_date(image_bytes):
    """Дата з картинки або None."""
    im = Image.open(io.BytesIO(image_bytes)).convert("L")
    w, h = im.size
    # заголовок - верхня смуга; збільшуємо для точнішого розпізнавання
    top = im.crop((0, 0, w, max(int(h * 0.12), 40)))
    top = top.resize((top.width * 2, top.height * 2), Image.LANCZOS)
    text = asyncio.run(_ocr(top))
    m = DATE_RE.search(text)
    if not m:
        return None
    try:
        return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    except ValueError:
        return None


if __name__ == "__main__":
    import sys

    for p in sys.argv[1:]:
        print(p[-22:], image_date(open(p, "rb").read()))
