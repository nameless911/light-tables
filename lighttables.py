"""LightTables：PDF のページを重ねて透かして見るビューワー（紙を重ねてライトテーブルで見る代わり）。

    python lighttables.py [ファイル.pdf]

描き方：
- 各ページは「白を透かす」ために乗算（Multiply）で重ねる。紙を重ねて光に透かしたのと同じ見え方になる。
- 層に色を付けると、黒い線がその色になる（白は白のまま）。重なった所は色が混ざって暗くなる。
- 見ている範囲は、止まったときに今の倍率でページを描き直す（細いパターンも潰れない）。
  動かしている間は、あらかじめ描いておいた粗い画像で追いかける。
"""
import json
import os
import sys
from pathlib import Path

from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, QSize, QSizeF, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QActionGroup, QColor, QImage, QPainter, QPainterPath, QPalette, QPen, QTransform
from PySide6.QtPdf import QPdfDocument, QPdfDocumentRenderOptions
from PySide6.QtWidgets import (QCheckBox, QColorDialog, QComboBox, QDoubleSpinBox, QFileDialog, QFrame, QGridLayout,
                               QHBoxLayout, QLabel, QMainWindow, QMessageBox, QPushButton, QScrollArea, QSlider,
                               QSpinBox, QVBoxLayout, QWidget)

# Seiton UI は隣のフォルダ（..\SeitonUI）にある。別の場所なら環境変数 SEITON_UI で指す。
sys.path.insert(0, os.environ.get("SEITON_UI", str(Path(__file__).resolve().parent.parent / "SeitonUI")))
from seiton import build_menus, create_app  # noqa: E402

APP = "LightTables"
MM = 72 / 25.4          # 1mm を pt に
BASE_PX = 2000          # 動かしている間に使う粗い画像の長辺（px）
PATCH_DELAY_MS = 120    # 止まってから描き直すまでの待ち
COLORS = [              # 層の色の候補（名前, 色）。None はそのままの色
    ("赤", "#e0301e"), ("青", "#1e5ae0"), ("緑", "#1e9e3a"), ("橙", "#e88a00"),
    ("紫", "#9a2ee0"), ("水色", "#00a5c8"), ("黒", "#000000"), ("そのまま", None),
]
DEFAULT_COLORS = ["#e0301e", "#1e5ae0", "#1e9e3a", "#e88a00", "#9a2ee0", "#00a5c8"]

SCREEN_HELP = "ホイール：拡大縮小　ドラッグ：移動　Shift+ドラッグ・矢印：選んだ層をずらす　Space：選んだ層だけ　F：フリッカー　F1：使い方"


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
        self.name = ""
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

    def __init__(self):
        super().__init__()
        self.layers = []
        self.selected = None
        self.only = None          # フリッカー・Space で、この層だけを見せる
        self.zoom = 1.0           # 画面の px / pt
        self.tx = self.ty = 0.0
        self._drag = None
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

    def real_size_zoom(self):
        return self.logicalDpiX() / 72.0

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
        if self.only is not None and self.layers:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(0, 0, 0, 150))
            txt = f"  {self.only.name} だけ  "
            r = p.fontMetrics().boundingRect(txt).adjusted(-6, -4, 6, 4)
            r.moveTopLeft(self.rect().topLeft() + QPointF(12, 12).toPoint())
            p.drawRoundedRect(r, 3, 3)
            p.setPen(Qt.white)
            p.drawText(r, Qt.AlignCenter, txt)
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
        if e.button() in (Qt.LeftButton, Qt.MiddleButton):
            move_layer = e.button() == Qt.LeftButton and e.modifiers() & Qt.ShiftModifier and self.selected
            self._drag = (e.position(), "layer" if move_layer else "pan")
            self.setCursor(Qt.SizeAllCursor if move_layer else Qt.ClosedHandCursor)

    def mouseMoveEvent(self, e):
        inv, _ = self.view().inverted()
        self.cursorMoved.emit(inv.map(e.position()))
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
        self.unsetCursor()

    def mouseDoubleClickEvent(self, e):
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
        h.setContentsMargins(6, 3, 6, 3)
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


# ---------------------------------------------------------------- 窓

