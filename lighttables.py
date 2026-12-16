"""LightTables：PDF のページを重ねて透かして見るビューワー（紙を重ねてライトテーブルで見る代わり）。

    python lighttables.py [ファイル.pdf]

描き方：
- 各ページは「白を透かす」ために乗算（Multiply）で重ねる。紙を重ねて光に透かしたのと同じ見え方になる。
- 層に色を付けると、黒い線がその色になる（白は白のまま）。重なった所は色が混ざって暗くなる。
- 見ている範囲は、止まったときに今の倍率でページを描き直す（細いパターンも潰れない）。
  動かしている間は、あらかじめ描いておいた粗い画像で追いかける。
"""
import json
import math
import os
import sys
from pathlib import Path

from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, QSize, QSizeF, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QActionGroup, QColor, QImage, QPainter, QPainterPath, QPalette, QPen, QTransform
from PySide6.QtPdf import QPdfDocument, QPdfDocumentRenderOptions
from PySide6.QtWidgets import (QCheckBox, QSizePolicy, QColorDialog, QComboBox, QDoubleSpinBox, QFileDialog, QFrame, QGridLayout, QInputDialog,
                               QHBoxLayout, QLabel, QMainWindow, QMessageBox, QPushButton, QScrollArea, QSlider,
                               QSpinBox, QVBoxLayout, QWidget)

# Seiton UI は隣のフォルダ（..\SeitonUI）にある。別の場所なら環境変数 SEITON_UI で指す。
sys.path.insert(0, os.environ.get("SEITON_UI", str(Path(__file__).resolve().parent.parent / "SeitonUI")))
from seiton import build_menus, create_app  # noqa: E402

import measure  # noqa: E402

APP = "LightTables"
MM = 72 / 25.4          # 1mm を pt に
BASE_PX = 2000          # 動かしている間に使う粗い画像の長辺（px）
PATCH_DELAY_MS = 120    # 止まってから描き直すまでの待ち
# 層の色の候補（名前, 色）。この順に、開いたページへ割り当てる。
PALETTES = {
    "normal": [("赤", "#e0301e"), ("青", "#1e5ae0"), ("緑", "#1e9e3a"), ("橙", "#e88a00"),
               ("紫", "#9a2ee0"), ("水色", "#00a5c8")],
    # 色覚に配慮した配色（Okabe-Ito）。1 色型以外の色覚で見分けやすい。2 枚なら朱と青。
    "safe": [("朱", "#d55e00"), ("青", "#0072b2"), ("青緑", "#009e73"), ("赤紫", "#cc79a7"),
             ("空色", "#56b4e9"), ("橙", "#e69f00")],
}
COMMON_COLORS = [("黒", "#000000"), ("そのまま", None)]   # None は PDF の色のまま
SCALES = [("1:1", 1.0), ("2:1（図面が 2 倍）", 2.0), ("4:1", 4.0), ("5:1", 5.0), ("10:1", 10.0),
          ("1:2（図面が半分）", 0.5)]
ZOOMS = [25, 50, 100, 200, 400, 800, 1600, 3200]
RULER_MM = 100   # 実寸を合わせるときに出す線の長さ
INACTIVE_GRAY = "#5f636a"   # 窓のフォーカスが外れたときの「選んでいるもの」（Seiton UI の INACTIVE_HIGHLIGHT）

SCREEN_HELP = "ホイール：拡大縮小　ドラッグ：移動　Shift+ドラッグ・矢印：選んだ層をずらす　Space：選んだ層だけ　F：フリッカー　M：測る　F1：使い方"
TOOL_HELP = {
    "dist": "2 点の距離：始めの点と終わりの点をクリック（Shift で水平・垂直）。Esc でやめる",
    "hole": "穴の大きさ：穴の中（またはパッドの上）をクリックすると、つながった範囲を測る。Esc でやめる",
    "circle3": "3 点で円：円のふちを 3 か所クリック。Esc でやめる",
}


# ---------------------------------------------------------------- 層

class Layer:
    """PDF の 1 ページ。重ね方（色・透かし具合・反転・位置）を持つ。座標の単位は pt。"""

    def __init__(self, doc, path, page, color, visible=True):
        self.doc, self.path, self.page = doc, path, page
        self.visible = visible
        self.opacity = 100       # %
        self.color = color       # "#rrggbb" か None（そのまま）
        self.flip = False        # 左右反転
        self.dx = self.dy = 0.0  # ずらし（pt）
        self.rot = 0.0           # 回転（度、ページの中心まわり）
        self.name = self.label = ""
        self._base = None        # (キー, 粗い画像)
        self.patch = None        # (キー, ページ上の範囲, 画像)

    def size(self):
        return self.doc.pagePointSize(self.page)

    def transform(self):
        """ページの座標 → 台（全体）の座標。"""
        s = self.size()
        cx, cy = s.width() / 2, s.height() / 2
        t = QTransform()
        t.translate(self.dx + cx, self.dy + cy)
        t.rotate(self.rot)
        t.scale(-1 if self.flip else 1, 1)
        t.translate(-cx, -cy)
        return t

    def base(self):
        key = (self.page, self.color)
        if not self._base or self._base[0] != key:
            s = self.size()
            k = BASE_PX / max(s.width(), s.height())
            img = self.doc.render(self.page, QSize(round(s.width() * k), round(s.height() * k)))
            self._base = (key, tint(img, self.color))
        return self._base[1]

    def state(self):
        return dict(page=self.page, visible=self.visible, opacity=self.opacity, color=self.color,
                    flip=self.flip, dx=self.dx, dy=self.dy, rot=self.rot)

    def restore(self, d):
        for k in ("visible", "opacity", "color", "flip", "dx", "dy", "rot"):
            if k in d:
                setattr(self, k, d[k])


def tint(img, color):
    """白地に描いて、黒を color にする（白は白のまま）。乗算で重ねるので、白は透けて見える。"""
    out = QImage(img.size(), QImage.Format_RGB32)
    out.fill(Qt.white)
    p = QPainter(out)
    p.drawImage(0, 0, img)
    if color:
        p.setCompositionMode(QPainter.CompositionMode_Screen)
        p.fillRect(out.rect(), QColor(color))
    p.end()
    return out


# ---------------------------------------------------------------- 台（描く所）

