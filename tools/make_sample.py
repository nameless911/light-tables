"""テスト用の基板風 PDF を作る（1P：表面、2P：裏面を鏡像にしたもの）。

    python tools/make_sample.py            # sample.pdf を作る
    python tools/make_sample.py out.pdf
"""
import math
import sys

from PySide6.QtCore import QMarginsF, QPointF, QRectF, QSizeF, Qt
from PySide6.QtGui import QColor, QFont, QGuiApplication, QPageLayout, QPageSize, QPainter, QPdfWriter, QPen

MM = 72 / 25.4   # 1mm を pt に


def board(p, mirror, side):
    """80 x 60mm の基板。mirror なら左右反転して描く。座標は mm。"""
    p.save()
    p.translate(65 * MM, 60 * MM)   # 紙の上の基板の左上
    if mirror:
        p.translate(80 * MM, 0)
        p.scale(-1, 1)
    p.scale(MM, MM)
    pen = QPen(Qt.black, 0.15)
    p.setPen(pen)
    p.setBrush(Qt.NoBrush)
    p.drawRect(QRectF(0, 0, 80, 60))           # 外形
    # スルーホールのパッド（両面で同じ位置）
    p.setBrush(Qt.black)
    pads = [(10 + i * 2.54, 10) for i in range(8)] + [(10 + i * 2.54, 50) for i in range(8)]
    pads += [(70, 10 + i * 2.54) for i in range(6)]
    for x, y in pads:
        p.drawEllipse(QPointF(x, y), 0.8, 0.8)
    for x, y in [(4, 4), (76, 4), (4, 56), (76, 56)]:   # 取付穴
        p.drawEllipse(QPointF(x, y), 1.8, 1.8)
    # 配線：表と裏で違う
    p.setBrush(Qt.NoBrush)
    if side == "top":
        for i in range(8):
            p.setPen(QPen(Qt.black, 0.25, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            x = 10 + i * 2.54
            p.drawPolyline([QPointF(x, 10), QPointF(x, 20 + i), QPointF(40 + i * 1.2, 30), QPointF(70, 10 + (i % 6) * 2.54)])
        p.setPen(QPen(Qt.black, 0.1))   # 細いパターン
        for k in range(30):
            y = 34 + k * 0.4
            p.drawLine(QPointF(30, y), QPointF(60, y))
        p.setPen(Qt.NoPen)
        p.setBrush(Qt.black)
        for i in range(10):          # SMD パッド
            p.drawRect(QRectF(35 + i * 1.0, 22, 0.5, 1.5))
    else:
        p.setPen(QPen(Qt.black, 0.4, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        for i in range(8):
            x = 10 + i * 2.54
            p.drawPolyline([QPointF(x, 50), QPointF(x, 42 - i), QPointF(20 + i * 5, 38), QPointF(70, 10 + (i % 6) * 2.54)])
        p.setPen(QPen(Qt.black, 1.2))   # ベタ GND の帯
        p.drawLine(QPointF(2, 58), QPointF(78, 58))
        p.setPen(QPen(Qt.black, 0.2))
        for a in range(0, 360, 15):
            r = math.radians(a)
            p.drawLine(QPointF(55, 20), QPointF(55 + 8 * math.cos(r), 20 + 8 * math.sin(r)))
    # 文字（シルク風）。鏡像の面では文字も裏返しになる
    p.setPen(Qt.black)
    f = QFont("Segoe UI")
    f.setPointSizeF(3)
    p.setFont(f)
    p.drawText(QPointF(4, 30), "TOP" if side == "top" else "BOTTOM")
    p.restore()


def main(out):
    app = QGuiApplication.instance() or QGuiApplication(sys.argv)
    w = QPdfWriter(out)
    w.setPageLayout(QPageLayout(QPageSize(QPageSize.A4), QPageLayout.Portrait, QMarginsF(0, 0, 0, 0)))
    w.setResolution(72)   # 1 単位 = 1pt
    p = QPainter(w)
    for i, (mirror, side, title) in enumerate([(False, "top", "1P 表面"), (True, "bottom", "2P 裏面（鏡像）")]):
        if i:
            w.newPage()
        p.setPen(Qt.black)
        p.setFont(QFont("Yu Gothic UI", 14))
        p.drawText(QPointF(40, 40), f"サンプル基板  {title}")
        board(p, mirror, side)
    p.end()
    print("書き出した:", out)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "sample.pdf")
