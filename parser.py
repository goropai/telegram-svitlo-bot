"""Розбір картинки з графіком відключень (6 черг x 2 підчерги, колонки по 30 хв)."""
import io
from datetime import time

from PIL import Image

SLOTS_PER_DAY = 96  # по 15 хв
ROWS = 12  # 6 черг * 2 підчерги
DARK = 90


def _is_dark(p):
    return p[0] < DARK and p[1] < DARK and p[2] < DARK


def _is_colored(p):
    mx, mn = max(p), min(p)
    return mx - mn > 50 or mx < 200 and mx - mn > 25


def _clusters(flags):
    """Індекси початків/кінців груп True поспіль -> список середин."""
    out, start = [], None
    for i, f in enumerate(flags + [False]):
        if f and start is None:
            start = i
        elif not f and start is not None:
            out.append((start + i - 1) / 2)
            start = None
    return out


def _merge(lines, gap):
    out = []
    for v in lines:
        if out and v - out[-1][-1] < gap:
            out[-1].append(v)
        else:
            out.append([v])
    return [sum(g) / len(g) for g in out]


def _find_grid(im):
    w, h = im.size
    px = im.load()
    # Вертикальні лінії: темні майже на всю висоту даних (не заголовка).
    y0, y1 = int(h * 0.30), int(h * 0.98)
    col_dark = [sum(_is_dark(px[x, y]) for y in range(y0, y1)) > (y1 - y0) * 0.8 for x in range(w)]
    vlines = _clusters(col_dark)
    gaps = [b - a for a, b in zip(vlines, vlines[1:])]
    if len(gaps) < 24:
        raise ValueError("не знайшов вертикальні лінії таблиці")
    # Годинні лінії йдуть рівним кроком; рамки/межі підписів - ні.
    d = sorted(gaps)[len(gaps) // 2]
    chain = [i for i, g in enumerate(gaps) if abs(g - d) < d * 0.05]
    left, right = vlines[chain[0]], vlines[chain[-1] + 1]
    if abs((right - left) / 24 - d) > d * 0.05:
        raise ValueError("сітка часу має неочікуваний розмір")
    # Горизонтальні лінії всередині сітки часу; подвійні межі черг зливаємо в одну.
    x0, x1 = int(left + (right - left) * 0.01), int(left + (right - left) * 0.99)
    row_dark = [
        sum(_is_dark(px[x, y]) for x in range(x0, x1, 3)) > (x1 - x0) / 3 * 0.8 for y in range(h)
    ]
    hlines = _clusters(row_dark)
    row_h = sorted(b - a for a, b in zip(hlines, hlines[1:]))[len(hlines) // 2]
    hlines = _merge(hlines, row_h * 0.5)
    if len(hlines) < ROWS + 1:
        raise ValueError("не знайшов горизонтальні лінії таблиці")
    return left, right, hlines[-(ROWS + 1):]


def parse_outages(image_bytes, queue, sub):
    """Повертає список (start_min, end_min) відключень за добу для підчерги queue-sub."""
    im = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    left, right, hlines = _find_grid(im)
    row = (queue - 1) * 2 + (sub - 1)
    y = int((hlines[row] + hlines[row + 1]) / 2)
    px = im.load()
    slot_w = (right - left) / SLOTS_PER_DAY
    off = []
    for s in range(SLOTS_PER_DAY):
        x = int(left + (s + 0.5) * slot_w)
        off.append(_is_colored(px[x, y]))
    intervals, start = [], None
    for s, f in enumerate(off + [False]):
        if f and start is None:
            start = s
        elif not f and start is not None:
            intervals.append((start * 15, s * 15))
            start = None
    return intervals


def fmt(minutes):
    return time(minutes // 60 % 24, minutes % 60).strftime("%H:%M")


if __name__ == "__main__":
    import sys

    data = open(sys.argv[1], "rb").read()
    q, s = (int(v) for v in sys.argv[2].split("-"))
    for a, b in parse_outages(data, q, s):
        print(fmt(a), "-", fmt(b) if b < 1440 else "24:00")