MENUS = [
    ("ファイル", [
        ("開く…", "PDF を開き、ページごとに層を作る（今の層は閉じる）"),
        ("PDF を追加…", "別の PDF のページを、層として足す（表と裏が別のファイルのとき）"),
        None,
        ("見ている範囲を画像で保存…", "台に見えているとおりを PNG に保存する"),
        None,
        ("終了", "LightTables を閉じる"),
    ]),
    ("表示", [
        ("全体を表示", "見せている層が全部入る大きさにする（台をダブルクリックでも同じ）"),
        ("実寸で表示", "画面の上で、紙と同じ大きさにする（画面の設定による目安）"),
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
    ("設定", [
        ("文字の大きさ", [("OS の設定に合わせる", "Windows の文字の大きさに合わせる"),
                          ("9pt", "メニューの文字を 9pt にする"), ("11pt", "メニューの文字を 11pt にする"),
                          ("13pt", "メニューの文字を 13pt にする")]),
    ]),
    ("ヘルプ", [("使い方", "操作の一覧を出す")]),
]

SHORTCUTS = {"PDF を追加…": "Ctrl+Shift+O", "見ている範囲を画像で保存…": "Ctrl+E", "全体を表示": "Ctrl+0",
             "実寸で表示": "Ctrl+1", "拡大": "Ctrl+=", "縮小": "Ctrl+-", "フリッカー": "F", "左右反転": "H", "90° 回す": "R"}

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
</table>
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

        self.canvas = Canvas()
        self.canvas.cursorMoved.connect(self._cursor)
        self.canvas.viewChanged.connect(self._zoom_label)
        self.canvas.layerMoved.connect(self._layer_moved)

        side = QWidget()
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
            "全体を表示": self.canvas.fit, "実寸で表示": lambda: self.canvas.zoom_at(self.canvas.real_size_zoom() / self.canvas.zoom),
            "拡大": lambda: self.canvas.zoom_at(1.25), "縮小": lambda: self.canvas.zoom_at(0.8),
            "フリッカー": lambda: self.flick_btn.toggle(),
            "左右反転": lambda: self.flip.toggle(), "90° 回す": self._rot90, "位置合わせを元に戻す": self._reset,
            "すべての層を見せる": self._show_all, "使い方": lambda: QMessageBox.information(self, "使い方", HELP),
        })
        self._font_menu()

        sb = self.statusBar()
        self.help_label = QLabel(SCREEN_HELP)   # 何も出ていないときは、画面の読み方を出しておく
        sb.addWidget(self.help_label, 1)
        self.pos_label = QLabel()
        self.zoom_label = QLabel()
        for w in (self.pos_label, self.zoom_label):
            w.setMinimumWidth(120)
            sb.addPermanentWidget(w)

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
        for name, c in COLORS:
            self.color.addItem(name, c)
        self.color.addItem("ほかの色…", "pick")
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
            color = DEFAULT_COLORS[(start + i) % len(DEFAULT_COLORS)]
            layer = Layer(doc, path, i, color, visible=(start + i) < 2)
            if i < len(saved):
                layer.page = min(saved[i].get("page", i), doc.pageCount() - 1)
                layer.restore(saved[i])
            self.canvas.layers.append(layer)
        self._name_layers()
        if not add:
            self.settings.setValue("lastFile", path)
        self.setWindowTitle(f"{APP} — " + "、".join(Path(p).name for p, _ in self.docs))
        self.canvas.selected = self.canvas.layers[start]
        self._rebuild_rows()
        self.canvas.fit()
        self.canvas.setFocus()

    def _name_layers(self):
        many = len(self.docs) > 1
        for l in self.canvas.layers:
            l.name = (f"{Path(l.path).stem} " if many else "") + f"{l.page + 1}P"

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
        for r in self.rows:
            r.deleteLater()
        self.rows = []
        for l in self.canvas.layers:
            r = LayerRow(l)
            r.clicked.connect(self.select)
            r.edited.connect(self._row_edited)
            self.list_box.insertWidget(self.list_box.count() - 1, r)
            self.rows.append(r)
        self.select(self.canvas.selected)

    def select(self, layer):
        self.canvas.selected = layer
        for r in self.rows:
            r.set_selected(r.layer is layer)
        self._sync_detail()
        self.canvas.update()

    def _row_edited(self):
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
        idx = self.color.findData(l.color)
        if idx < 0:
            self.color.insertItem(len(COLORS), l.color, l.color)
            idx = len(COLORS)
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
        self._dirty()
        self.canvas.changed()

    def _layer_moved(self):   # 台の上で動かした
        self._sync_detail()
        for r in self.rows:
            r.sync()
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

    def _zoom_label(self):
        self.zoom_label.setText(f"実寸の {self.canvas.zoom / self.canvas.real_size_zoom() * 100:.0f}%")

    # ドラッグ＆ドロップ --------------------------------------------
    def dragEnterEvent(self, e):
        if any(u.toLocalFile().lower().endswith(".pdf") for u in e.mimeData().urls()):
            e.acceptProposedAction()

    def dropEvent(self, e):
        files = [u.toLocalFile() for u in e.mimeData().urls() if u.toLocalFile().lower().endswith(".pdf")]
        add = bool(e.modifiers() & Qt.ControlModifier) and self.canvas.layers
        for i, f in enumerate(files):
            self.open(f, add=add or i > 0)

    def closeEvent(self, e):
        self.save_state()
        super().closeEvent(e)


def main():
    app = create_app(APP)
    win = Window(app)
    app.seiton_apply()
    win.show()
    target = sys.argv[1] if len(sys.argv) > 1 else app.seiton_settings.value("lastFile", "")
    if target and Path(target).exists():
        QTimer.singleShot(0, lambda: win.open(target))
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
