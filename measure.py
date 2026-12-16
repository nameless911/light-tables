"""寸法を測るための計算。座標の単位は pt（1/72 インチ）。

- circle3：3 点を通る円
- find_region：クリックした所とつながった、同じ色（線の上か、白か）の範囲を PDF から探す。
  穴の中をクリックすれば穴の大きさ、塗りつぶしのパッドの上をクリックすればパッドの大きさになる。
"""
import math
from collections import deque

from PySide6.QtCore import QPointF, QRect, QSize, Qt
from PySide6.QtGui import QImage, QPainter
from PySide6.QtPdf import QPdfDocumentRenderOptions

MM = 72 / 25.4
MAX_PX = 600   # 探すときに描く画像の一辺の上限


def circle3(a, b, c):
    """3 点を通る円の (中心, 半径)。一直線に並んでいれば None。"""
    ax, ay, bx, by, cx, cy = a.x(), a.y(), b.x(), b.y(), c.x(), c.y()
    d = 2 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-9:
        return None
    a2, b2, c2 = ax * ax + ay * ay, bx * bx + by * by, cx * cx + cy * cy
    ux = (a2 * (by - cy) + b2 * (cy - ay) + c2 * (ay - by)) / d
    uy = (a2 * (cx - bx) + b2 * (ax - cx) + c2 * (bx - ax)) / d
    center = QPointF(ux, uy)
    return center, math.hypot(ax - ux, ay - uy)


def _flood(gray, bpl, w, h, x0, y0):
    """(x0, y0) とつながった同じ色の画素を数える。端に触れたら None（囲まれていない）。"""
    ink = gray[y0 * bpl + x0] < 128
    seen = bytearray(w * h)
    q = deque([(x0, y0)])
    seen[y0 * w + x0] = 1
    n = sx = sy = 0
    minx, maxx, miny, maxy = x0, x0, y0, y0
    while q:
        x, y = q.popleft()
        if x == 0 or y == 0 or x == w - 1 or y == h - 1:
            return None
        n += 1
        sx += x
        sy += y
        if x < minx:
            minx = x
        elif x > maxx:
            maxx = x
        if y < miny:
            miny = y
        elif y > maxy:
            maxy = y
        for nx, ny in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
            i = ny * w + nx
            if not seen[i] and (gray[ny * bpl + nx] < 128) == ink:
                seen[i] = 1
                q.append((nx, ny))
    return ink, n, sx, sy, minx, maxx, miny, maxy


def find_region(layer, page_pt):
    """ページの座標 page_pt の所の範囲を探す。

    戻り値：dict(ink, center（ページの座標）, w, h, d（面積から出した直径）, round（丸いか）) か None。
    """
    size = layer.size()
    if not QRectF_contains(size, page_pt):
        return None
    for half_mm in (4, 12, 40):   # 狭い所から探し、はみ出したら広げる
        ppm = min(60.0, MAX_PX / (2 * half_mm))   # 1mm あたりの px
        s = ppm / MM
        half = half_mm * MM
        full = QSize(max(1, round(size.width() * s)), max(1, round(size.height() * s)))
        clip = QRect(round((page_pt.x() - half) * s), round((page_pt.y() - half) * s),
                     round(2 * half * s), round(2 * half * s)).intersected(QRect(0, 0, full.width(), full.height()))
        if clip.isEmpty():
            return None
        opt = QPdfDocumentRenderOptions()
        opt.setScaledSize(full)
        opt.setScaledClipRect(clip)
        raw = layer.doc.render(layer.page, clip.size(), opt)
        img = QImage(raw.size(), QImage.Format_RGB32)
        img.fill(Qt.white)
        p = QPainter(img)
        p.drawImage(0, 0, raw)
        p.end()
        img = img.convertToFormat(QImage.Format_Grayscale8)
        w, h, bpl = img.width(), img.height(), img.bytesPerLine()
        gray = bytes(img.constBits())
        x0 = min(w - 1, max(0, int(page_pt.x() * s) - clip.x()))
        y0 = min(h - 1, max(0, int(page_pt.y() * s) - clip.y()))
        r = _flood(gray, bpl, w, h, x0, y0)
        if r is None:
            continue
        ink, n, sx, sy, minx, maxx, miny, maxy = r
        bw, bh = (maxx - minx + 1) / s, (maxy - miny + 1) / s
        area = n / (s * s)
        d = 2 * math.sqrt(area / math.pi)
        fill = area / (bw * bh)   # 円なら約 0.785、四角なら 1
        is_round = abs(bw - bh) / max(bw, bh) < 0.08 and 0.70 < fill < 0.86
        center = QPointF((sx / n + 0.5 + clip.x()) / s, (sy / n + 0.5 + clip.y()) / s)
        return dict(ink=ink, center=center, w=bw, h=bh, d=d, round=is_round,
                    box=(QPointF((minx + clip.x()) / s, (miny + clip.y()) / s),
                         QPointF((maxx + 1 + clip.x()) / s, (maxy + 1 + clip.y()) / s)))
    return None


def QRectF_contains(size, pt):
    return 0 <= pt.x() <= size.width() and 0 <= pt.y() <= size.height()
