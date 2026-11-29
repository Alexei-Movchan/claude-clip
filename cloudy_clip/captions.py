"""Subtitle editor: a roomy window where every caption line is a text field you just click and type into.

Left: the real 9:16 frame with the edited captions. Right: the lines of the moment.
Keys in a line: Enter — next line, ↑/↓ — move, Ctrl+Enter — split at the cursor,
Backspace at the start — join with the line above, F5 — play the line with sound and picture.
Times are hidden by default (rarely needed) and shown with the «Время» switch.
"""
from __future__ import annotations

import copy
import shutil
import subprocess

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, QUrl
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (QDialog, QDoubleSpinBox, QFrame, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton,
                               QScrollArea, QSizePolicy, QToolButton, QVBoxLayout, QWidget)

from .media import NO_WINDOW, build_sentences
from .widgets import Switch


def _t(sec: float) -> str:
    sec = max(0.0, sec)
    return f'{int(sec // 60)}:{sec % 60:04.1f}'


def lines_for(words: list[dict], clip: dict) -> list[dict]:
    """Caption lines of a moment: {'a', 'b', 'text'} with times relative to the clip start."""
    inside = [w for w in words if w['end'] > clip['start'] and w['start'] < clip['end']]
    out = []
    if any(w.get('le') for w in inside):   # lines the user already arranged in the editor
        cur: list[dict] = []
        for w in inside:
            cur.append(w)
            if w.get('le') or w is inside[-1]:
                out.append({'a': round(cur[0]['start'] - clip['start'], 2), 'b': round(cur[-1]['end'] - clip['start'], 2),
                            'text': ' '.join(x['word'].strip() for x in cur)})
                cur = []
        return out
    for s in build_sentences(inside, max_pause=0.6, max_words=10):
        out.append({'a': round(s['start'] - clip['start'], 2), 'b': round(s['end'] - clip['start'], 2), 'text': s['text'].strip()})
    return out


def apply_lines(words: list[dict], clip: dict, lines: list[dict]) -> None:
    """Replace the words inside the moment with the lines (in place). Word times are spread by word length."""
    start = clip['start']
    new_words = []
    for ln in sorted(lines, key=lambda x: x['a']):
        tokens = ln['text'].split()
        if not tokens or ln['b'] <= ln['a']: continue
        total = sum(len(t) + 1 for t in tokens); cur = start + ln['a']; span = ln['b'] - ln['a']
        for tok in tokens:
            d = span * (len(tok) + 1) / total
            new_words.append({'start': round(cur, 3), 'end': round(cur + d * 0.92, 3), 'word': ' ' + tok}); cur += d
        new_words[-1]['le'] = 1   # end of a line: the editor shows the same lines next time
    keep = [w for w in words if w['end'] <= clip['start'] or w['start'] >= clip['end']]
    words[:] = sorted(keep + new_words, key=lambda w: w['start'])


class _Row(QFrame):
    def __init__(self, dlg: 'CaptionDialog', line: dict):
        super().__init__(); self.dlg = dlg
        self.setObjectName('capRow')
        h = QHBoxLayout(self); h.setContentsMargins(8, 4, 6, 4); h.setSpacing(6)
        self.time = QToolButton(); self.time.setObjectName('capTime'); self.time.setCursor(Qt.PointingHandCursor)
        self.time.setToolTip('Показать этот момент в превью'); self.time.clicked.connect(lambda: dlg.focus_row(self))
        self.time.setFixedWidth(58); h.addWidget(self.time)
        self.a = QDoubleSpinBox(); self.b = QDoubleSpinBox()
        for sp in (self.a, self.b):
            sp.setDecimals(1); sp.setSingleStep(0.1); sp.setRange(0, dlg.length); sp.setFixedWidth(72); sp.setSuffix(' с')
            sp.valueChanged.connect(self._times_changed); h.addWidget(sp)
        self.a.setToolTip('Начало строки, секунды от начала момента'); self.b.setToolTip('Конец строки')
        self.edit = QLineEdit(line['text']); self.edit.setPlaceholderText('пустая строка будет удалена')
        f = self.edit.font(); f.setPointSizeF(f.pointSizeF() * 1.12); self.edit.setFont(f)
        self.edit.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed); self.edit.setMinimumHeight(34)
        self.edit.textEdited.connect(lambda _: dlg.changed())
        self.edit.installEventFilter(dlg.keys)
        h.addWidget(self.edit, 1)
        for text, tip, fn in (('▶', 'Прослушать строку (F5)', lambda: dlg.play(self)),
                              ('+', 'Добавить строку после этой', lambda: dlg.insert_after(self)),
                              ('✕', 'Удалить строку', lambda: dlg.delete_row(self))):
            b = QToolButton(); b.setText(text); b.setToolTip(tip); b.setFixedSize(30, 30); b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(fn); h.addWidget(b)
        self.set_times(line['a'], line['b'])
        self.show_times(dlg.times_on())

    def set_times(self, a: float, b: float):
        for sp, v in ((self.a, a), (self.b, b)):
            sp.blockSignals(True); sp.setValue(v); sp.blockSignals(False)
        self.time.setText(_t(a))

    def show_times(self, on: bool):
        self.a.setVisible(on); self.b.setVisible(on)

    def _times_changed(self, *_):
        if self.b.value() <= self.a.value(): self.b.blockSignals(True); self.b.setValue(min(self.dlg.length, self.a.value() + 0.3)); self.b.blockSignals(False)
        self.time.setText(_t(self.a.value())); self.dlg.changed()

    def line(self) -> dict:
        return {'a': round(self.a.value(), 2), 'b': round(self.b.value(), 2), 'text': ' '.join(self.edit.text().split())}