class Canvas(QWidget):
    cursorMoved = Signal(QPointF)   # 台の座標（pt）。外に出たら NaN
    viewChanged = Signal()
    layerMoved = Signal()
    measured = Signal(str)          # 測った結果の文
    toolChanged = Signal()

    def __init__(self):
        super().__init__()
        self.layers = []
        self.selected = None
        self.only = None          # フリッカー・Space で、この層だけを見せる
        self.zoom = 1.0           # 画面の px / pt
        self.tx = self.ty = 0.0
        self._drag = None
        self._press = None
        self.tool = None          # 測る道具："dist" / "hole" / "circle3" / None
        self.pending = []         # 測っている途中の点（台の座標）
        self.hover = None         # カーソルの所（台の座標）
        self.measures = []        # 測ったもの
        self.scale = 1.0          # 図面の縮尺（図面上の長さ / 実物の長さ）
        self.calib = {}           # 画面ごとの実寸の合わせ（screen_key → 倍率）
        self.show_ruler = False   # 実寸を合わせるときの線
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMouseTracking(True)
        self.setMinimumSize(300, 200)
        self._patch_timer = QTimer(self, singleShot=True, interval=PATCH_DELAY_MS, timeout=self.render_patches)

    # 表示の変換 ----------------------------------------------------
    def view(self):
        return QTransform(self.zoom, 0, 0, self.zoom, self.tx, self.ty)

    def shown(self):
        if self.only is not None:
            return [self.only] if self.only in self.layers else []
        return [l for l in self.layers if l.visible]

    def changed(self):
        self.update()
        self._patch_timer.start()
        self.viewChanged.emit()

    def fit(self):
        ls = self.shown() or self.layers
        if not ls:
            return
        r = QRectF()
        for l in ls:
            r = r.united(l.transform().mapRect(QRectF(QPointF(), l.size())))
        m = 24
        self.zoom = min((self.width() - 2 * m) / r.width(), (self.height() - 2 * m) / r.height())
        self.tx = self.width() / 2 - r.center().x() * self.zoom
        self.ty = self.height() / 2 - r.center().y() * self.zoom
        self.changed()

    def zoom_at(self, factor, pos=None):
        pos = pos if pos is not None else QPointF(self.width() / 2, self.height() / 2)
        z = max(0.02, min(400.0, self.zoom * factor))
        f = z / self.zoom
        self.tx = pos.x() - (pos.x() - self.tx) * f
        self.ty = pos.y() - (pos.y() - self.ty) * f
        self.zoom = z
        self.changed()

    def screen_key(self):
        s = self.screen()
        ps, g = s.physicalSize(), s.geometry()
        return f"{s.manufacturer()} {s.model()} {ps.width():.0f}x{ps.height():.0f}mm {g.width()}x{g.height()}"

    def real_size_zoom(self):
        """実寸（紙と同じ大きさ）のときの、画面の論理 px / pt。

        画面の物理的な大きさ（モニターが知らせる mm）から出す。Windows の拡大率の 96dpi 基準は使わない
        （高解像度のノート PC では、実寸より大きく小さくずれる）。モニターが大きさを正しく知らせないときは、
        「実寸を合わせる…」で定規に合わせた倍率（calib）を掛ける。
        """
        s = self.screen()
        phys = s.physicalDotsPerInch()
        if not 40 < phys < 1200:   # 大きさを知らせないモニター：Windows の値で代用
            phys = s.logicalDotsPerInch() * self.devicePixelRatioF()
        return phys / self.devicePixelRatioF() / 72.0 * self.calib.get(self.screen_key(), 1.0)

    # 細かい描き直し ------------------------------------------------
    def render_patches(self):
        """見えている範囲だけを、今の倍率でページから描き直す。"""
        dpr = self.devicePixelRatioF()
        s = self.zoom * dpr
        dev = QRectF(0, 0, self.width() * dpr, self.height() * dpr)
        for l in self.shown():
            size = l.size()
            m = l.transform() * self.view() * QTransform.fromScale(dpr, dpr)
            inv, ok = m.inverted()
            if not ok:
                continue
            area = inv.mapRect(dev).intersected(QRectF(QPointF(), size))
            if area.isEmpty():
                l.patch = None
                continue
            full = QSize(max(1, round(size.width() * s)), max(1, round(size.height() * s)))
            sx, sy = full.width() / size.width(), full.height() / size.height()
            clip = QRect(int(area.left() * sx) - 1, int(area.top() * sy) - 1,
                         int(area.width() * sx) + 3, int(area.height() * sy) + 3).intersected(QRect(QPoint(0, 0), full))
            if clip.isEmpty() or clip.width() * clip.height() > 4 * dev.width() * dev.height():
                continue   # 斜めに回して大きくなりすぎたときは、粗い画像のまま
            key = (l.page, l.color, round(s, 6))
            if l.patch and l.patch[0] == key and l.patch[1].contains(QRectF(clip.x() / sx, clip.y() / sy,
                                                                             clip.width() / sx, clip.height() / sy)):
                continue
            opt = QPdfDocumentRenderOptions()
            opt.setScaledSize(full)
            opt.setScaledClipRect(clip)
            img = l.doc.render(l.page, clip.size(), opt)
            rect = QRectF(clip.x() / sx, clip.y() / sy, clip.width() / sx, clip.height() / sy)
            l.patch = (key, rect, tint(img, l.color))
        self.update()

    # 測る --------------------------------------------------------
    def mm(self, pt):
        """台の長さ（pt）→ 実物の mm（図面の縮尺で割る）。"""
        return pt / MM / self.scale

    def set_tool(self, tool):
        self.tool = tool if tool != self.tool else None
        self.pending = []
        self.setCursor(Qt.CrossCursor) if self.tool else self.unsetCursor()
        self.toolChanged.emit()
        self.update()

    def clear_measures(self):
        self.measures.clear()
        self.pending = []
        self.update()

    def text(self, m):
        f = self.mm
        if m["kind"] == "dist":
            a, b = m["pts"]
            return f"{f(math.dist((a.x(), a.y()), (b.x(), b.y()))):.3f} mm（横 {f(abs(b.x() - a.x())):.3f}・縦 {f(abs(b.y() - a.y())):.3f}）"
        if m["kind"] == "circle3":
            return f"φ{f(2 * m['r']):.3f} mm（3 点の円）"
        what = "塗り" if m["ink"] else "白抜き"   # 黒く塗った丸か、線で囲まれた白い所か
        if m["round"]:
            return f"φ{f(m['d']):.3f} mm（{what}）"
        return f"{f(m['w']):.3f} × {f(m['h']):.3f} mm（{what}）"

    def _snap(self, a, b):
        dx, dy = b.x() - a.x(), b.y() - a.y()
        return QPointF(b.x(), a.y()) if abs(dx) >= abs(dy) else QPointF(a.x(), b.y())

    def measure_click(self, world, shift):
        if self.tool == "dist":
            if self.pending:
                b = self._snap(self.pending[0], world) if shift else world
                self._add(dict(kind="dist", pts=[self.pending[0], b]))
                self.pending = []
            else:
                self.pending = [world]
        elif self.tool == "circle3":
            self.pending.append(world)
            if len(self.pending) == 3:
                c = measure.circle3(*self.pending)
                self.pending = []
                if c is None:
                    self.measured.emit("3 点が一直線に並んでいるので、円にならない")
                else:
                    self._add(dict(kind="circle3", c=c[0], r=c[1]))
        elif self.tool == "hole":
            ls = [self.selected] if self.selected in self.shown() else self.shown()
            if not ls:
                self.measured.emit("見せている層がないので、測れない")
                return
            l = ls[0]
            inv, _ = l.transform().inverted()
            r = measure.find_region(l, inv.map(world))
            if r is None:
                self.measured.emit(f"囲まれた範囲が見つからない（{l.label}）。穴のふちが切れているか、配線とつながっている。3 点で円を使う")
                return
            t = l.transform()
            a, b = r["box"]
            box = [t.map(QPointF(a.x(), a.y())), t.map(QPointF(b.x(), a.y())), t.map(QPointF(b.x(), b.y())), t.map(QPointF(a.x(), b.y()))]
            self._add(dict(kind="hole", c=t.map(r["center"]), r=r["d"] / 2, box=box, layer=l.label,
                           **{k: r[k] for k in ("ink", "w", "h", "d", "round")}))
        self.update()

    def _add(self, m):
        self.measures.append(m)
        extra = f"（{m['layer']}）" if "layer" in m else ""
        self.measured.emit(self.text(m) + extra)

    def _draw_measures(self, p, v):
        acc = self.palette().color(QPalette.Highlight)
        halo = QPen(QColor(255, 255, 255, 220), 4)
        line = QPen(acc, 1.6)
        for pen in (halo, line):
            pen.setCosmetic(True)

        def stroke(draw):
            for pen in (halo, line):
                p.setPen(pen)
                draw()

        def label(at, txt, center=False):
            q = v.map(at) + QPointF(0 if center else 6, -6)
            r = QRectF(p.fontMetrics().boundingRect(txt)).adjusted(-5, -3, 5, 3)
            r.moveBottomLeft(q)
            if center:   # 距離は線の下に出す（穴の寸法は上に出るので重ねない）
                r.moveLeft(q.x() - r.width() / 2)
                r.moveTop(q.y() + 12)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(0, 0, 0, 170))
            p.drawRoundedRect(r, 3, 3)
            p.setPen(Qt.white)
            p.drawText(r, Qt.AlignCenter, txt)
            p.setBrush(Qt.NoBrush)

        def cross(pt):
            q = v.map(pt)
            stroke(lambda: (p.drawLine(q + QPointF(-5, 0), q + QPointF(5, 0)), p.drawLine(q + QPointF(0, -5), q + QPointF(0, 5))))

        p.setBrush(Qt.NoBrush)
        items = list(self.measures)
        if self.tool == "dist" and self.pending and self.hover is not None:
            items.append(dict(kind="dist", pts=[self.pending[0], self.hover], live=True))
        for m in items:
            if m["kind"] == "dist":
                a, b = (v.map(x) for x in m["pts"])
                stroke(lambda: p.drawLine(a, b))
                cross(m["pts"][0])
                cross(m["pts"][1])
                a0, b0 = m["pts"]
                label((a0 + b0) / 2, self.text(m), center=True)   # 線の真ん中に出す（端の印と重ねない）
            else:
                c, r = v.map(m["c"]), m["r"] * self.zoom
                if m["kind"] == "hole" and not m["round"]:
                    poly = [v.map(x) for x in m["box"]]
                    stroke(lambda: p.drawPolygon(poly))
                else:
                    stroke(lambda: p.drawEllipse(c, r, r))
                cross(m["c"])
                label(m["c"] + QPointF(m["r"], -m["r"]) * 0.7, self.text(m))
        for pt in self.pending:
            cross(pt)

    def _draw_ruler(self, p):
        """実寸で RULER_MM の線を、台の上のほうに出す（下は入力の窓に隠れるので）。"""
        length = RULER_MM * MM * self.real_size_zoom()
        x0, y = (self.width() - length) / 2, 70.0
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(255, 255, 255, 235))
        p.drawRect(QRectF(x0 - 20, y - 46, length + 40, 74))
        pen = QPen(QColor("#000000"), 2)
        p.setPen(pen)
        p.drawLine(QPointF(x0, y), QPointF(x0 + length, y))
        for k in range(0, RULER_MM + 1, 10):   # 10mm ごとの目盛り
            x = x0 + length * k / RULER_MM
            h = 14 if k % 50 == 0 else 7
            p.drawLine(QPointF(x, y - h), QPointF(x, y + h))
        p.drawText(QRectF(x0, y - 44, length, 24), Qt.AlignCenter, f"この線（{RULER_MM} mm のつもり）を、定規で測ってください")

    # 描く --------------------------------------------------------
    def paintEvent(self, e):
        p = QPainter(self)
        p.fillRect(self.rect(), self.palette().color(QPalette.Dark))
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        p.setRenderHint(QPainter.Antialiasing)
        ls = self.shown()
        v = self.view()
        for l in ls:   # 紙（白）
            p.setTransform(l.transform() * v)
            p.fillRect(QRectF(QPointF(), l.size()), Qt.white)
        s = self.zoom * self.devicePixelRatioF()
        for l in ls:   # 乗算で重ねる
            page = QRectF(QPointF(), l.size())
            p.setTransform(l.transform() * v)
            p.setCompositionMode(QPainter.CompositionMode_Multiply)
            p.setOpacity(l.opacity / 100)
            patch = l.patch if l.patch and l.patch[0] == (l.page, l.color, round(s, 6)) else None
            p.save()
            if patch:
                outside = QPainterPath()
                outside.addRect(page)
                inner = QPainterPath()
                inner.addRect(patch[1])
                p.setClipPath(outside.subtracted(inner))
            p.drawImage(page, l.base())
            p.restore()
            if patch:
                p.drawImage(patch[1], patch[2])
        p.setCompositionMode(QPainter.CompositionMode_SourceOver)
        p.setOpacity(1)
        # 選んだ層の紙の縁（点線）
        if self.selected in ls and len(ls) > 1:
            p.setTransform(self.selected.transform() * v)
            pen = QPen(self.palette().color(QPalette.Highlight), 0, Qt.DashLine)
            pen.setCosmetic(True)
            p.setPen(pen)
            p.setBrush(Qt.NoBrush)
            p.drawRect(QRectF(QPointF(), self.selected.size()))
        p.resetTransform()
        self._draw_measures(p, v)
        if self.only is not None and self.layers:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(0, 0, 0, 150))
            txt = f"  {self.only.label} だけ  "
            r = p.fontMetrics().boundingRect(txt).adjusted(-6, -4, 6, 4)
            r.moveTopLeft(self.rect().topLeft() + QPointF(12, 12).toPoint())
            p.drawRoundedRect(r, 3, 3)
            p.setPen(Qt.white)
            p.drawText(r, Qt.AlignCenter, txt)
        if self.show_ruler:
            self._draw_ruler(p)
        if not self.layers:
            p.setPen(self.palette().color(QPalette.PlaceholderText))
            p.drawText(self.rect(), Qt.AlignCenter, "PDF をここに落とすか、ファイル → 開く…（Ctrl+O）")
        p.end()

    def resizeEvent(self, e):
        self._patch_timer.start()

    # マウスとキー --------------------------------------------------
    def wheelEvent(self, e):
        d = e.angleDelta().y() or e.angleDelta().x()
        self.zoom_at(1.0015 ** d, e.position())

    def mousePressEvent(self, e):
        self._press = e.position()
        if e.button() in (Qt.LeftButton, Qt.MiddleButton):
            move_layer = e.button() == Qt.LeftButton and e.modifiers() & Qt.ShiftModifier and self.selected and not self.tool
            self._drag = (e.position(), "layer" if move_layer else "pan")
            self.setCursor(Qt.SizeAllCursor if move_layer else Qt.ClosedHandCursor)

    def mouseMoveEvent(self, e):
        inv, _ = self.view().inverted()
        self.hover = inv.map(e.position())
        if self.tool == "dist" and self.pending and e.modifiers() & Qt.ShiftModifier:
            self.hover = self._snap(self.pending[0], self.hover)
        self.cursorMoved.emit(self.hover)
        if self.tool and self.pending:
            self.update()
        if not self._drag:
            return
        last, mode = self._drag
        d = e.position() - last
        self._drag = (e.position(), mode)
        if mode == "pan":
            self.tx += d.x()
            self.ty += d.y()
        else:
            self.selected.dx += d.x() / self.zoom
            self.selected.dy += d.y() / self.zoom
            self.layerMoved.emit()
        self.changed()

    def mouseReleaseEvent(self, e):
        self._drag = None
        self.setCursor(Qt.CrossCursor) if self.tool else self.unsetCursor()
        if (self.tool and e.button() == Qt.LeftButton and self._press is not None
                and (e.position() - self._press).manhattanLength() < 4):   # 動かさずに離した＝クリック
            inv, _ = self.view().inverted()
            self.measure_click(inv.map(e.position()), bool(e.modifiers() & Qt.ShiftModifier))

    def mouseDoubleClickEvent(self, e):
        if not self.tool:
            self.fit()

    def leaveEvent(self, e):
        self.cursorMoved.emit(QPointF(float("nan"), float("nan")))

    def keyPressEvent(self, e):
        k = e.key()
        arrows = {Qt.Key_Left: (-1, 0), Qt.Key_Right: (1, 0), Qt.Key_Up: (0, -1), Qt.Key_Down: (0, 1)}
        if k in arrows and self.selected:
            step = (0.5 if e.modifiers() & Qt.ShiftModifier else 0.05) * MM
            self.selected.dx += arrows[k][0] * step
            self.selected.dy += arrows[k][1] * step
            self.layerMoved.emit()
            self.changed()
        elif k == Qt.Key_Space and not e.isAutoRepeat() and self.selected:
            self.only = self.selected
            self.changed()
        elif k == Qt.Key_Escape and (self.pending or self.tool):
            if self.pending:
                self.pending = []
                self.update()
            else:
                self.set_tool(None)
        elif k in (Qt.Key_Delete, Qt.Key_Backspace) and self.measures:
            self.clear_measures()
        elif Qt.Key_1 <= k <= Qt.Key_9 and not e.modifiers() & ~Qt.KeypadModifier:
            i = k - Qt.Key_1
            if i < len(self.layers):
                self.layers[i].visible = not self.layers[i].visible
                self.layerMoved.emit()
                self.changed()
        else:
            super().keyPressEvent(e)

    def keyReleaseEvent(self, e):
        if e.key() == Qt.Key_Space and not e.isAutoRepeat() and self.only is self.selected and not self.window().flickering():
            self.only = None
            self.changed()
        else:
            super().keyReleaseEvent(e)




