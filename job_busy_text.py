# -*- coding: utf-8 -*-
"""Status text whose blocks keep running while a stage has no numbers.

例: 「Checking Ortho… ■■■□□□□□」。枚数・MB・% で進み具合を示せない段階で、
止まっていないことが分かるように、数字の代わりのブロックを何度も埋めていく。
"""

from qgis.PyQt.QtCore import QObject, QTimer


def blocks(step, length=8):
    """step コマ目。■ が左から増え、全部埋まったら空に戻って繰り返す。"""
    filled = step % (length + 1)
    return "■" * filled + "□" * (length - filled)


class BusyText(QObject):
    INTERVAL_MS = 200

    def __init__(self, labels, parent=None):
        super().__init__(parent)
        self._labels = [label for label in labels if label is not None]
        self._text = self._labels[0].text()
        self._shown = self._text
        self._busy = True
        self._step = 0
        self._timer = QTimer(self)
        self._timer.setInterval(self.INTERVAL_MS)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    def set_busy(self, busy):
        """次の show() から、ブロックを流すか。"""
        self._busy = busy

    def show(self, text):
        self._text = text
        self._render()
        self._timer.start()

    def stop(self):
        self._timer.stop()

    def advance(self):
        """1コマ進めて、その場で描き直す。

        画面の処理を止めて続けて動く処理（タイマーが回らない）の区切りで呼ぶ。
        """
        self._step += 1
        self._render()
        for label in self._labels:
            label.repaint()

    def _tick(self):
        if not self._busy:
            return
        if self._labels[0].text() != self._shown:
            self._timer.stop()  # 「Cancelling…」など、ほかで書き換えた文言は残す
            return
        self._step += 1
        self._render()

    def _render(self):
        self._shown = f"{self._text} {blocks(self._step)}" if self._busy else self._text
        for label in self._labels:
            label.setText(self._shown)