class _Keys(QObject):
    """Keyboard in a line: Enter / arrows / Ctrl+Enter split / Backspace join / F5 play."""

    def __init__(self, dlg: 'CaptionDialog'):
        super().__init__(dlg); self.dlg = dlg

    def eventFilter(self, obj, ev):
        if ev.type() == QEvent.FocusIn:
            row = self.dlg.row_of(obj)
            if row: self.dlg.focus_row(row, move_cursor=False)
        if ev.type() != QEvent.KeyPress: return False
        row = self.dlg.row_of(obj)
        if row is None: return False
        k, mods = ev.key(), ev.modifiers()
        if k in (Qt.Key_Return, Qt.Key_Enter):
            if mods & (Qt.ControlModifier | Qt.ShiftModifier): self.dlg.split(row)
            else: self.dlg.move(row, +1)
            return True
        if k == Qt.Key_Down: self.dlg.move(row, +1); return True
        if k == Qt.Key_Up: self.dlg.move(row, -1); return True
        if k == Qt.Key_F5: self.dlg.play(row); return True
        if k == Qt.Key_Backspace and row.edit.cursorPosition() == 0 and not row.edit.hasSelectedText():
            if self.dlg.join_up(row): return True
        return False


class CaptionDialog(QDialog):
    def __init__(self, window, clip: dict, preview_cls, focus_line: int = 0):
        super().__init__(window)
        self.win, self.clip = window, clip
        self.length = max(0.5, clip['end'] - clip['start'])
        self.dirty = False; self._player = None
        self.setWindowTitle(f"Субтитры — {clip.get('title') or 'момент'}")
        self.resize(1180, 780)
        self.setStyleSheet('#capRow{background:#151A22;border:1px solid #232A36;border-radius:10px;}'
                           '#capRow[current="true"]{border:1px solid #6E5CF0;background:#1B1F2E;}'
                           '#capTime{color:#9AA4B5;border:none;background:transparent;}'
                           '#capTime:hover{color:#FFFFFF;}')
        self.keys = _Keys(self)
        root = QVBoxLayout(self); root.setSpacing(12)

        # find & replace + times switch
        top = QHBoxLayout(); top.setSpacing(8)
        self.find = QLineEdit(); self.find.setPlaceholderText('Найти, например неверно распознанное имя')
        self.repl = QLineEdit(); self.repl.setPlaceholderText('Заменить на')
        b = QPushButton('Заменить везде'); b.setObjectName('soft'); b.clicked.connect(self.replace_all)
        self.repl.returnPressed.connect(self.replace_all)
        self.find_info = QLabel(''); self.find_info.setObjectName('muted')
        self.find.textChanged.connect(self._count)
        top.addWidget(self.find, 2); top.addWidget(self.repl, 2); top.addWidget(b); top.addWidget(self.find_info)
        top.addStretch(1)
        self.times = Switch('Время'); self.times.setToolTip('Показать начало и конец каждой строки, чтобы поправить тайминг')
        self.times.toggled.connect(lambda on: [r.show_times(on) for r in self.rows]); top.addWidget(self.times)
        root.addLayout(top)

        body = QHBoxLayout(); body.setSpacing(16)
        self.preview = preview_cls(window, speaker_option=False)
        body.addWidget(self.preview, 0, Qt.AlignTop)
        self.scroll = QScrollArea(); self.scroll.setWidgetResizable(True); self.scroll.setFrameShape(QFrame.NoFrame)
        self.holder = QWidget(); self.vbox = QVBoxLayout(self.holder); self.vbox.setSpacing(6); self.vbox.setContentsMargins(0, 0, 8, 0)
        self.vbox.addStretch(1)
        self.scroll.setWidget(self.holder); body.addWidget(self.scroll, 1)
        root.addLayout(body, 1)

        bottom = QHBoxLayout()
        hint = QLabel('Щёлкните по строке и пишите. Enter — следующая строка · ↑↓ — переход · Ctrl+Enter — разделить строку · '
                      'Backspace в начале — склеить с предыдущей · F5 — прослушать. Пустые строки удаляются.')
        hint.setObjectName('muted'); hint.setWordWrap(True); bottom.addWidget(hint, 1)
        add = QPushButton('+ Строка в конце'); add.setObjectName('ghost'); add.clicked.connect(lambda: self.insert_after(self.rows[-1] if self.rows else None))
        bottom.addWidget(add)
        cancel = QPushButton('Отмена'); cancel.setObjectName('ghost'); cancel.clicked.connect(self.reject); bottom.addWidget(cancel)
        save = QPushButton('Сохранить'); save.setObjectName('primary'); save.setDefault(False); save.setAutoDefault(False)
        save.clicked.connect(self.save); bottom.addWidget(save)
        root.addLayout(bottom)
        QShortcut(QKeySequence('Ctrl+S'), self, activated=self.save)

        # a private copy of the words: the preview shows the edits, the project changes only on «Сохранить»
        self.words = copy.deepcopy(window.analysis['words'])
        self.rows: list[_Row] = []
        for ln in lines_for(self.words, clip): self._add_row(ln)
        if not self.rows: self._add_row({'a': 0.0, 'b': min(2.0, self.length), 'text': ''})
        self._refresh_timer = QTimer(self); self._refresh_timer.setSingleShot(True); self._refresh_timer.timeout.connect(self._refresh_preview)
        self.preview.set_source(window.analysis['source'], clip['start'], clip['end'], self.words, at=clip['start'] + self.rows[0].line()['a'] + 0.15)
        self.current = None
        QTimer.singleShot(0, lambda: self.focus_row(self.rows[max(0, min(focus_line, len(self.rows) - 1))]))

    # ------------------------------------------------------------------ rows
    def times_on(self) -> bool:
        return self.times.isChecked() if hasattr(self, 'times') else False

    def _add_row(self, line: dict, at: int | None = None) -> _Row:
        row = _Row(self, line)
        idx = len(self.rows) if at is None else at
        self.rows.insert(idx, row); self.vbox.insertWidget(idx, row)
        return row

    def row_of(self, obj) -> _Row | None:
        for r in self.rows:
            if r.edit is obj: return r
        return None

    def focus_row(self, row: _Row, move_cursor: bool = True):
        if self.current is not None and self.current is not row and self.current in self.rows:
            self.current.setProperty('current', False); self.current.style().unpolish(self.current); self.current.style().polish(self.current)
        self.current = row
        row.setProperty('current', True); row.style().unpolish(row); row.style().polish(row)
        if move_cursor:
            row.edit.setFocus(); row.edit.setCursorPosition(len(row.edit.text()))
        self.scroll.ensureWidgetVisible(row, 0, 60)
        t = self.clip['start'] + min(self.length, row.line()['a'] + 0.15)
        if abs(self.preview.current_time() - t) > 0.05:
            self.preview.set_source(self.win.analysis['source'], self.clip['start'], self.clip['end'], self.words, at=t)

    def move(self, row: _Row, step: int):
        i = self.rows.index(row) + step
        if 0 <= i < len(self.rows): self.focus_row(self.rows[i])

    def insert_after(self, row: _Row | None):
        if row is None:
            line = {'a': 0.0, 'b': min(2.0, self.length), 'text': ''}; idx = 0
        else:
            i = self.rows.index(row); cur = row.line()
            nxt = self.rows[i + 1].line()['a'] if i + 1 < len(self.rows) else self.length
            if nxt - cur['b'] >= 0.4:      # free time after this line
                line = {'a': cur['b'] + 0.05, 'b': min(nxt - 0.05, cur['b'] + 2.5), 'text': ''}
            else:                          # no gap: the new line takes the second half of this one
                mid = round((cur['a'] + cur['b']) / 2, 2); row.set_times(cur['a'], mid)
                line = {'a': mid, 'b': cur['b'], 'text': ''}
            idx = i + 1
        new = self._add_row(line, idx); self.changed(); self.focus_row(new)

    def delete_row(self, row: _Row):
        i = self.rows.index(row); self.rows.remove(row); row.setParent(None); row.deleteLater()
        if self.current is row: self.current = None
        self.changed()
        if self.rows: self.focus_row(self.rows[min(i, len(self.rows) - 1)])

    def split(self, row: _Row):
        text, pos = row.edit.text(), row.edit.cursorPosition()
        left, right = text[:pos].rstrip(), text[pos:].lstrip()
        if not left or not right: self.insert_after(row); return
        cur = row.line()
        cut = round(cur['a'] + (cur['b'] - cur['a']) * len(left) / max(1, len(left) + len(right)), 2)
        row.edit.setText(left); row.set_times(cur['a'], cut)
        new = self._add_row({'a': cut, 'b': cur['b'], 'text': right}, self.rows.index(row) + 1)
        self.changed(); self.focus_row(new); new.edit.setCursorPosition(0)

    def join_up(self, row: _Row) -> bool:
        i = self.rows.index(row)
        if i == 0: return False
        prev = self.rows[i - 1]; p = prev.line(); c = row.line()
        joint = len(prev.edit.text().rstrip())
        prev.edit.setText((prev.edit.text().rstrip() + ' ' + row.edit.text().lstrip()).strip())
        prev.set_times(p['a'], max(p['b'], c['b']))
        self.rows.remove(row); row.setParent(None); row.deleteLater()
        if self.current is row: self.current = None
        self.changed(); self.focus_row(prev); prev.edit.setCursorPosition(joint + (1 if c['text'] else 0))
        return True

    # ------------------------------------------------------------------ edits
    def lines(self) -> list[dict]:
        return [ln for ln in (r.line() for r in self.rows) if ln['text']]

    def changed(self):
        self.dirty = True; self._refresh_timer.start(450)

    def _refresh_preview(self):
        apply_lines(self.words, self.clip, self.lines())
        self.preview.words = self.words; self.preview.request(50)
        self._count()

    def _count(self, *_):
        q = self.find.text().strip()
        if not q: self.find_info.setText(''); return
        n = sum(r.edit.text().lower().count(q.lower()) for r in self.rows)
        self.find_info.setText(f'найдено: {n}')

    def replace_all(self):
        q, rep = self.find.text().strip(), self.repl.text()
        if not q: return
        import re
        pat = re.compile(re.escape(q), re.IGNORECASE); n = 0
        for r in self.rows:
            new, k = pat.subn(rep, r.edit.text())
            if k: r.edit.setText(new); n += k
        self.find_info.setText(f'заменено: {n}')
        if n: self.changed()

    def play(self, row: _Row):
        ln = row.line(); src = self.win.analysis['source']
        a = self.clip['start'] + ln['a']; dur = max(0.4, ln['b'] - ln['a'])
        if self._player is not None:
            try: self._player.kill()
            except Exception: pass
        ffplay = shutil.which('ffplay')
        if ffplay:   # a small window with picture and sound, closes by itself
            self._player = subprocess.Popen([ffplay, '-autoexit', '-loglevel', 'quiet', '-window_title', 'Фраза', '-x', '560', '-y', '315',
                                             '-ss', f'{max(0.0, a - 0.3):.2f}', '-t', f'{dur + 0.6:.2f}', src], **NO_WINDOW)
            return
        try:
            from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
            if not hasattr(self, '_qt_player'):
                self._qt_player = QMediaPlayer(self); self._qt_out = QAudioOutput(self); self._qt_player.setAudioOutput(self._qt_out)
                self._qt_stop = QTimer(self); self._qt_stop.setSingleShot(True); self._qt_stop.timeout.connect(self._qt_player.stop)
            self._qt_player.setSource(QUrl.fromLocalFile(src)); self._qt_player.setPosition(int(max(0.0, a - 0.3) * 1000))
            self._qt_player.play(); self._qt_stop.start(int((dur + 0.6) * 1000))
        except Exception:
            QMessageBox.information(self, 'Прослушать', 'Не найден ffplay (входит в FFmpeg) — прослушивание недоступно.')

    # ------------------------------------------------------------------ finish
    def save(self):
        apply_lines(self.win.analysis['words'], self.clip, self.lines())
        self.clip['transcript'] = ' '.join(ln['text'] for ln in self.lines())
        self.win.captions_edited = True
        self.win._save_edited_captions()
        self.dirty = False
        self.accept()

    def reject(self):
        if self.dirty:
            ans = QMessageBox.question(self, 'Субтитры', 'Сохранить изменения?', QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel)
            if ans == QMessageBox.Cancel: return
            if ans == QMessageBox.Save: self.save(); return
        self._stop_player()
        super().reject()

    def accept(self):
        self._stop_player(); super().accept()

    def _stop_player(self):
        if self._player is not None:
            try: self._player.kill()
            except Exception: pass