# ---------------------------------------------------------------- 層の一覧の 1 行

class LayerRow(QFrame):
    clicked = Signal(object)
    edited = Signal()

    def __init__(self, layer):
        super().__init__()
        self.layer = layer
        self.setAutoFillBackground(True)
        h = QHBoxLayout(self)
        h.setContentsMargins(22, 3, 6, 3)   # ファイルの見出しより一段下げる
        self.vis = QCheckBox()
        self.vis.setStatusTip("この層を見せる・隠す（台の上で数字キー 1〜9 でも切り替わる）")
        self.vis.toggled.connect(self._vis)
        self.swatch = QLabel()
        self.swatch.setFixedSize(14, 14)
        self.name = QLabel()
        self.name.setMinimumWidth(56)
        self.op = QSlider(Qt.Horizontal)
        self.op.setRange(0, 100)
        self.op.setStatusTip("この層の濃さ（0% で消え、100% でそのまま）")
        self.op.valueChanged.connect(self._op)
        self.pct = QLabel()
        self.pct.setFixedWidth(36)
        self.pct.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        for w in (self.vis, self.swatch, self.name):
            h.addWidget(w)
        h.addWidget(self.op, 1)
        h.addWidget(self.pct)
        self.setStatusTip("クリックで、この層を選ぶ（下で色・反転・位置を変えられる）")
        self.sync()

    def sync(self):
        l = self.layer
        for w, v in ((self.vis, l.visible), (self.op, l.opacity)):
            w.blockSignals(True)
            w.setChecked(v) if w is self.vis else w.setValue(v)
            w.blockSignals(False)
        self.pct.setText(f"{l.opacity}%")
        self.name.setText(l.name)
        c = l.color or "#888888"
        self.swatch.setStyleSheet(f"background:{c}; border:1px solid palette(mid);" + ("" if l.color else "border-style:dashed;"))

    def set_selected(self, on):
        role = QPalette.Highlight if on else QPalette.Window
        self.setBackgroundRole(role)
        for w in (self.name, self.pct):
            w.setForegroundRole(QPalette.HighlightedText if on else QPalette.WindowText)

    def _vis(self, v):
        self.layer.visible = v
        self.edited.emit()

    def _op(self, v):
        self.layer.opacity = v
        self.pct.setText(f"{v}%")
        self.edited.emit()

    def mousePressEvent(self, e):
        self.clicked.emit(self.layer)


class FileRow(QFrame):
    """読み込んだファイルの見出し。ページの層をまとめて見せる・隠す、ファイルを閉じる。"""
    toggled = Signal(str, bool)
    closed = Signal(str)

    def __init__(self, path):
        super().__init__()
        self.path = path
        h = QHBoxLayout(self)
        h.setContentsMargins(6, 4, 6, 2)
        self.vis = QCheckBox()
        self.vis.setStatusTip("このファイルのページを、まとめて見せる・隠す")
        self._all = False
        self.vis.clicked.connect(lambda: self.toggled.emit(self.path, not self._all))   # 一部だけのときは、全部見せる
        name = QLabel(Path(path).name)
        f = name.font()
        f.setBold(True)
        name.setFont(f)
        name.setStatusTip(path)
        name.setMinimumWidth(0)
        name.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)   # 長い名前で枠を広げない
        close = QPushButton("閉じる")
        close.setStatusTip("このファイルを閉じて、一覧と台から外す（層の設定は覚えているので、また開けば戻る）")
        close.clicked.connect(lambda: self.closed.emit(self.path))
        h.addWidget(self.vis)
        h.addWidget(name, 1)
        h.addWidget(close)

    def sync(self, visible):
        self._all = bool(visible) and all(visible)
        self.vis.blockSignals(True)
        if visible and all(visible):
            self.vis.setCheckState(Qt.Checked)
        elif any(visible):
            self.vis.setCheckState(Qt.PartiallyChecked)   # 一部だけ見せている
        else:
            self.vis.setCheckState(Qt.Unchecked)
        self.vis.blockSignals(False)


# ---------------------------------------------------------------- 窓

MENUS = [
    ("ファイル", [
        ("開く…", "PDF を開き、ページごとに層を作る（今の層は閉じる）"),
        ("PDF を追加…", "別の PDF のページを、層として足す（表と裏が別のファイルのとき）"),
        ("ファイルを閉じる", "選んだ層のファイルを閉じる（層の設定は覚えているので、また開けば戻る）"),
        None,
        ("見ている範囲を画像で保存…", "台に見えているとおりを PNG に保存する"),
        None,
        ("終了", "LightTables を閉じる"),
    ]),
    ("表示", [
        ("全体を表示", "見せている層が全部入る大きさにする（台をダブルクリックでも同じ）"),
        ("実寸で表示", "画面の上で、紙と同じ大きさにする（モニターの大きさから。ずれていたら「実寸を合わせる…」）"),
        ("実寸を合わせる…", "画面に出した線を定規で測って、実寸のずれを直す（画面ごとに覚える）"),
        ("拡大", "真ん中を中心に大きくする（ホイールでも）"),
        ("縮小", "真ん中を中心に小さくする（ホイールでも）"),
        None,
        ("フリッカー", "見せている層を 1 枚ずつ順に切り替えて、違いを目立たせる"),
    ]),
    ("層", [
        ("左右反転", "選んだ層を左右に裏返す（裏面が鏡像になっていないとき）"),
        ("90° 回す", "選んだ層を時計回りに 90° 回す"),
        ("位置合わせを元に戻す", "選んだ層のずらし・回転・反転をなくす"),
        None,
        ("すべての層を見せる", "隠している層も全部見せる"),
    ]),
    ("測る", [
        ("2 点の距離", "クリックした 2 点の間の長さを測る（Shift で水平・垂直）"),
        ("穴の大きさ", "穴の中（またはパッドの上）をクリックして、その大きさを測る"),
        ("3 点で円", "円のふちを 3 か所クリックして、直径を測る（穴が自動で測れないとき）"),
        None,
        ("測った線を消す", "台に描いた寸法を全部消す（Delete でも）"),
    ]),
    ("設定", [
        ("配色", [("ふつう", "層の色を、赤・青・緑…にする"),
                  ("色覚に配慮", "層の色を、色覚の違いがあっても見分けやすい色（朱・青・青緑…、Okabe-Ito）にする")]),
        ("文字の大きさ", [("OS の設定に合わせる", "Windows の文字の大きさに合わせる"),
                          ("9pt", "メニューの文字を 9pt にする"), ("11pt", "メニューの文字を 11pt にする"),
                          ("13pt", "メニューの文字を 13pt にする")]),
    ]),
    ("ヘルプ", [("使い方", "操作の一覧を出す")]),
]

SHORTCUTS = {"PDF を追加…": "Ctrl+Shift+O", "見ている範囲を画像で保存…": "Ctrl+E", "全体を表示": "Ctrl+0",
             "実寸で表示": "Ctrl+1", "拡大": "Ctrl+=", "縮小": "Ctrl+-", "フリッカー": "F", "左右反転": "H", "90° 回す": "R",
             "2 点の距離": "M", "穴の大きさ": "O", "3 点で円": "Shift+O", "測った線を消す": "Delete"}

HELP = """<h3>LightTables の使い方</h3>
<table cellspacing=4>
<tr><td>ホイール</td><td>カーソルの所を中心に拡大・縮小</td></tr>
<tr><td>ドラッグ（左・中ボタン）</td><td>台を動かす</td></tr>
<tr><td>ダブルクリック／Ctrl+0</td><td>全体を表示</td></tr>
<tr><td>Shift+ドラッグ</td><td>選んだ層をずらす（位置合わせ）</td></tr>
<tr><td>矢印キー</td><td>選んだ層を 0.05mm ずらす（Shift で 0.5mm）</td></tr>
<tr><td>Space（押している間）</td><td>選んだ層だけを見る</td></tr>
<tr><td>F</td><td>フリッカー（見せている層を 1 枚ずつ切り替える）</td></tr>
<tr><td>1〜9</td><td>その番号の層を見せる・隠す</td></tr>
<tr><td>H／R</td><td>選んだ層を左右反転／90° 回す</td></tr>
<tr><td>M</td><td>2 点の距離を測る（Shift で水平・垂直）</td></tr>
<tr><td>O</td><td>穴の大きさを測る（穴の中をクリック）</td></tr>
<tr><td>Shift+O</td><td>3 点で円を測る（ふちを 3 か所クリック）</td></tr>
<tr><td>Esc／Delete</td><td>測るのをやめる／測った線を消す</td></tr>
</table>
<p>寸法は PDF の上の長さを「図面の縮尺」で割った値です。図面が 2 倍で描かれていれば 2:1 を選びます。</p>
<p>白い所は透けて、黒い線は層の色になります。重なった所は色が混ざって暗くなります。<br>
層の設定（色・濃さ・反転・位置）はファイルごとに覚えていて、次に開いたときに戻ります。</p>"""


class Window(QMainWindow):
    def __init__(self, app):
        super().__init__()
        self.app = app
        self.settings = app.seiton_settings
        self.setWindowTitle(APP)
        self.resize(1280, 820)
        self.setAcceptDrops(True)
        self.docs = []
        self.rows = []
        self.file_rows = []

        self.canvas = Canvas()
        self.canvas.cursorMoved.connect(self._cursor)
        self.canvas.viewChanged.connect(self._zoom_label)
        try:
            self.canvas.calib = json.loads(self.settings.value("realCalib", "{}"))
        except (TypeError, ValueError):
            self.canvas.calib = {}
        self.canvas.layerMoved.connect(self._layer_moved)
        self.canvas.measured.connect(self._measured)
        self.canvas.toolChanged.connect(self._sync_tools)
        self.palette_kind = str(self.settings.value("palette", "normal"))
        if self.palette_kind not in PALETTES:
            self.palette_kind = "normal"

        side = self.side = QWidget()
        side.setFixedWidth(320)
        sv = QVBoxLayout(side)
        sv.setContentsMargins(8, 8, 8, 8)
        sv.addWidget(self._heading("層"))
        self.list = QWidget()
        self.list_box = QVBoxLayout(self.list)
        self.list_box.setContentsMargins(0, 0, 0, 0)
        self.list_box.setSpacing(1)
        self.list_box.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidget(self.list)
        scroll.setWidgetResizable(True)
        scroll.setFixedHeight(230)   # 層の数で下の位置が動かないよう、決まった高さの枠に入れる
        sv.addWidget(scroll)
        sv.addSpacing(8)
        sv.addWidget(self._heading("選んだ層"))
        sv.addWidget(self._detail())
        sv.addSpacing(8)
        sv.addWidget(self._heading("フリッカー"))
        sv.addWidget(self._flicker_box())
        sv.addSpacing(8)
        sv.addWidget(self._heading("測る"))
        sv.addWidget(self._measure_box())
        sv.addStretch(1)

        center = QWidget()
        h = QHBoxLayout(center)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(0)
        h.addWidget(side)
        h.addWidget(self.canvas, 1)
        self.setCentralWidget(center)

        self.actions = build_menus(self, MENUS, shortcuts=SHORTCUTS, handlers={
            "開く…": self.open_dialog, "PDF を追加…": self.add_dialog, "見ている範囲を画像で保存…": self.export,
            "全体を表示": self.canvas.fit, "実寸を合わせる…": self.calibrate, "実寸で表示": lambda: self.canvas.zoom_at(self.canvas.real_size_zoom() / self.canvas.zoom),
            "拡大": lambda: self.canvas.zoom_at(1.25), "縮小": lambda: self.canvas.zoom_at(0.8),
            "フリッカー": lambda: self.flick_btn.toggle(),
            "左右反転": lambda: self.flip.toggle(), "90° 回す": self._rot90, "位置合わせを元に戻す": self._reset,
            "ファイルを閉じる": lambda: self.close_file(),
            "2 点の距離": lambda: self.canvas.set_tool("dist"), "穴の大きさ": lambda: self.canvas.set_tool("hole"),
            "3 点で円": lambda: self.canvas.set_tool("circle3"), "測った線を消す": self._clear_measures, "すべての層を見せる": self._show_all, "使い方": lambda: QMessageBox.information(self, "使い方", HELP),
        })
        self._font_menu()
        self._palette_menu()

        sb = self.statusBar()
        self.help_label = QLabel(SCREEN_HELP)   # 何も出ていないときは、画面の読み方を出しておく
        sb.addWidget(self.help_label, 1)
        self.pos_label = QLabel()
        self.pos_label.setMinimumWidth(170)
        sb.addPermanentWidget(self.pos_label)
        sb.addPermanentWidget(QLabel("実寸の"))
        self.zoom_box = QComboBox()   # 倍率：選ぶか、数字を打って Enter
        self.zoom_box.setEditable(True)
        self.zoom_box.setInsertPolicy(QComboBox.NoInsert)
        self.zoom_box.addItem("全体を表示", "fit")
        for z in ZOOMS:
            self.zoom_box.addItem(f"{z}%", z)
        self.zoom_box.setMinimumWidth(110)
        self.zoom_box.setStatusTip("倍率（実寸に対して）。選ぶか、数字を打って Enter")
        self.zoom_box.activated.connect(self._zoom_pick)
        self.zoom_box.lineEdit().returnPressed.connect(self._zoom_typed)
        sb.addPermanentWidget(self.zoom_box)

        self._save_timer = QTimer(self, singleShot=True, interval=500, timeout=self.save_state)
        self._sync_detail()

    # 部品 --------------------------------------------------------
    def _heading(self, text):
        l = QLabel(text)
        f = l.font()
        f.setBold(True)
        l.setFont(f)
        return l

    def _detail(self):
        w = QWidget()
        g = QGridLayout(w)
        g.setContentsMargins(0, 0, 0, 0)
        g.setColumnStretch(1, 1)
        self.page = QComboBox()
        self.page.setStatusTip("この層に出すページ")
        self.page.currentIndexChanged.connect(self._page)
        self.color = QComboBox()
        self._fill_colors()
        self.color.setStatusTip("黒い線をこの色にする（「そのまま」は PDF の色のまま）")
        self.color.activated.connect(self._color)
        self.flip = QCheckBox("左右反転")
        self.flip.setStatusTip("この層を左右に裏返す（H）。裏面が PDF の段階で鏡像になっていないときに使う")
        self.flip.toggled.connect(self._flip)

        def spin(lo, hi, step, dec, suffix, tip):
            s = QDoubleSpinBox()
            s.setRange(lo, hi)
            s.setSingleStep(step)
            s.setDecimals(dec)
            s.setSuffix(suffix)
            s.setKeyboardTracking(False)
            s.setStatusTip(tip)
            s.valueChanged.connect(self._geom)
            return s

        self.sx = spin(-1000, 1000, 0.05, 3, " mm", "横のずらし（右が＋）。台の上で Shift+ドラッグ・矢印キーでも動く")
        self.sy = spin(-1000, 1000, 0.05, 3, " mm", "縦のずらし（下が＋）。台の上で Shift+ドラッグ・矢印キーでも動く")
        self.sr = spin(-360, 360, 0.05, 3, " °", "回転（時計回りが＋、ページの中心まわり）")
        rot90 = QPushButton("90° 回す")
        rot90.setStatusTip("時計回りに 90° 回す（R）")
        rot90.clicked.connect(self._rot90)
        reset = QPushButton("元に戻す")
        reset.setStatusTip("この層のずらし・回転・反転をなくす")
        reset.clicked.connect(self._reset)

        rows = [("ページ", self.page), ("色", self.color), ("", self.flip), ("横", self.sx), ("縦", self.sy), ("回転", self.sr)]
        for i, (label, wid) in enumerate(rows):
            g.addWidget(QLabel(label), i, 0)
            g.addWidget(wid, i, 1)
        bh = QHBoxLayout()
        bh.addWidget(rot90)
        bh.addWidget(reset)
        g.addLayout(bh, len(rows), 0, 1, 2)
        self.detail = w
        return w

    def _flicker_box(self):
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        self.flick_btn = QPushButton("フリッカー")
        self.flick_btn.setCheckable(True)
        self.flick_btn.setStatusTip("見せている層を 1 枚ずつ順に切り替える（F）。ずれや違いが動いて見える")
        self.flick_btn.toggled.connect(self._flicker)
        self.flick_ms = QSpinBox()
        self.flick_ms.setRange(100, 3000)
        self.flick_ms.setSingleStep(50)
        self.flick_ms.setSuffix(" ms")
        self.flick_ms.setValue(int(self.settings.value("flickerMs", 400)))
        self.flick_ms.setStatusTip("切り替える間隔")
        self.flick_ms.valueChanged.connect(self._flick_ms)
        h.addWidget(self.flick_btn)
        h.addWidget(self.flick_ms)
        self._flick_timer = QTimer(self, interval=self.flick_ms.value(), timeout=self._flick_step)
        return w

    def _measure_box(self):
        w = QWidget()
        g = QGridLayout(w)
        g.setContentsMargins(0, 0, 0, 0)
        g.setColumnStretch(1, 1)
        self.tool_btns = {}
        bh = QHBoxLayout()
        for tool, label, tip in (("dist", "距離", "2 点の距離（M）"), ("hole", "穴", "穴の大きさ。穴の中をクリック（O）"),
                                 ("circle3", "3 点で円", "円のふちを 3 か所クリック（Shift+O）")):
            b = QPushButton(label)
            b.setCheckable(True)
            b.setStatusTip(tip)
            b.clicked.connect(lambda _=False, t=tool: (self.canvas.set_tool(t), self.canvas.setFocus()))
            bh.addWidget(b)
            self.tool_btns[tool] = b
        g.addLayout(bh, 0, 0, 1, 2)
        self.scale_box = QComboBox()
        for name, v in SCALES:
            self.scale_box.addItem(name, v)
        self.scale_box.setStatusTip("PDF の図面が実物の何倍で描かれているか。測った長さをこれで割る")
        i = self.scale_box.findData(float(self.settings.value("scale", 1.0)))
        self.scale_box.setCurrentIndex(max(0, i))
        self.canvas.scale = self.scale_box.currentData()
        self.scale_box.currentIndexChanged.connect(self._scale)
        g.addWidget(QLabel("図面の縮尺"), 1, 0)
        g.addWidget(self.scale_box, 1, 1)
        self.result = QLabel("")   # 最後に測った結果（文字だけ）
        self.result.setWordWrap(True)
        self.result.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.result.setMinimumHeight(self.result.fontMetrics().height() * 2 + 4)
        self.result.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        clear = QPushButton("消す")
        clear.setStatusTip("台に描いた寸法を全部消す（Delete）")
        clear.clicked.connect(self._clear_measures)
        g.addWidget(self.result, 2, 0, 1, 2)
        g.addWidget(clear, 3, 1, Qt.AlignRight)
        return w

    def _sync_tools(self):
        for t, b in self.tool_btns.items():
            b.setChecked(self.canvas.tool == t)
        self.help_label.setText(TOOL_HELP.get(self.canvas.tool, SCREEN_HELP))

    def _measured(self, text):
        self.result.setText(text)
        self.statusBar().showMessage(text, 8000)

    def _clear_measures(self):
        self.canvas.clear_measures()
        self.result.setText("")

    def _scale(self, i):
        self.canvas.scale = self.scale_box.itemData(i)
        self.settings.setValue("scale", self.canvas.scale)
        if self.canvas.measures:
            self.result.setText(self.canvas.text(self.canvas.measures[-1]))
        self.canvas.update()

    def _zoom_pick(self, i):
        v = self.zoom_box.itemData(i)
        if v == "fit":
            self.canvas.fit()
        else:
            self.canvas.zoom_at(self.canvas.real_size_zoom() * v / 100 / self.canvas.zoom)
        self.canvas.setFocus()

    def _zoom_typed(self):
        txt = "".join(ch for ch in self.zoom_box.currentText() if ch.isdigit() or ch == ".")
        try:
            v = float(txt)
        except ValueError:
            self._zoom_label()
            return
        if v > 0:
            self.canvas.zoom_at(self.canvas.real_size_zoom() * v / 100 / self.canvas.zoom)
        self.canvas.setFocus()

    def _fill_colors(self):
        cur = [self.color.itemData(i) for i in range(self.color.count())]
        want = PALETTES[self.palette_kind] + COMMON_COLORS
        if cur == [c for _, c in want] + ["pick"]:
            return
        self.color.blockSignals(True)
        self.color.clear()
        for name, c in want:
            self.color.addItem(name, c)
        self.color.addItem("ほかの色…", "pick")
        self.color.blockSignals(False)

    def _palette_menu(self):
        group = QActionGroup(self)
        for name, kind in (("ふつう", "normal"), ("色覚に配慮", "safe")):
            a = self.actions[name]
            a.setCheckable(True)
            a.setChecked(self.palette_kind == kind)
            group.addAction(a)
            a.triggered.connect(lambda _=False, k=kind: self.set_palette(k))

    def set_palette(self, kind):
        """配色を切り替える。候補の色を使っている層は、新しい配色の同じ順番の色に置き換える。"""
        old = [c for _, c in PALETTES[self.palette_kind]]
        new = [c for _, c in PALETTES[kind]]
        self.palette_kind = kind
        self.settings.setValue("palette", kind)
        self._fill_colors()
        for l in self.canvas.layers:
            if l.color in old:
                l.color = new[old.index(l.color)]
                l.patch = None
        self._sync_detail()
        self._edited()

    def _font_menu(self):
        group = QActionGroup(self)
        cur = str(self.settings.value("fontPt", "os"))
        for name, val in (("OS の設定に合わせる", "os"), ("9pt", "9"), ("11pt", "11"), ("13pt", "13")):
            a = self.actions[name]
            a.setCheckable(True)
            a.setChecked(cur == val)
            group.addAction(a)
            a.triggered.connect(lambda _=False, v=val: (self.settings.setValue("fontPt", v), self.app.seiton_apply()))
        self.actions["フリッカー"].setCheckable(True)

    # ファイル ------------------------------------------------------
    def open_dialog(self):
        path, _ = QFileDialog.getOpenFileName(self, "PDF を開く", self._dir(), "PDF (*.pdf)")
        if path:
            self.open(path)

    def add_dialog(self):
        path, _ = QFileDialog.getOpenFileName(self, "PDF を追加", self._dir(), "PDF (*.pdf)")
        if path:
            self.open(path, add=True)

    def _dir(self):
        last = self.settings.value("lastFile", "")
        return str(Path(last).parent) if last else str(Path.home())

    def open(self, path, add=False):
        path = str(Path(path).resolve())
        if add and any(p == path for p, _ in self.docs):
            self.statusBar().showMessage(f"もう開いている：{Path(path).name}", 6000)
            return
        doc = QPdfDocument(self)
        err = doc.load(path)
        if err != QPdfDocument.Error.None_ or doc.pageCount() == 0:
            QMessageBox.warning(self, "開けません", f"PDF を開けませんでした（{err.name}）。\n{path}")
            return
        if not add:
            self.save_state()
            self.canvas.layers.clear()
            self.docs.clear()
        self.docs.append((path, doc))
        saved = self._load_state(path)
        start = len(self.canvas.layers)
        for i in range(doc.pageCount()):
            pal = PALETTES[self.palette_kind]
            color = pal[(start + i) % len(pal)][1]
            layer = Layer(doc, path, i, color, visible=(start + i) < 2)
            if i < len(saved):
                layer.page = min(saved[i].get("page", i), doc.pageCount() - 1)
                layer.restore(saved[i])
            self.canvas.layers.append(layer)
        self._name_layers()
        if not add:
            self.settings.setValue("lastFile", path)
        self._title()
        self.canvas.selected = self.canvas.layers[start]
        self._rebuild_rows()
        self.canvas.fit()
        self.canvas.setFocus()

    def close_file(self, path=None):
        """ファイルを閉じて、その層を一覧と台から外す。層の設定は覚えておくので、また開けば戻る。"""
        if path is None:
            if not self.canvas.selected:
                return
            path = self.canvas.selected.path
        self.save_state()
        layers = self.canvas.layers
        layers[:] = [l for l in layers if l.path != path]
        for p, doc in [d for d in self.docs if d[0] == path]:
            self.docs.remove((p, doc))
            doc.close()
            doc.deleteLater()
        if self.canvas.selected not in layers:
            self.canvas.selected = layers[0] if layers else None
        if self.canvas.only is not None and self.canvas.only not in layers:
            self.canvas.only = None
        self.settings.setValue("lastFile", self.docs[0][0] if self.docs else "")
        self._name_layers()
        self._title()
        self._rebuild_rows()
        self.canvas.changed()
        self.statusBar().showMessage(f"閉じた：{Path(path).name}", 6000)

    def _title(self):
        names = "、".join(Path(p).name for p, _ in self.docs)
        self.setWindowTitle(f"{APP} — {names}" if names else APP)

    def _name_layers(self):
        many = len(self.docs) > 1
        for l in self.canvas.layers:
            l.name = f"{l.page + 1}P"
            l.label = (f"{Path(l.path).stem} " if many else "") + l.name   # 一覧の外（台の上）で使う名前

    def export(self):
        path, _ = QFileDialog.getSaveFileName(self, "画像で保存", self._dir(), "PNG (*.png)")
        if path:
            self.canvas.grab().save(path)
            self.statusBar().showMessage(f"保存した：{path}", 6000)

    # 覚えておく（ファイルごと） ------------------------------------
    def _key(self, path):
        return "files/" + path.replace("\\", "/").replace("/", "|")

    def _load_state(self, path):
        try:
            return json.loads(self.settings.value(self._key(path), "[]"))
        except (TypeError, ValueError):
            return []

    def save_state(self):
        for path, _ in self.docs:
            st = [l.state() for l in self.canvas.layers if l.path == path]
            self.settings.setValue(self._key(path), json.dumps(st))

    def _dirty(self):
        self._save_timer.start()

    # 層の一覧 ------------------------------------------------------
    def _rebuild_rows(self):
        for r in self.rows + self.file_rows:
            r.deleteLater()
        self.rows, self.file_rows = [], []
        for path, _ in self.docs:   # ファイルの見出し、その下にページの層
            f = FileRow(path)
            f.toggled.connect(self._file_visible)
            f.closed.connect(self.close_file)
            self.list_box.insertWidget(self.list_box.count() - 1, f)
            self.file_rows.append(f)
            for l in self.canvas.layers:
                if l.path != path:
                    continue
                r = LayerRow(l)
                r.clicked.connect(self.select)
                r.edited.connect(self._row_edited)
                self.list_box.insertWidget(self.list_box.count() - 1, r)
                self.rows.append(r)
        self._sync_files()
        self.select(self.canvas.selected)

    def _sync_files(self):
        for f in self.file_rows:
            f.sync([l.visible for l in self.canvas.layers if l.path == f.path])

    def _file_visible(self, path, on):
        for l in self.canvas.layers:
            if l.path == path:
                l.visible = on
        self._edited()

    def select(self, layer):
        self.canvas.selected = layer
        for r in self.rows:
            r.set_selected(r.layer is layer)
        self._sync_detail()
        self.canvas.update()

    def _row_edited(self):
        self._sync_files()
        self._dirty()
        self.canvas.changed()

    def _sync_detail(self):
        l = self.canvas.selected
        self.detail.setEnabled(l is not None)
        if not l:
            return
        widgets = (self.page, self.color, self.flip, self.sx, self.sy, self.sr)
        for w in widgets:
            w.blockSignals(True)
        self.page.clear()
        for i in range(l.doc.pageCount()):
            self.page.addItem(f"{i + 1}P", i)
        self.page.setCurrentIndex(l.page)
        self._fill_colors()
        idx = self.color.findData(l.color)
        if idx < 0:   # 候補にない色（ほかの色… で選んだもの）
            idx = self.color.count() - 1
            self.color.insertItem(idx, l.color, l.color)
        self.color.setCurrentIndex(idx)
        self.flip.setChecked(l.flip)
        self.sx.setValue(l.dx / MM)
        self.sy.setValue(l.dy / MM)
        self.sr.setValue(l.rot)
        for w in widgets:
            w.blockSignals(False)

    def _edited(self):
        for r in self.rows:
            r.sync()
        self._sync_files()
        self._dirty()
        self.canvas.changed()

    def _layer_moved(self):   # 台の上で動かした
        self._sync_detail()
        for r in self.rows:
            r.sync()
        self._sync_files()
        self._dirty()

    def _page(self, i):
        l = self.canvas.selected
        if l and i >= 0:
            l.page = i
            l.patch = None
            self._name_layers()
            self._edited()

    def _color(self, i):
        l = self.canvas.selected
        if not l:
            return
        c = self.color.itemData(i)
        if c == "pick":
            q = QColorDialog.getColor(QColor(l.color or "#000000"), self, "層の色")
            if not q.isValid():
                self._sync_detail()
                return
            c = q.name()
        l.color = c
        self._sync_detail()
        self._edited()

    def _flip(self, on):
        if self.canvas.selected:
            self.canvas.selected.flip = on
            self._edited()

    def _geom(self):
        l = self.canvas.selected
        if l:
            l.dx, l.dy, l.rot = self.sx.value() * MM, self.sy.value() * MM, self.sr.value()
            self._edited()

    def _rot90(self):
        l = self.canvas.selected
        if l:
            l.rot = (l.rot + 90) % 360
            self._sync_detail()
            self._edited()

    def _reset(self):
        l = self.canvas.selected
        if l:
            l.dx = l.dy = l.rot = 0.0
            l.flip = False
            self._sync_detail()
            self._edited()

    def _show_all(self):
        for l in self.canvas.layers:
            l.visible = True
        self._edited()

    # フリッカー ----------------------------------------------------
    def flickering(self):
        return self.flick_btn.isChecked()

    def _flicker(self, on):
        self.actions["フリッカー"].setChecked(on)
        self._flick_i = -1
        if on:
            self._flick_step()
            self._flick_timer.start()
        else:
            self._flick_timer.stop()
            self.canvas.only = None
            self.canvas.changed()

    def _flick_step(self):
        vis = [l for l in self.canvas.layers if l.visible]
        if not vis:
            self.canvas.only = None
        else:
            self._flick_i = (self._flick_i + 1) % len(vis)
            self.canvas.only = vis[self._flick_i]
        self.canvas.changed()

    def _flick_ms(self, v):
        self._flick_timer.setInterval(v)
        self.settings.setValue("flickerMs", v)

    # ステータスバー ------------------------------------------------
    def _cursor(self, pt):
        if pt.x() != pt.x():   # NaN：台の外
            self.pos_label.setText("")
        else:
            self.pos_label.setText(f"x {pt.x() / MM:7.2f}  y {pt.y() / MM:7.2f} mm")

    def calibrate(self):
        c = self.canvas
        c.show_ruler = True
        c.update()
        v, ok = QInputDialog.getDouble(self, "実寸を合わせる",
                                       f"台の上に出した線（{RULER_MM} mm のつもり）を定規で測った長さ（mm）：",
                                       RULER_MM, 5, 2000, 1)
        c.show_ruler = False
        if ok and v > 0:
            key = c.screen_key()
            z = c.zoom / c.real_size_zoom()   # 今の「実寸の何 %」は保つ
            c.calib[key] = c.calib.get(key, 1.0) * RULER_MM / v
            if abs(c.calib[key] - 1) < 0.002:
                del c.calib[key]   # モニターの値どおり
            self.settings.setValue("realCalib", json.dumps(c.calib))
            c.zoom_at(z * c.real_size_zoom() / c.zoom)
            self.statusBar().showMessage(f"実寸を合わせた（この画面の倍率 ×{c.calib.get(key, 1.0):.3f}）", 8000)
        c.update()

    def showEvent(self, e):
        super().showEvent(e)
        h = self.windowHandle()
        if h and not getattr(self, "_screen_hooked", False):   # 別のモニターに移したら、実寸の % を出し直す
            h.screenChanged.connect(lambda *_: self._zoom_label())
            self._screen_hooked = True

    def _zoom_label(self):
        if not self.zoom_box.lineEdit().hasFocus():
            self.zoom_box.setEditText(f"{self.canvas.zoom / self.canvas.real_size_zoom() * 100:.0f}%")

    # ドラッグ＆ドロップ --------------------------------------------
    def dragEnterEvent(self, e):
        if any(u.toLocalFile().lower().endswith(".pdf") for u in e.mimeData().urls()):
            e.acceptProposedAction()

    def dropEvent(self, e):
        files = [u.toLocalFile() for u in e.mimeData().urls() if u.toLocalFile().lower().endswith(".pdf")]
        add = bool(e.modifiers() & Qt.ControlModifier) and self.canvas.layers
        for i, f in enumerate(files):
            self.open(f, add=add or i > 0)

    def changeEvent(self, e):
        # 窓のフォーカスが外れたら、アクセントカラーの所はどれも同じ灰色にそろえる（Seiton UI ガイドライン 1. 色）
        if e.type() == e.Type.ActivationChange and hasattr(self, "side"):
            self.side.setStyleSheet("" if self.isActiveWindow() else INACTIVE_CSS)
        super().changeEvent(e)

    def closeEvent(self, e):
        self.save_state()
        super().closeEvent(e)


def checked_css(c):
    """押したままのボタン（測る道具・フリッカー）は、今選んでいるものなのでアクセントカラーにする。"""
    return (f"QPushButton:checked {{ background: {c['acc']}; color: {c['acctext']}; "
            f"border: 1px solid {c['acc']}; border-radius: 2px; padding: 3px; }}")


INACTIVE_CSS = f"QPushButton:checked {{ background: {INACTIVE_GRAY}; border-color: {INACTIVE_GRAY}; }}"


def main():
    app = create_app(APP, extra_css=checked_css)
    win = Window(app)
    app.seiton_apply()
    win.show()
    target = sys.argv[1] if len(sys.argv) > 1 else app.seiton_settings.value("lastFile", "")
    if target and Path(target).exists():
        QTimer.singleShot(0, lambda: win.open(target))
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
