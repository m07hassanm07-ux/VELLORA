"""A page editor with explicit selection, draft preview and transactional apply."""
from pathlib import Path
import sys

import pypdfium2 as pdfium
from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, Signal, QSize, QPropertyAnimation, QEasingCurve, QTimer
from PySide6.QtGui import QColor, QFont, QFontDatabase, QIcon, QImage, QImageReader, QKeySequence, QPainter, QPen, QPixmap, QShortcut, QTransform, QTextCursor
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDialog, QFrame,
    QDialogButtonBox, QDoubleSpinBox, QFileDialog, QFontComboBox, QFormLayout,
    QGraphicsScene, QGraphicsView, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QInputDialog,
    QMessageBox, QPlainTextEdit, QPushButton, QScrollArea, QSpinBox, QSplitter, QVBoxLayout, QWidget,
    QTableWidget, QTableWidgetItem, QMenu, QGraphicsOpacityEffect, QLineEdit, QGraphicsProxyWidget)

from .editing import (edit_page, following_flow_indexes, inspect_page, prepare_page,
                      insert_table, infer_table, replace_table, transform_objects,
                      reorder_objects, rotate_objects, configure_paragraph_option)
from .rendering import render_image, ensure_font_support, text_font
from .textlayout import extract_text, group_text
from .fonts import install_font

CONTEXT_BAR_STYLE = """
QFrame#contextBar { background: #182433; border: 1px solid #3d5063; border-radius: 10px; }
QFrame#contextBar QLabel, QFrame#contextBar QCheckBox { color: #f4f8fa; }
QFrame#contextBar QPushButton {
    background: #263b4b; color: #f4f8fa; border: 1px solid #526a7e; padding: 5px 9px;
}
QFrame#contextBar QPushButton:hover { background: #087a63; }
QFrame#contextBar QPushButton:focus { border-color: #80e2c6; }
QFrame#contextBar QPushButton:disabled { background: #202e3b; color: #a8b6c2; }
"""


class TableCellInput(QLineEdit):
    cancelled = Signal()

    def event(self, event):
        if event.type() == QEvent.Type.ShortcutOverride and event.key() == Qt.Key.Key_Escape:
            event.accept()
            return True
        return super().event(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.cancelled.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class EditCanvas(QGraphicsView):
    table_boundary_moved = Signal(str, int, float)
    region_selected = Signal(QRectF)
    rect_changed = Signal(QRectF)
    text_double_clicked = Signal(QPointF)
    delete_requested = Signal()
    point_toggled = Signal(QPointF)

    def __init__(self):
        super().__init__()
        self.setScene(QGraphicsScene(self))
        self.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        self.setBackgroundBrush(QColor('#dfe8ed'))
        self.setMinimumWidth(350)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.start = None
        self.selection = None
        self.handles = []
        self.drag_mode = None
        self.drag_origin = None
        self.drag_rect = None
        self.guide_items = []
        self.table_guides = {}
        self.table_drag = None
        self.table_cell_proxy = None
        self.page_bytes = None
        self.page_pixmap = None
        self.page_scale = 0
        self.zoom_factor = 1.0
        self.sharpen_timer = QTimer(self)
        self.sharpen_timer.setSingleShot(True)
        self.sharpen_timer.timeout.connect(self.sharpen_page)

    def set_page(self, data):
        self.table_guides = {}
        self.table_drag = None
        self.table_cell_proxy = None
        with pdfium.PdfDocument(data) as pdf:
            page = pdf[0]
            try:
                width, height = page.get_size()
            finally:
                page.close()
            scale = min(1.5, 1500/max(width, height))
            image = render_image(pdf, 0, scale)
        self.scene().clear(); self.selection = None; self.handles = []; self.guide_items = []
        self.page_bytes = data
        self.page_pixmap = self.scene().addPixmap(QPixmap.fromImage(image))
        self.page_pixmap.setScale(1/scale)
        self.page_scale = scale
        self.scene().setSceneRect(0, 0, width, height)
        self.fit_page_width()

    def fit_page_width(self):
        if self.sceneRect().width()<=0:return
        self.resetTransform()
        scale=max(.1,(self.viewport().width()-34)/self.sceneRect().width())
        self.scale(scale*self.zoom_factor,scale*self.zoom_factor)
        self.sharpen_timer.start(120)

    def sharpen_page(self):
        if self.page_bytes is None or self.page_pixmap is None:
            return
        rect = self.sceneRect()
        scale = min(self.transform().m11()*self.devicePixelRatioF(),
                    4600/max(rect.width(), rect.height(), 1),
                    (6_000_000/max(rect.width()*rect.height(), 1))**.5)
        if scale <= self.page_scale * 1.1:
            return
        try:
            with pdfium.PdfDocument(self.page_bytes) as document:
                image = render_image(document, 0, scale)
            self.page_pixmap.setPixmap(QPixmap.fromImage(image))
            self.page_pixmap.setScale(1/scale)
            self.page_scale = scale
        except (ValueError, RuntimeError, pdfium.PdfiumError):
            return

    def wheelEvent(self, event):
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            delta = event.angleDelta().y()
            if delta:
                self.zoom_factor = min(3, max(.2, self.zoom_factor * 1.25**(delta/120)))
                self.fit_page_width()
            event.accept()
            return
        super().wheelEvent(event)

    def highlight(self, rect):
        if self.selection is not None:
            self.scene().removeItem(self.selection)
            self.selection = None
        for handle in self.handles:
            if handle.scene() is not None:self.scene().removeItem(handle)
        self.handles=[]
        if rect and not rect.isEmpty():
            pen = QPen(QColor('#0e846c'), 0)
            self.selection = self.scene().addRect(rect, pen, QColor(19, 151, 120, 24))
            points=[rect.topLeft(),rect.topRight(),rect.bottomLeft(),rect.bottomRight(),
                QPointF(rect.center().x(),rect.top()),QPointF(rect.center().x(),rect.bottom()),
                QPointF(rect.left(),rect.center().y()),QPointF(rect.right(),rect.center().y())]
            radius=max(2.5,5/self.transform().m11())
            for point in points:
                self.handles.append(self.scene().addEllipse(point.x()-radius,point.y()-radius,radius*2,radius*2,
                    QPen(QColor('#087a63'),0),QColor('white')))

    def clear_guides(self):
        for item in self.guide_items:
            if item.scene() is not None:self.scene().removeItem(item)
        self.guide_items=[]

    def snap_rect(self, rect):
        """Snap edges and centres to the page with temporary alignment guides."""
        self.clear_guides()
        threshold=max(2,7/self.transform().m11());page=self.sceneRect();pen=QPen(QColor('#e0404b'),0,Qt.PenStyle.DashLine)
        x_targets=[page.left(),page.center().x(),page.right()]
        x_values=[rect.left(),rect.center().x(),rect.right()]
        best=min(((abs(value-target),target-value,target) for value in x_values for target in x_targets),key=lambda item:item[0])
        if best[0]<=threshold:
            rect.translate(best[1],0);self.guide_items.append(self.scene().addLine(best[2],page.top(),best[2],page.bottom(),pen))
        y_targets=[page.top(),page.center().y(),page.bottom()]
        y_values=[rect.top(),rect.center().y(),rect.bottom()]
        best=min(((abs(value-target),target-value,target) for value in y_values for target in y_targets),key=lambda item:item[0])
        if best[0]<=threshold:
            rect.translate(0,best[1]);self.guide_items.append(self.scene().addLine(page.left(),best[2],page.right(),best[2],pen))
        return rect

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.fit_page_width()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            point=self.mapToScene(event.position().toPoint())
            if self.table_cell_proxy is not None:
                if self.table_cell_proxy.geometry().contains(point):
                    super().mousePressEvent(event)
                else:
                    self.table_cell_proxy.widget().cancelled.emit()
                return
            for item in self.items(event.position().toPoint()):
                if isinstance(item, QGraphicsProxyWidget):
                    super().mousePressEvent(event)
                    return
                boundary = self.table_guides.get(item)
                if boundary is not None:
                    center = item.rect().center()
                    guide = self.scene().addLine(0, 0, 0, 0, QPen(QColor('#087a63'), 0, Qt.PenStyle.DashLine))
                    guide.setZValue(9)
                    self.guide_items.append(guide)
                    self.table_drag = (*boundary, point, center, guide)
                    event.accept()
                    return
            if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                self.point_toggled.emit(point);event.accept();return
            if self.selection is not None:
                rect=self.selection.rect();corners=[rect.topLeft(),rect.topRight(),rect.bottomLeft(),rect.bottomRight()]
                tolerance=max(6,10/self.transform().m11())
                for index,corner in enumerate(corners):
                    if (corner-point).manhattanLength()<=tolerance:
                        self.drag_mode=('resize',index);self.drag_origin=point;self.drag_rect=QRectF(rect);event.accept();return
                if rect.contains(point):
                    self.drag_mode=('move',0);self.drag_origin=point;self.drag_rect=QRectF(rect);event.accept();return
            self.start = point
            event.accept(); return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.table_drag is not None:
            axis, _, origin, center, guide = self.table_drag
            point = self.mapToScene(event.position().toPoint())
            rect = self.selection.rect()
            if axis == 'x':
                x = max(rect.left(), min(rect.right(), center.x() + point.x() - origin.x()))
                guide.setLine(x, rect.top(), x, rect.bottom())
            else:
                y = max(rect.top(), min(rect.bottom(), center.y() + point.y() - origin.y()))
                guide.setLine(rect.left(), y, rect.right(), y)
            event.accept()
            return
        if self.drag_mode is not None:
            point=self.mapToScene(event.position().toPoint());rect=QRectF(self.drag_rect)
            if self.drag_mode[0]=='move':
                rect.translate(point-self.drag_origin)
                if rect.left()<0:rect.moveLeft(0)
                if rect.top()<0:rect.moveTop(0)
                if rect.right()>self.sceneRect().right():rect.moveRight(self.sceneRect().right())
                if rect.bottom()>self.sceneRect().bottom():rect.moveBottom(self.sceneRect().bottom())
                rect=self.snap_rect(rect)
            else:
                index=self.drag_mode[1]
                if index==0:rect.setTopLeft(point)
                elif index==1:rect.setTopRight(point)
                elif index==2:rect.setBottomLeft(point)
                else:rect.setBottomRight(point)
                rect=rect.normalized().intersected(self.sceneRect())
            if rect.width()>=3 and rect.height()>=3:self.highlight(rect)
            event.accept();return
        if self.start is not None:
            rect = QRectF(self.start, self.mapToScene(event.position().toPoint())).normalized().intersected(self.sceneRect())
            self.highlight(rect); event.accept(); return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self.table_drag is not None and event.button() == Qt.MouseButton.LeftButton:
            axis, index, origin, _, _ = self.table_drag
            self.table_drag = None
            self.clear_guides()
            delta = self.mapToScene(event.position().toPoint()) - origin
            self.table_boundary_moved.emit(axis, index, delta.x() if axis == 'x' else delta.y())
            event.accept()
            return
        if self.drag_mode is not None and event.button()==Qt.MouseButton.LeftButton:
            rect=QRectF(self.selection.rect()) if self.selection is not None else QRectF()
            self.drag_mode=None;self.drag_origin=None;self.drag_rect=None
            self.clear_guides()
            if rect.width()>=3 and rect.height()>=3:self.rect_changed.emit(rect)
            event.accept();return
        if self.start is not None and event.button() == Qt.MouseButton.LeftButton:
            rect = QRectF(self.start, self.mapToScene(event.position().toPoint())).normalized().intersected(self.sceneRect())
            self.start = None
            self.region_selected.emit(rect); event.accept(); return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if self.table_cell_proxy is not None or isinstance(self.scene().focusItem(), QGraphicsProxyWidget):
            super().keyPressEvent(event)
            return
        if self.selection is not None and event.key() in (Qt.Key.Key_Left,Qt.Key.Key_Right,Qt.Key.Key_Up,Qt.Key.Key_Down):
            step=10 if event.modifiers() & Qt.KeyboardModifier.ShiftModifier else 1
            dx=(-step if event.key()==Qt.Key.Key_Left else step if event.key()==Qt.Key.Key_Right else 0)
            dy=(-step if event.key()==Qt.Key.Key_Up else step if event.key()==Qt.Key.Key_Down else 0)
            rect=self.selection.rect().translated(dx,dy).intersected(self.sceneRect())
            self.highlight(rect);self.rect_changed.emit(rect);event.accept();return
        if self.selection is not None and event.key()==Qt.Key.Key_Delete:
            self.delete_requested.emit();event.accept();return
        super().keyPressEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.drag_mode = self.drag_origin = self.drag_rect = self.start = None
            if any(isinstance(item, QGraphicsProxyWidget) for item in self.items(event.position().toPoint())):
                super().mouseDoubleClickEvent(event)
                return
            self.text_double_clicked.emit(self.mapToScene(event.position().toPoint()))
            event.accept(); return
        super().mouseDoubleClickEvent(event)


class TableEditorDialog(QDialog):
    def __init__(self,rows=None,parent=None):
        super().__init__(parent);self.setWindowTitle('محرر الجدول — VELLORA');self.resize(760,500)
        layout=QVBoxLayout(self);layout.addWidget(QLabel('حرّر الخلايا مباشرة، واسحب حدود العناوين لتغيير المقاسات، أو حدد عدة خلايا لدمجها.'))
        rows=rows or [['العنوان 1','العنوان 2'],['قيمة 1','قيمة 2']];columns=max(len(row) for row in rows)
        self.table=QTableWidget(len(rows),columns)
        for r,row in enumerate(rows):
            for c,value in enumerate(row):self.table.setItem(r,c,QTableWidgetItem(str(value)))
        layout.addWidget(self.table,1)
        tools=QHBoxLayout()
        for label,callback in [('إضافة صف',self.add_row),('حذف صف',self.remove_row),('إضافة عمود',self.add_column),('حذف عمود',self.remove_column),
                               ('دمج الخلايا',self.merge_cells),('فك الدمج',self.unmerge_cell)]:
            button=QPushButton(label);button.clicked.connect(callback);tools.addWidget(button)
        self.header=QCheckBox('الصف الأول عنوان');self.header.setChecked(True);self.rtl=QCheckBox('ترتيب الأعمدة من اليمين');self.rtl.setChecked(True)
        self.rtl.toggled.connect(self.update_table_direction)
        self.update_table_direction(self.rtl.isChecked())
        tools.addWidget(self.header);tools.addWidget(self.rtl);tools.addStretch();layout.addLayout(tools)
        style=QHBoxLayout();style.addWidget(QLabel('لون الحدود'))
        self.border_color=QComboBox()
        for label,value in [('كحلي','#334e5c'),('أسود','#172a32'),('رمادي','#7b8790'),('أحمر','#b62432')]:self.border_color.addItem(label,value)
        style.addWidget(self.border_color);style.addWidget(QLabel('السُمك'))
        self.border_width=QDoubleSpinBox();self.border_width.setRange(0,8);self.border_width.setSingleStep(.25);self.border_width.setValue(1);self.border_width.setMaximumWidth(70);style.addWidget(self.border_width)
        style.addWidget(QLabel('لون العنوان'));self.header_color=QComboBox()
        for label,value in [('أزرق فاتح','#dcefe9'),('رمادي فاتح','#e8edf0'),('أحمر فاتح','#f8dfe3'),('بدون لون','#ffffff')]:self.header_color.addItem(label,value)
        style.addWidget(self.header_color);style.addStretch();layout.addLayout(style)
        buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText('استخدام الجدول');buttons.button(QDialogButtonBox.StandardButton.Cancel).setText('إلغاء')
        buttons.accepted.connect(self.accept);buttons.rejected.connect(self.reject);layout.addWidget(buttons)

    def update_table_direction(self, rtl):
        self.table.setLayoutDirection(Qt.LayoutDirection.RightToLeft if rtl else Qt.LayoutDirection.LeftToRight)

    def add_row(self):
        row = self.table.currentRow()
        for top, _, height, _ in sorted(self.spans()):
            if top <= row < top + height:
                row = top + height - 1
        self.table.insertRow(row + 1 if row >= 0 else self.table.rowCount())

    def remove_row(self):
        row = self.table.currentRow()
        if row < 0 or self.table.rowCount() <= 1:
            return
        if any(top <= row < top + height for top, _, height, _ in self.spans()):
            QMessageBox.information(self, 'حذف الصف', 'فك دمج الخلايا في الصف قبل حذفه.')
            return
        self.table.removeRow(row)

    def add_column(self):
        column = self.table.currentColumn()
        for _, left, _, width in sorted(self.spans(), key=lambda span: span[1]):
            if left <= column < left + width:
                column = left + width - 1
        self.table.insertColumn(column + 1 if column >= 0 else self.table.columnCount())

    def remove_column(self):
        column = self.table.currentColumn()
        if column < 0 or self.table.columnCount() <= 1:
            return
        if any(left <= column < left + width for _, left, _, width in self.spans()):
            QMessageBox.information(self, 'حذف العمود', 'فك دمج الخلايا في العمود قبل حذفه.')
            return
        self.table.removeColumn(column)
    def merge_cells(self):
        ranges=self.table.selectedRanges()
        if len(ranges)!=1:
            QMessageBox.information(self,'دمج الخلايا','حدد نطاقًا مستطيلًا واحدًا من الخلايا أولًا.');return
        area=ranges[0];rows=area.rowCount();columns=area.columnCount()
        if rows==1 and columns==1:return
        for top, left, height, width in self.spans():
            if (top <= area.bottomRow() and top + height > area.topRow()
                    and left <= area.rightColumn() and left + width > area.leftColumn()):
                QMessageBox.information(self, 'دمج الخلايا', 'فك الدمج الموجود داخل النطاق أولًا.')
                return
        values=[]
        for row in range(area.topRow(),area.bottomRow()+1):
            for column in range(area.leftColumn(),area.rightColumn()+1):
                item=self.table.item(row,column)
                if item and item.text().strip():values.append(item.text().strip())
                if row!=area.topRow() or column!=area.leftColumn():self.table.setItem(row,column,QTableWidgetItem(''))
        self.table.setSpan(area.topRow(),area.leftColumn(),rows,columns)
        self.table.setItem(area.topRow(),area.leftColumn(),QTableWidgetItem(' '.join(values)))
    def unmerge_cell(self):
        row=max(0,self.table.currentRow());column=max(0,self.table.currentColumn())
        for anchor_row in range(self.table.rowCount()):
            for anchor_column in range(self.table.columnCount()):
                row_span=self.table.rowSpan(anchor_row,anchor_column);column_span=self.table.columnSpan(anchor_row,anchor_column)
                if anchor_row<=row<anchor_row+row_span and anchor_column<=column<anchor_column+column_span:
                    self.table.setSpan(anchor_row,anchor_column,1,1);return
    def values(self):
        return [[self.table.item(r,c).text() if self.table.item(r,c) else '' for c in range(self.table.columnCount())] for r in range(self.table.rowCount())]
    def spans(self):
        result=[];covered=set()
        for row in range(self.table.rowCount()):
            for column in range(self.table.columnCount()):
                if (row,column) in covered:continue
                row_span=self.table.rowSpan(row,column);column_span=self.table.columnSpan(row,column)
                if row_span>1 or column_span>1:
                    result.append((row,column,row_span,column_span))
                    covered.update((r,c) for r in range(row,row+row_span) for c in range(column,column+column_span))
        return result
    def column_widths(self):return [self.table.columnWidth(column) for column in range(self.table.columnCount())]
    def row_heights(self):return [self.table.rowHeight(row) for row in range(self.table.rowCount())]


class PageEditorDialog(QDialog):
    ocr_requested = Signal()
    navigate_requested = Signal(int)

    def __init__(self, data, parent=None, embedded=False):
        super().__init__(parent)
        ensure_font_support()
        self.embedded = embedded
        if embedded:
            self.setWindowFlags(Qt.WindowType.Widget)
        self.setWindowTitle('تعديل محتوى الصفحة — VELLORA')
        self.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        self.resize(1180, 820)
        self.data = prepare_page(data)
        self.initial_data = self.data
        self.history, self.future = [], []
        self.mode = 'select'
        self.image = None; self.image_opacity = 1.0; self.table_rows = None;self.table_indexes=[];self.table_header=True;self.table_rtl=True
        self.table_spans=[];self.table_column_widths=None;self.table_row_heights=None
        self.table_border_color='#334e5c';self.table_border_width=1;self.table_header_color='#dcefe9'
        self.element_clipboard = None
        self.loading = False
        self.draft = None
        self.pending = False
        layout = QVBoxLayout(self)
        toolbar = QHBoxLayout()
        def compact(label,callback,icon=None):
            button=QPushButton('' if icon else label);button.setToolTip(label);button.setAccessibleName(label);button.setStyleSheet('padding:3px 6px;min-height:18px;');button.clicked.connect(callback)
            if icon:
                button.setObjectName('lightIcon');button.setIcon(self.tool_icon(icon))
                button.setIconSize(QSize(18,18));button.setFixedSize(30,27)
            toolbar.addWidget(button);return button
        compact('تحديد عنصر على الورقة',self.select_mode,'edit');compact('نص جديد',self.new_text,'text');compact('إضافة صورة',self.choose_image,'image');compact('إدراج جدول',self.new_table,'table');compact('تحرير جدول',self.edit_existing_table,'table')
        compact('قص الصورة',self.crop_image,'scissors')
        compact('تدوير الصورة 90°',self.rotate_image,'rotate')
        compact('استبدال الصورة',self.replace_selected_image,'image')
        clipboard=QPushButton('العناصر');clipboard.setStyleSheet('padding:4px 8px;min-height:18px;');clipboard_menu=QMenu(clipboard)
        clipboard_menu.addAction('نسخ العنصر',self.copy_selected_element);clipboard_menu.addAction('لصق العنصر',self.paste_element);clipboard_menu.addAction('تكرار العنصر',self.duplicate_selected);clipboard.setMenu(clipboard_menu);toolbar.addWidget(clipboard)
        clipboard_menu.addSeparator()
        clipboard_menu.addAction('تحرير نص الصفحة كاملة…', self.edit_full_page_text)
        clipboard_menu.addAction('تصحيح نص OCR على الصفحة', lambda: self.group_mode.setCurrentIndex(self.group_mode.findData('ocr')))
        clipboard_menu.addAction('تحديد الفقرات', lambda: self.group_mode.setCurrentIndex(self.group_mode.findData('paragraph')))
        align=QPushButton('محاذاة');align.setStyleSheet('padding:4px 8px;min-height:18px;');align_menu=QMenu(align)
        for label,target in [('يسار الصفحة','left'),('منتصف أفقي','hcenter'),('يمين الصفحة','right'),
                             ('أعلى الصفحة','top'),('منتصف رأسي','vcenter'),('أسفل الصفحة','bottom')]:
            align_menu.addAction(label,lambda checked=False,value=target:self.align_selection(value))
        align.setMenu(align_menu);toolbar.addWidget(align)
        self.ocr_button=compact('OCR',self.ocr_requested.emit)
        self.undo_button=compact('تراجع',self.undo);self.redo_button=compact('إعادة',self.redo);toolbar.addStretch()
        previous=compact('‹ السابقة',lambda:self.navigate_page(-1));following=compact('التالية ›',lambda:self.navigate_page(1))
        layout.addLayout(toolbar)
        splitter = QSplitter(Qt.Orientation.Horizontal)
        self.canvas = EditCanvas(); self.canvas.region_selected.connect(self.pick_region)
        self.canvas.table_boundary_moved.connect(self.resize_table_boundary)
        self.canvas.rect_changed.connect(self.set_rect)
        self.canvas.text_double_clicked.connect(self.direct_pick)
        self.canvas.delete_requested.connect(self.delete_selected)
        self.canvas.point_toggled.connect(self.toggle_pick)
        self.direct_editor = None
        self.direct_proxy = None
        self.direct_toolbar_proxy = None
        self._direct_sync = False
        self._flow_base_rect = None
        self._selection_base_rect = None
        self._selection_text_style = None
        panel = QWidget(); panel.setMaximumWidth(395); panel.setMinimumWidth(300)
        controls = QVBoxLayout(panel)
        self.status = QLabel(); self.status.setWordWrap(True); controls.addWidget(self.status)
        self.group_mode = QComboBox()
        for label, value in [('تحديد فقرة', 'paragraph'), ('تحديد كلمة', 'word'), ('تحديد العنصر الأصلي', 'object'), ('تصحيح نص OCR', 'ocr')]:
            self.group_mode.addItem(label, value)
        self.group_mode.currentIndexChanged.connect(self.reload)
        controls.addWidget(self.group_mode)
        self.objects = QListWidget(); self.objects.setMaximumHeight(135)
        self.objects.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.objects.itemSelectionChanged.connect(self.object_selected); controls.addWidget(self.objects)
        self.text = QPlainTextEdit(); self.text.setPlaceholderText('اكتب النص الجديد هنا…')
        self.text.setMaximumHeight(125); self.text.textChanged.connect(self.mark_pending)
        controls.addWidget(self.text)
        form = QFormLayout()
        self.font = QFontComboBox(); self.font.setCurrentFont(QFont('Segoe UI'))
        self.font.currentFontChanged.connect(self.mark_pending); form.addRow('الخط', self.font)
        import_font = QPushButton('استيراد خط TTF / OTF…'); import_font.clicked.connect(self.import_font)
        form.addRow('', import_font)
        self.size = QDoubleSpinBox(); self.size.setRange(4, 200); self.size.setDecimals(1); self.size.setValue(16)
        self.size.valueChanged.connect(self.mark_pending); form.addRow('حجم الخط', self.size)
        self.bold = QCheckBox('خط عريض'); self.bold.toggled.connect(self.mark_pending); form.addRow('', self.bold)
        self.auto_fit = QCheckBox('ملاءمة النص تلقائيًا داخل المساحة'); self.auto_fit.setChecked(True)
        self.auto_fit.toggled.connect(self.mark_pending); form.addRow('', self.auto_fit)
        self.flow_following = QCheckBox('تحريك المحتوى التالي مع تمدد الفقرة'); self.flow_following.setChecked(True)
        self.flow_following.setToolTip('يحافظ على حجم الخط ويحرّك عناصر العمود الموجودة أسفل الفقرة عند زيادة النص.')
        self.flow_following.toggled.connect(self.mark_pending); form.addRow('', self.flow_following)
        self.color = QComboBox()
        for label, value in [('أسود', '#172a32'), ('أزرق', '#174b91'), ('أخضر', '#087a63'), ('أحمر', '#b62432')]:
            self.color.addItem(label, value)
        self.color.currentIndexChanged.connect(self.mark_pending); form.addRow('اللون', self.color)
        self.alignment = QComboBox()
        for label, value in [('تلقائي', 'auto'), ('يمين', 'right'), ('وسط', 'center'), ('يسار', 'left')]: self.alignment.addItem(label, value)
        self.alignment.currentIndexChanged.connect(self.mark_pending); form.addRow('المحاذاة', self.alignment)
        self.opacity=QDoubleSpinBox();self.opacity.setRange(.1,1);self.opacity.setSingleStep(.1);self.opacity.setValue(1)
        self.opacity.setDecimals(1);self.opacity.valueChanged.connect(self.image_opacity_changed);form.addRow('شفافية الصورة',self.opacity)
        self.geometry = []
        for label, default in [('من اليسار %', 10), ('من أعلى %', 10), ('العرض %', 70), ('الارتفاع %', 12)]:
            spin = QDoubleSpinBox(); spin.setRange(0, 100); spin.setDecimals(2); spin.setValue(default)
            spin.valueChanged.connect(self.geometry_changed); self.geometry.append(spin); form.addRow(label, spin)
        controls.addLayout(form)
        preview = QPushButton('معاينة التعديل'); preview.clicked.connect(self.preview_change); controls.addWidget(preview)
        self.before_after_button=QPushButton('عرض قبل / بعد');self.before_after_button.setEnabled(False)
        self.before_after_button.clicked.connect(self.toggle_before_after);controls.addWidget(self.before_after_button)
        self.showing_after=True
        self.apply_button = QPushButton('تطبيق على الصفحة'); self.apply_button.clicked.connect(self.apply_change); controls.addWidget(self.apply_button)
        self.delete_button = QPushButton('حذف المحدد'); self.delete_button.clicked.connect(self.delete_selected); controls.addWidget(self.delete_button)
        controls.addStretch()
        hint = QLabel('تجميع الكلمات والفقرات تقديري. يُختار الخط الأصلي إذا كان متاحًا، وإلا يُستخدم بديل. راجع المعاينة قبل التطبيق.')
        hint.setWordWrap(True); controls.addWidget(hint)
        # Keep the detailed model controls available internally, but expose the
        # common formatting commands as a compact floating-style bar above the
        # page. Text itself is edited in place on the PDF canvas.
        self.format_bar=QWidget();quick = QHBoxLayout(self.format_bar);quick.setContentsMargins(2,2,2,2);quick.setSpacing(4)
        quick.addWidget(QLabel('الخط')); quick.addWidget(self.font, 2)
        quick.addWidget(QLabel('الحجم')); quick.addWidget(self.size)
        quick.addWidget(self.group_mode)
        quick.addWidget(self.bold); quick.addWidget(self.color)
        quick.addWidget(self.alignment); quick.addWidget(self.auto_fit); quick.addWidget(self.flow_following)
        quick.addStretch(); quick.addWidget(preview);quick.addWidget(self.before_after_button);quick.addWidget(self.delete_button); quick.addWidget(self.apply_button)
        layout.addWidget(self.format_bar);self.format_bar.hide()
        self.image_bar = QFrame(objectName='contextBar')
        self.image_bar.setStyleSheet(CONTEXT_BAR_STYLE)
        image_quick=QHBoxLayout(self.image_bar);image_quick.setContentsMargins(8,4,8,4);image_quick.setSpacing(5)
        image_quick.addWidget(QLabel('خصائص الصورة'))
        replace=QPushButton('استبدال');replace.clicked.connect(self.replace_selected_image);image_quick.addWidget(replace)
        crop=QPushButton('قص');crop.clicked.connect(self.crop_image);image_quick.addWidget(crop)
        rotate=QPushButton('تدوير 90°');rotate.clicked.connect(self.rotate_image);image_quick.addWidget(rotate)
        image_quick.addWidget(QLabel('الشفافية'));image_quick.addWidget(self.opacity)
        front=QPushButton('للأمام');front.clicked.connect(lambda:self.reorder_selected(True));image_quick.addWidget(front)
        back=QPushButton('للخلف');back.clicked.connect(lambda:self.reorder_selected(False));image_quick.addWidget(back)
        align_image=QPushButton('محاذاة');align_image_menu=QMenu(align_image)
        for label,target in [('يسار','left'),('وسط أفقي','hcenter'),('يمين','right'),('أعلى','top'),('وسط رأسي','vcenter'),('أسفل','bottom')]:
            align_image_menu.addAction(label,lambda checked=False,value=target:self.align_selection(value))
        align_image.setMenu(align_image_menu);image_quick.addWidget(align_image)
        image_quick.addStretch()
        image_delete=QPushButton('حذف');image_delete.setStyleSheet('color:#ff9aa5;');image_delete.clicked.connect(self.delete_selected);image_quick.addWidget(image_delete)
        image_apply=QPushButton('✓ تطبيق');image_apply.clicked.connect(self.apply_change);image_quick.addWidget(image_apply)
        layout.addWidget(self.image_bar);self.image_bar.hide()
        self.table_bar = QFrame(objectName='contextBar')
        self.table_bar.setStyleSheet(CONTEXT_BAR_STYLE)
        table_quick=QHBoxLayout(self.table_bar);table_quick.setContentsMargins(8,4,8,4);table_quick.setSpacing(5)
        table_quick.addWidget(QLabel('خصائص الجدول'))
        edit_cells=QPushButton('تحرير الخلايا');edit_cells.clicked.connect(self.edit_table_values);table_quick.addWidget(edit_cells)
        self.table_header_quick=QCheckBox('صف عنوان');self.table_header_quick.setChecked(True);self.table_header_quick.toggled.connect(self.table_header_changed);table_quick.addWidget(self.table_header_quick)
        self.table_rtl_quick=QCheckBox('من اليمين');self.table_rtl_quick.setChecked(True);self.table_rtl_quick.toggled.connect(self.table_rtl_changed);table_quick.addWidget(self.table_rtl_quick)
        table_quick.addWidget(QLabel('سمك الحدود'));self.table_border_quick=QDoubleSpinBox();self.table_border_quick.setRange(0,8);self.table_border_quick.setSingleStep(.5);self.table_border_quick.setValue(1);self.table_border_quick.setMaximumWidth(70);self.table_border_quick.valueChanged.connect(self.table_border_changed);table_quick.addWidget(self.table_border_quick)
        table_quick.addStretch()
        self.table_preview_button = QPushButton('معاينة الجدول')
        self.table_preview_button.clicked.connect(self.preview_change)
        table_quick.addWidget(self.table_preview_button)
        self.table_compare_button = QPushButton('عرض قبل / بعد')
        self.table_compare_button.setEnabled(False)
        self.table_compare_button.clicked.connect(self.toggle_before_after)
        table_quick.addWidget(self.table_compare_button)
        table_apply=QPushButton('✓ تطبيق');table_apply.clicked.connect(self.apply_change);table_quick.addWidget(table_apply)
        layout.addWidget(self.table_bar);self.table_bar.hide()
        # Retain non-visual selection/geometry controls as state holders without
        # showing the former side panel.
        panel.setParent(self); panel.hide()
        splitter.addWidget(self.canvas); splitter.setStretchFactor(0, 1)
        layout.addWidget(splitter, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText('إنهاء التعديل')
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText('إلغاء جميع تعديلات الصفحة')
        buttons.accepted.connect(self.finish); buttons.rejected.connect(self.reject); layout.addWidget(buttons)
        self.font.currentFontChanged.connect(self.update_direct_style)
        self.size.valueChanged.connect(self.update_direct_style)
        self.bold.toggled.connect(self.update_direct_style)
        self.alignment.currentIndexChanged.connect(self.update_direct_style)
        self.color.currentIndexChanged.connect(self.update_direct_style)
        self.shortcuts = []
        for keys, callback in [('Ctrl+Return', self.apply_change), ('Ctrl+Enter', self.apply_change),
                               ('Ctrl+Z', self.undo), ('Ctrl+Shift+Z', self.redo),
                               ('Ctrl+Y', self.redo), ('Ctrl+D', self.duplicate_selected),
                               ('Escape', self.discard_direct_edit)]:
            shortcut = QShortcut(QKeySequence(keys), self)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(callback); self.shortcuts.append(shortcut)
        self.reload()

    def reveal_bar(self,bar):
        """Show a contextual bar with a restrained enterprise fade."""
        bar.show();effect=QGraphicsOpacityEffect(bar);bar.setGraphicsEffect(effect);effect.setOpacity(0)
        animation=QPropertyAnimation(effect,b'opacity',effect);animation.setDuration(150)
        animation.setStartValue(0.0);animation.setEndValue(1.0);animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        def clear_effect():
            if bar.graphicsEffect() is effect:
                bar.setGraphicsEffect(None)
        animation.finished.connect(clear_effect, Qt.ConnectionType.QueuedConnection)
        animation.start(QPropertyAnimation.DeletionPolicy.DeleteWhenStopped)

    def tool_icon(self,name):
        root=Path(getattr(sys,'_MEIPASS',Path(__file__).resolve().parents[1]));packaged=root/'icons'/f'{name}.svg';development=Path(__file__).resolve().parents[1]/'assets'/'icons'/f'{name}.svg'
        return QIcon(str(packaged if packaged.is_file() else development))

    def import_font(self):
        path, _ = QFileDialog.getOpenFileName(self, 'استيراد خط', '', 'ملفات الخطوط (*.ttf *.otf *.ttc)')
        if not path:
            return
        try:families=install_font(path)
        except Exception as exc:
            QMessageBox.warning(self,'استيراد الخط',str(exc));return
        self.font.setCurrentFont(QFont(families[0]))
        self.status.setText(f'تم استيراد الخط: {families[0]}. سيظهر بعد إعادة تشغيل VELLORA؛ تأكد من امتلاك ترخيص استخدامه وتوزيعه.')

    def reload(self):
        self.loading = True
        grouping = self.group_mode.currentData()
        self.width, self.height, self.entries = inspect_page(self.data, ocr_only=grouping == 'ocr')
        if grouping != 'ocr':
            self.entries = group_text(self.data, self.entries, grouping)
        self.objects.clear()
        for entry in self.entries:
            label = ('نص: ' + (entry.text.replace('\n', ' ')[:90] or 'نص غير قابل للاستخراج')) if entry.kind == 'text' else 'صورة'
            item = QListWidgetItem(label); item.setToolTip(entry.text); self.objects.addItem(item)
        self.loading = False
        self.mode = 'select'; self.image = None; self.text.clear(); self.draft = None
        self.update_compare_controls()
        self.canvas.set_page(self.data)
        if grouping == 'ocr':
            pen = QPen(QColor('#087a63'), 0, Qt.PenStyle.DotLine)
            for entry in self.entries:
                self.canvas.scene().addRect(QRectF(*entry.rect), pen)
        self.direct_editor = None; self.direct_proxy = None; self.direct_toolbar_proxy = None
        self._flow_base_rect = None
        self._selection_base_rect = None
        self.status.setText(f'{len(self.entries)} عنصرًا نصيًا أو صورة قابلًا للتحديد' if self.entries else 'لا توجد نصوص أو صور مستقلة قابلة للتعديل. يمكنك إضافة نص أو صورة؛ النص داخل المسح الضوئي يحتاج OCR.')
        self.ocr_button.setVisible(not bool(self.entries))
        self.delete_button.setEnabled(False)
        self.undo_button.setEnabled(bool(self.history)); self.redo_button.setEnabled(bool(self.future))
        self.pending = False
        self.format_bar.hide()
        self.image_bar.hide();self.table_bar.hide()

    def selected_entries(self):
        return [self.entries[self.objects.row(item)] for item in self.objects.selectedItems()]

    def selected_indexes(self):
        return list(dict.fromkeys(index for entry in self.selected_entries() for index in (entry.indices or (entry.index,))))

    def selected_chars(self):
        return tuple(dict.fromkeys(index for entry in self.selected_entries() for index in entry.chars))

    def copy_selected_element(self):
        selected=self.selected_entries()
        if not selected or any(entry.kind!='text' for entry in selected):
            QMessageBox.information(self,'نسخ عنصر','حدد نصًا أو فقرة قابلة للتحرير أولًا.');return
        rect=self.rect()
        self.element_clipboard={'text':self.text.toPlainText(),'rect':QRectF(rect),
            'font':self.font.currentFont().family(),'size':self.size.value(),'bold':self.bold.isChecked(),
            'color':self.color.currentData(),'alignment':self.alignment.currentData()}
        self.status.setText('تم نسخ العنصر. استخدم «لصق عنصر» أو Ctrl+D لإنشاء نسخة داخل الصفحة.')

    def paste_element(self):
        item=self.element_clipboard
        if not item:
            QMessageBox.information(self,'لصق عنصر','انسخ عنصرًا نصيًا داخل المحرر أولًا.');return
        self.loading=True;self.objects.clearSelection();self.loading=False
        self.canvas.set_page(self.data);self.direct_editor=None;self.direct_proxy=None;self.direct_toolbar_proxy=None
        self.mode='text';self.image=None;self.text.setPlainText(item['text'])
        self.font.setCurrentFont(QFont(item['font']));self.size.setValue(item['size']);self.bold.setChecked(item['bold'])
        color_index=self.color.findData(item['color'])
        if color_index>=0:self.color.setCurrentIndex(color_index)
        self.alignment.setCurrentIndex(max(0,self.alignment.findData(item['alignment'])))
        rect=QRectF(item['rect']);rect.translate(12,12)
        if rect.right()>self.width:rect.moveRight(self.width)
        if rect.bottom()>self.height:rect.moveBottom(self.height)
        self.set_rect(rect);self.open_direct_editor();self.pending=True
        self.status.setText('تم لصق نسخة جديدة. حرّكها أو عدّلها ثم انقر خارجها للحفظ.')

    def duplicate_selected(self):
        if not self.selected_entries():
            return
        self.copy_selected_element()
        if self.direct_editor is not None and self.pending:
            try:self.commit(self.draft if self.draft is not None else self.make_change())
            except Exception as exc:QMessageBox.warning(self,'تعذر التكرار',str(exc));return
        if self.element_clipboard:self.paste_element()

    def set_rect(self, rect):
        self.loading = True
        values = [rect.x()/self.width*100, rect.y()/self.height*100, rect.width()/self.width*100, rect.height()/self.height*100]
        for spin, value in zip(self.geometry, values):
            spin.setValue(value)
        self.loading = False
        self.canvas.highlight(self.rect())
        self.clear_draft()
        self.pending = True

    def align_selection(self, target):
        """Align the selected object/group to the page without a side panel."""
        if not self.selected_entries():
            QMessageBox.information(self,'المحاذاة','حدد نصًا أو صورة على الورقة أولًا.');return
        rect=self.rect()
        if target=='left':rect.moveLeft(0)
        elif target=='hcenter':rect.moveCenter(QPointF(self.width/2,rect.center().y()))
        elif target=='right':rect.moveRight(self.width)
        elif target=='top':rect.moveTop(0)
        elif target=='vcenter':rect.moveCenter(QPointF(rect.center().x(),self.height/2))
        elif target=='bottom':rect.moveBottom(self.height)
        else:return
        self.set_rect(rect)
        self.status.setText('تمت محاذاة العنصر. اضغط تطبيق أو انقر خارجه لحفظ موضعه.')

    def reorder_selected(self, front=True):
        indexes=self.selected_indexes()
        if not indexes:return
        try:self.commit(reorder_objects(self.data,indexes,front))
        except Exception as exc:QMessageBox.warning(self,'ترتيب العناصر',str(exc))

    def toggle_pick(self, point):
        hits=[index for index,entry in enumerate(self.entries) if QRectF(*entry.rect).adjusted(-2,-2,2,2).contains(point)]
        hits.sort(key=lambda index:(self.entries[index].kind!='text',self.entries[index].rect[2]*self.entries[index].rect[3]))
        if not hits:return
        item=self.objects.item(hits[0]);self.loading=True;item.setSelected(not item.isSelected());self.loading=False
        self.object_selected()

    def rect(self):
        x, y, w, h = [spin.value() for spin in self.geometry]
        return QRectF(x*self.width/100, y*self.height/100, w*self.width/100, h*self.height/100)

    def geometry_changed(self, *_):
        if not self.loading:
            self.mark_pending(); self.canvas.highlight(self.rect())

    def mark_pending(self, *_):
        if not self.loading:
            self.clear_draft(); self.pending = True

    def clear_draft(self, *_):
        if self.loading:
            return
        if self.draft is not None:
            self.draft = None; self.canvas.set_page(self.data); self.canvas.highlight(self.rect())
        self.showing_after = True
        self.update_compare_controls()

    def update_compare_controls(self):
        label = 'عرض قبل / بعد'
        if self.draft is not None:
            label = 'عرض الأصل' if self.showing_after else 'عرض التعديل'
        for button in (self.before_after_button, self.table_compare_button):
            button.setEnabled(self.draft is not None)
            button.setText(label)

    def object_selected(self):
        if self.loading:
            return
        self.clear_draft()
        selected = self.selected_entries()
        self.delete_button.setEnabled(bool(selected))
        if not selected:
            return
        self.mode = 'select'; self.image = None
        bounds = QRectF(*selected[0].rect)
        for entry in selected[1:]:
            bounds = bounds.united(QRectF(*entry.rect))
        text_entries = [entry for entry in selected if entry.kind == 'text']
        only_text = len(text_entries) == len(selected)
        font_notice = ''
        self.text.setPlainText(''.join(entry.text for entry in text_entries))
        if only_text:
            sample = text_entries[0]
            size = max(4, min(200, sample.size))
            self.size.setValue(size)
            family = sample.family.split('+')[-1]
            aliases = {'Helvetica': 'Arial', 'Times-Roman': 'Times New Roman', 'Courier': 'Courier New'}
            family = aliases.get(family, family)
            available = {name.casefold(): name for name in QFontDatabase.families()}
            installed_family = available.get(family.casefold())
            if installed_family is None:
                # Embedded PDF resources frequently use PostScript names such
                # as SegoeUI, while Windows lists the family as Segoe UI.
                target_name = ''.join(char for char in family.casefold() if char.isalnum())
                candidates = [
                    name for key, name in available.items()
                    if ''.join(char for char in key if char.isalnum()) == target_name
                ]
                if len(candidates) == 1:
                    installed_family = candidates[0]
            if installed_family is None and self.group_mode.currentData() != 'ocr':
                font_notice = f'عند إعادة كتابة النص، سيُستخدم Segoe UI بدل «{family}» لأنه غير متاح على الجهاز.'
            family = installed_family or 'Segoe UI'
            self.font.setCurrentFont(QFont(family)); self.bold.setChecked(sample.bold)
            color_index = self.color.findData(sample.color)
            if color_index < 0:
                self.color.addItem('اللون الأصلي', sample.color); color_index = self.color.count()-1
            self.color.setCurrentIndex(color_index)
            self.alignment.setCurrentIndex(max(0, self.alignment.findData(sample.alignment)))
            # Glyph bounds exclude font ascenders/line leading; reserve room for
            # a complete newly shaped line. The exact box remains user-editable.
            bounds.setTop(max(0, bounds.top()-size*.25))
            bounds.setHeight(max(bounds.height(), size*1.9))
            self.reveal_bar(self.format_bar)
            self.image_bar.hide();self.table_bar.hide()
        else:
            self.format_bar.hide();self.image_bar.setVisible(any(entry.kind=='image' for entry in selected));self.table_bar.hide()
        bounds = bounds.intersected(QRectF(0, 0, self.width, self.height))
        self.set_rect(bounds)
        self._flow_base_rect = QRectF(bounds) if only_text and self.group_mode.currentData() == 'paragraph' else None
        self._selection_base_rect = QRectF(bounds)
        self._selection_text_style = self.current_text_style() if only_text else None
        self.status.setText(font_notice or f'تم تحديد {len(selected)} عنصر. الاستبدال أو الحذف يخص العناصر المحددة فقط.')
        self.pending = False
        if only_text:
            self.open_direct_editor()
            if font_notice and self.direct_editor is not None:
                self.direct_editor.setToolTip(font_notice)
            if self.group_mode.currentData() == 'object':
                self._selection_base_rect = self.rect()

    def direct_pick(self, point):
        """Open the text beneath a double click directly on the page."""
        if self.mode in ('table', 'edit_table') and self.draft is not None and self.showing_after:
            if self.rect().contains(point):
                self.open_table_cell(point)
            return
        self.pick_region(QRectF(point, point))

    def open_direct_editor(self):
        """Place an editor over the original text box and grow it as needed."""
        if not self.selected_entries() and self.mode != 'text':
            return
        if self.direct_proxy is not None and self.direct_proxy.scene() is not None:
            self.canvas.scene().removeItem(self.direct_proxy)
        rect = self.rect()
        rect.setWidth(max(rect.width(), self.size.value() * 4))
        rect.setHeight(max(rect.height(), self.size.value() * 1.9))
        rect = rect.intersected(QRectF(0, 0, self.width, self.height))
        self.set_rect(rect)
        editor = QPlainTextEdit()
        editor.setPlainText(self.text.toPlainText())
        editor.setFrameStyle(0)
        editor.setStyleSheet('QPlainTextEdit { background: rgba(255,255,255,242); border: 2px solid #2f80ed; border-radius: 4px; padding: 5px; selection-background-color: #bcd8ff; }')
        proxy = self.canvas.scene().addWidget(editor)
        proxy.setGeometry(rect)
        proxy.setZValue(20)
        self.direct_editor, self.direct_proxy = editor, proxy
        editor.textChanged.connect(self.direct_text_changed)
        editor.document().documentLayout().documentSizeChanged.connect(self.grow_direct_editor)
        self.update_direct_style()
        floating = QWidget()
        floating.setStyleSheet('QWidget { background: #24323d; color: white; } QPushButton { min-height: 24px; padding: 3px 10px; }')
        floating_layout = QHBoxLayout(floating); floating_layout.setContentsMargins(4, 3, 4, 3); floating_layout.setSpacing(4)
        mini_font = QFontComboBox(); mini_font.setCurrentFont(self.font.currentFont()); mini_font.setMaximumWidth(145)
        mini_font.setAccessibleName('خط النص على الصفحة')
        mini_font.setToolTip('الخط'); mini_font.currentFontChanged.connect(self.font.setCurrentFont); floating_layout.addWidget(mini_font)
        mini_size = QDoubleSpinBox(); mini_size.setRange(4,200); mini_size.setValue(self.size.value()); mini_size.setMaximumWidth(65)
        mini_size.setToolTip('حجم الخط'); mini_size.valueChanged.connect(self.size.setValue); floating_layout.addWidget(mini_size)
        mini_bold = QPushButton('B'); mini_bold.setCheckable(True); mini_bold.setChecked(self.bold.isChecked()); mini_bold.setMaximumWidth(36)
        mini_bold.setToolTip('خط عريض'); mini_bold.toggled.connect(self.bold.setChecked); floating_layout.addWidget(mini_bold)
        mini_color=QComboBox();mini_color.setMaximumWidth(78);mini_color.setToolTip('لون النص')
        for label,value in [('أسود','#172a32'),('أخضر','#087a63'),('أزرق','#174b91'),('أحمر','#b62432')]:mini_color.addItem(label,value)
        current_color=mini_color.findData(self.color.currentData());mini_color.setCurrentIndex(max(0,current_color))
        mini_color.currentIndexChanged.connect(lambda *_:self.color.setCurrentIndex(max(0,self.color.findData(mini_color.currentData()))))
        floating_layout.addWidget(mini_color)
        mini_align = QComboBox(); mini_align.addItem('يمين','right'); mini_align.addItem('وسط','center'); mini_align.addItem('يسار','left')
        mini_align.setCurrentIndex(max(0,mini_align.findData(self.alignment.currentData())));mini_align.setToolTip('المحاذاة')
        mini_align.currentIndexChanged.connect(lambda *_:self.alignment.setCurrentIndex(max(0,self.alignment.findData(mini_align.currentData()))))
        floating_layout.addWidget(mini_align)
        bullets=QPushButton('• قائمة');bullets.setToolTip('قائمة نقطية');bullets.clicked.connect(lambda:self.format_direct_list(False));floating_layout.addWidget(bullets)
        numbers=QPushButton('1. قائمة');numbers.setToolTip('قائمة رقمية');numbers.clicked.connect(lambda:self.format_direct_list(True));floating_layout.addWidget(numbers)
        save = QPushButton('✓ تطبيق'); save.clicked.connect(self.apply_change); floating_layout.addWidget(save)
        cancel = QPushButton('إلغاء'); cancel.clicked.connect(self.discard_direct_edit); floating_layout.addWidget(cancel)
        toolbar_proxy = self.canvas.scene().addWidget(floating); toolbar_proxy.setZValue(21)
        floating.adjustSize()
        toolbar_y = rect.top() - floating.sizeHint().height() - 4
        if toolbar_y < 0: toolbar_y = rect.bottom() + 4
        toolbar_proxy.setPos(max(0, min(rect.left(), self.width - floating.sizeHint().width())), toolbar_y)
        self.direct_toolbar_proxy = toolbar_proxy
        editor.setFocus(); editor.selectAll()
        self.status.setText('عدّل النص في مكانه. انقر خارج المربع للحفظ تلقائيًا، أو استخدم Ctrl+Enter للتطبيق وEsc للإلغاء.')

    def format_direct_list(self, numbered=False):
        if self.direct_editor is None:return
        lines=self.direct_editor.toPlainText().splitlines()
        cleaned=[]
        for index,line in enumerate(lines,1):
            body=line.strip()
            if not body:cleaned.append('');continue
            if body.startswith('• '):body=body[2:]
            else:
                head,separator,tail=body.partition('. ')
                if separator and head.isdigit():body=tail
            cleaned.append((f'{index}. ' if numbered else '• ')+body)
        self.direct_editor.setPlainText('\n'.join(cleaned));self.direct_editor.moveCursor(QTextCursor.MoveOperation.End)

    def direct_text_changed(self):
        if self._direct_sync or self.direct_editor is None:
            return
        self._direct_sync = True
        self.text.setPlainText(self.direct_editor.toPlainText())
        self._direct_sync = False
        self.mark_pending()

    def grow_direct_editor(self, size):
        """Grow a paragraph, optionally reserving room to move following content."""
        if self.direct_proxy is None or self.direct_proxy.scene() is None:
            return
        rect = self.direct_proxy.geometry()
        wanted_height=max(self.size.value()*1.9,size.height()+14)
        selected=set(self.selected_indexes());bottom=self.height
        flow = (self.flow_following.isChecked() and self.group_mode.currentData() == 'paragraph'
                and self._flow_base_rect is not None)
        candidates=[]
        for entry in self.entries:
            indexes=set(entry.indices or (entry.index,))
            if indexes & selected:continue
            other=QRectF(*entry.rect)
            horizontal=min(rect.right(),other.right())-max(rect.left(),other.left())
            same_column=horizontal>min(rect.width(),other.width())*.25
            below=(other.top()>=self._flow_base_rect.bottom()-1 if flow
                   else other.top()>rect.top()+self.size.value())
            if same_column and below:
                if flow:candidates.append(other)
                else:bottom=min(bottom,other.top()-5)
        if flow and candidates:
            available=max(0,self.height-max(other.bottom() for other in candidates))
            bottom=min(self.height,self._flow_base_rect.bottom()+available)
        available_height = max(1, min(self.height, bottom) - rect.top())
        rect.setHeight(min(available_height, wanted_height))
        self.direct_proxy.setGeometry(rect)
        self.set_rect(rect)

    def update_direct_style(self, *_):
        if self.direct_editor is None:
            return
        font = text_font(self.font.currentFont().family(), self.size.value(), self.bold.isChecked())
        # Scene coordinates are PDF points, independent of the Windows DPI.
        font.setPixelSize(max(1, round(self.size.value())))
        self.direct_editor.setFont(font)
        document = self.direct_editor.document()
        document.setDefaultTextOption(configure_paragraph_option(
            document.defaultTextOption(), self.alignment.currentData()
        ))
        color = QColor(self.color.currentData())
        if color.isValid():
            palette = self.direct_editor.palette()
            palette.setColor(palette.ColorRole.Text, color)
            self.direct_editor.setPalette(palette)

    def discard_direct_edit(self):
        if self.direct_editor is not None:
            self.reload()

    def select_mode(self):
        self.clear_draft(); self.mode = 'select'; self.image = None
        self.format_bar.hide();self.image_bar.hide();self.table_bar.hide()
        self.status.setText('انقر عنصرًا، أو اسحب مستطيلًا حول النص لتحديد عدة عناصر.')

    def pick_region(self, rect):
        if (self.direct_proxy is not None and self.pending
                and not self.direct_proxy.geometry().contains(rect.center())):
            try:
                self.commit(self.draft if self.draft is not None else self.make_change())
            except Exception as exc:
                QMessageBox.warning(self, 'تعذر التعديل', str(exc)); return
        self.clear_draft()
        if self.mode in ('text', 'image', 'table'):
            if rect.width() < 3 or rect.height() < 3:
                current = self.rect(); current.moveTopLeft(rect.topLeft())
                rect = current.intersected(QRectF(0, 0, self.width, self.height))
            self.set_rect(rect); return
        if rect.width() < 3 and rect.height() < 3:
            point = rect.topLeft()
            hits = [i for i, e in enumerate(self.entries) if QRectF(*e.rect).adjusted(-2, -2, 2, 2).contains(point)]
            # Prefer a small text object over a background scan/image.
            hits.sort(key=lambda i: (self.entries[i].kind != 'text', self.entries[i].rect[2]*self.entries[i].rect[3]))
            chosen = hits[:1]
        else:
            chosen = [i for i, e in enumerate(self.entries) if rect.contains(QRectF(*e.rect).center())]
        self.loading = True; self.objects.clearSelection()
        for index in chosen:
            self.objects.item(index).setSelected(True)
        self.loading = False
        if chosen:
            self.object_selected()
        else:
            self.delete_button.setEnabled(False); self.canvas.highlight(None)
            self.status.setText('لم يقع نص قابل للتعديل داخل التحديد. اختر «نص جديد» لإضافة نص هنا.')

    def edit_full_page_text(self):
        from io import BytesIO
        from pypdf import PdfReader, PdfWriter

        try:
            source = self.make_change() if self.pending and self.draft is None else self.draft or self.data
            original = extract_text(source).strip()
            if not original:
                QMessageBox.information(self, 'تحرير نص الصفحة', 'لا يوجد نص قابل للاستخراج. استخدم OCR أولًا للصفحات الممسوحة ضوئيًا.')
                return
            reader = PdfReader(BytesIO(source))
            if reader.pages[0].get('/Annots'):
                QMessageBox.information(self, 'تحرير نص الصفحة', 'تحتوي الصفحة على روابط أو تعليقات أو حقول. استخدم التحرير المباشر لتعديل النص على الصفحة.')
                return
            dialog = QDialog(self)
            dialog.setWindowTitle('تحرير نص الصفحة كاملة')
            dialog.resize(690, 540)
            layout = QVBoxLayout(dialog)
            note = QLabel('حرّر النص ثم أعد إنشاء الصفحة بالمقاس نفسه. في هذا الوضع تُستبدل الصفحة بتخطيط نصي جديد، وتُحذف الصور والجداول والتنسيقات الأصلية منها.')
            note.setWordWrap(True)
            layout.addWidget(note)
            editor = QPlainTextEdit()
            editor.setPlainText(original)
            layout.addWidget(editor, 1)
            buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
            buttons.button(QDialogButtonBox.StandardButton.Ok).setText('إعادة إنشاء الصفحة')
            def rebuild():
                revised = editor.toPlainText().strip()
                if revised == original:
                    dialog.reject()
                    return
                try:
                    writer = PdfWriter()
                    writer.add_blank_page(self.width, self.height)
                    blank = BytesIO()
                    writer.write(blank)
                    margin = min(36, self.width * .08, self.height * .08)
                    result = edit_page(blank.getvalue(), text=revised,
                                       rect=(margin, margin, self.width-2*margin, self.height-2*margin),
                                       family=self.font.currentFont().family(), size=self.size.value(),
                                       auto_fit=False)
                except ValueError as exc:
                    QMessageBox.warning(dialog, 'تحرير نص الصفحة', str(exc))
                    return
                self.commit(result)
                dialog.accept()
            buttons.accepted.connect(rebuild)
            buttons.rejected.connect(dialog.reject)
            layout.addWidget(buttons)
            dialog.exec()
        except Exception as exc:
            QMessageBox.warning(self, 'تحرير نص الصفحة', str(exc))

    def new_text(self):
        self.clear_draft(); self.objects.clearSelection(); self.mode = 'text'; self.image = None
        self.text.clear(); self.size.setValue(16)
        self.set_rect(QRectF(self.width*.1, self.height*.1, self.width*.7, self.height*.12))
        self.reveal_bar(self.format_bar)
        self.image_bar.hide();self.table_bar.hide()
        self.status.setText('نص جديد: ارسم مكانه على الصفحة، واكتب النص ثم عاين التعديل.')
        self.open_direct_editor()

    def choose_image(self):
        path, _ = QFileDialog.getOpenFileName(self, 'إضافة صورة', '', 'صور (*.png *.jpg *.jpeg *.bmp *.tif *.tiff *.webp)')
        if not path:
            return
        reader = QImageReader(path); reader.setAutoTransform(True)
        image = reader.read()
        if image.isNull():
            QMessageBox.warning(self, 'الصورة', 'تعذر قراءة الصورة.'); return
        self.clear_draft(); self.objects.clearSelection(); self.mode = 'image'; self.image = image;self.image_opacity=1;self.opacity.setValue(1)
        self.format_bar.hide();self.reveal_bar(self.image_bar);self.table_bar.hide()
        self.set_rect(QRectF(self.width*.1, self.height*.1, self.width*.4, self.height*.3))
        self.status.setText(f'الصورة: {Path(path).name}. ارسم مكانها ثم عاين التعديل؛ ستُحفظ نسبة أبعادها.')

    def replace_selected_image(self):
        selected=self.selected_entries()
        if len(selected)!=1 or selected[0].kind!='image':
            QMessageBox.information(self,'استبدال الصورة','حدد صورة واحدة داخل الصفحة أولًا.');return
        path,_=QFileDialog.getOpenFileName(self,'استبدال الصورة','', 'صور (*.png *.jpg *.jpeg *.bmp *.tif *.tiff *.webp)')
        if not path:return
        reader=QImageReader(path);reader.setAutoTransform(True);image=reader.read()
        if image.isNull():QMessageBox.warning(self,'الصورة','تعذر قراءة الصورة.');return
        self.clear_draft();self.mode='replace_image';self.image=image;self.image_opacity=1;self.opacity.setValue(1)
        self.reveal_bar(self.image_bar)
        self.status.setText('تم اختيار الصورة البديلة. حرّك الإطار أو غيّر حجمه ثم اضغط «تطبيق على الصفحة».')

    def rotate_image(self):
        if self.image is None:
            indexes=self.selected_indexes()
            if not indexes:QMessageBox.information(self,'تدوير العنصر','حدد صورة أو عنصرًا أولًا.');return
            rect=self.rect()
            try:self.commit(rotate_objects(self.data,indexes,(rect.x(),rect.y(),rect.width(),rect.height()),90))
            except Exception as exc:QMessageBox.warning(self,'تدوير العنصر',str(exc))
            return
        self.image=self.image.transformed(QTransform().rotate(90),Qt.TransformationMode.SmoothTransformation)
        self.mark_pending();self.status.setText('تم تدوير الصورة 90 درجة. عاينها أو طبّقها على الصفحة.')

    def crop_image(self):
        if self.image is None:
            QMessageBox.information(self,'قص الصورة','أضف صورة أو اختر صورة بديلة أولًا.');return
        value,ok=QInputDialog.getText(self,'قص الصورة','أدخل نسب القص من اليسار، أعلى، اليمين، أسفل. مثال: 10,5,10,5',text='0,0,0,0')
        if not ok:return
        try:
            values=[float(part.strip()) for part in value.replace('،',',').split(',')]
            if len(values)!=4 or any(number<0 or number>=90 for number in values) or values[0]+values[2]>=95 or values[1]+values[3]>=95:raise ValueError
        except ValueError:
            QMessageBox.warning(self,'قص الصورة','اكتب أربع نسب صحيحة، ويجب أن يتبقى جزء من الصورة.');return
        left,top,right,bottom=values;w=self.image.width();h=self.image.height()
        x=round(w*left/100);y=round(h*top/100);width=round(w*(100-left-right)/100);height=round(h*(100-top-bottom)/100)
        self.image=self.image.copy(x,y,max(1,width),max(1,height));self.mark_pending()
        self.status.setText('تم قص الصورة. يمكنك تغيير حجمها أو تدويرها ثم تطبيقها.')

    def image_opacity_changed(self,value):
        self.image_opacity=float(value)
        if self.image is not None:self.mark_pending()

    def processed_image(self):
        if self.image is None or self.image_opacity>=.999:return self.image
        result=QImage(self.image.size(),QImage.Format.Format_ARGB32_Premultiplied);result.fill(Qt.GlobalColor.transparent)
        painter=QPainter(result);painter.setOpacity(self.image_opacity);painter.drawImage(0,0,self.image);painter.end();return result

    def table_header_changed(self,value):
        if self.mode in ('table','edit_table'):self.table_header=bool(value);self.mark_pending()

    def table_rtl_changed(self,value):
        if self.mode in ('table','edit_table'):self.table_rtl=bool(value);self.mark_pending()

    def table_border_changed(self,value):
        if self.mode in ('table','edit_table'):self.table_border_width=float(value);self.mark_pending()

    def edit_table_values(self):
        if self.mode not in ('table','edit_table') or not self.table_rows:return
        dialog=TableEditorDialog(self.table_rows,self)
        dialog.header.setChecked(self.table_header);dialog.rtl.setChecked(self.table_rtl);dialog.border_width.setValue(self.table_border_width)
        for row, column, height, width in self.table_spans:
            dialog.table.setSpan(row, column, height, width)
        for column, width in enumerate(self.table_column_widths or []):
            dialog.table.setColumnWidth(column, width)
        for row, height in enumerate(self.table_row_heights or []):
            dialog.table.setRowHeight(row, height)
        for selector, value in ((dialog.border_color, self.table_border_color),
                                (dialog.header_color, self.table_header_color)):
            index = selector.findData(value)
            if index < 0:
                selector.addItem(value, value)
                index = selector.count() - 1
            selector.setCurrentIndex(index)
        if dialog.exec()!=QDialog.DialogCode.Accepted:return
        self.table_rows=dialog.values();self.table_spans=dialog.spans();self.table_column_widths=dialog.column_widths();self.table_row_heights=dialog.row_heights()
        self.table_header=dialog.header.isChecked();self.table_rtl=dialog.rtl.isChecked();self.table_border_width=dialog.border_width.value()
        self.table_border_color=dialog.border_color.currentData();self.table_header_color=dialog.header_color.currentData()
        self.table_header_quick.setChecked(self.table_header);self.table_rtl_quick.setChecked(self.table_rtl);self.table_border_quick.setValue(self.table_border_width)
        self.mark_pending();self.status.setText('تم تحديث خلايا الجدول. غيّر حجمه على الورقة ثم اضغط تطبيق.')

    def new_table(self):
        dialog=TableEditorDialog(parent=self)
        if dialog.exec()!=QDialog.DialogCode.Accepted:return
        rows=dialog.values()
        self.clear_draft();self.objects.clearSelection();self.mode='table';self.image=None;self.table_rows=rows;self.table_indexes=[]
        self.format_bar.hide();self.image_bar.hide();self.reveal_bar(self.table_bar)
        self.table_header=dialog.header.isChecked();self.table_rtl=dialog.rtl.isChecked()
        self.table_spans=dialog.spans();self.table_column_widths=dialog.column_widths();self.table_row_heights=dialog.row_heights()
        self.table_border_color=dialog.border_color.currentData();self.table_border_width=dialog.border_width.value();self.table_header_color=dialog.header_color.currentData()
        self.table_header_quick.setChecked(self.table_header);self.table_rtl_quick.setChecked(self.table_rtl);self.table_border_quick.setValue(self.table_border_width)
        self.set_rect(QRectF(self.width*.1,self.height*.15,self.width*.8,min(self.height*.6,max(80,len(rows)*35))))
        self.status.setText('اسحب لتحديد مساحة الجدول ثم عاينه. النص والخطوط ستبقى عناصر متجهة داخل PDF.')

    def edit_existing_table(self):
        raw_entries=inspect_page(self.data)[2];selection=self.rect()
        inferred=infer_table(raw_entries,(selection.x(),selection.y(),selection.width(),selection.height()))
        if inferred is None:
            QMessageBox.information(self,'تحرير الجدول','حدد مستطيلًا يشمل جدولًا يحتوي صفين وعمودين على الأقل، ثم حاول مرة أخرى.');return
        rows,indexes,bounds=inferred;dialog=TableEditorDialog(rows,self)
        if dialog.exec()!=QDialog.DialogCode.Accepted:return
        self.clear_draft();self.mode='edit_table';self.image=None;self.table_rows=dialog.values();self.table_indexes=indexes
        self.format_bar.hide();self.image_bar.hide();self.reveal_bar(self.table_bar)
        self.table_header=dialog.header.isChecked();self.table_rtl=dialog.rtl.isChecked()
        self.table_spans=dialog.spans();self.table_column_widths=dialog.column_widths();self.table_row_heights=dialog.row_heights()
        self.table_border_color=dialog.border_color.currentData();self.table_border_width=dialog.border_width.value();self.table_header_color=dialog.header_color.currentData();self.set_rect(QRectF(*bounds))
        self.table_header_quick.setChecked(self.table_header);self.table_rtl_quick.setChecked(self.table_rtl);self.table_border_quick.setValue(self.table_border_width)
        self.status.setText(f'تم التعرف على جدول من {len(rows)} صفوف. عدّل حجمه ثم اضغط «تطبيق على الصفحة».')

    def current_text_style(self):
        return (self.text.toPlainText(), self.font.currentFont().family(), self.size.value(),
                self.bold.isChecked(), self.color.currentData(), self.alignment.currentData())

    def make_change(self):
        if self.mode=='table':
            rect=self.rect();return insert_table(self.data,(rect.x(),rect.y(),rect.width(),rect.height()),self.table_rows,
                family=self.font.currentFont().family(),size=self.size.value(),header=self.table_header,rtl=self.table_rtl,
                spans=self.table_spans,column_widths=self.table_column_widths,row_heights=self.table_row_heights,
                border_color=self.table_border_color,border_width=self.table_border_width,header_color=self.table_header_color)
        if self.mode=='edit_table':
            rect=self.rect();return replace_table(self.data,self.table_indexes,(rect.x(),rect.y(),rect.width(),rect.height()),self.table_rows,
                family=self.font.currentFont().family(),size=self.size.value(),header=self.table_header,rtl=self.table_rtl,
                spans=self.table_spans,column_widths=self.table_column_widths,row_heights=self.table_row_heights,
                border_color=self.table_border_color,border_width=self.table_border_width,header_color=self.table_header_color)
        indexes = self.selected_indexes() if self.mode in ('select','replace_image') else []
        if self.mode == 'select' and not indexes:
            raise ValueError('حدد نصًا لتعديله، أو اختر «نص جديد» أو «إضافة صورة».')
        if self.mode == 'select' and any(e.kind != 'text' for e in self.selected_entries()):
            if self._selection_base_rect is None:
                raise ValueError('أعد تحديد العناصر قبل تحريكها.')
            source=self._selection_base_rect;target=self.rect()
            return transform_objects(self.data,indexes,
                (source.x(),source.y(),source.width(),source.height()),
                (target.x(),target.y(),target.width(),target.height()))
        rect = self.rect()
        original = self._selection_base_rect
        if (self.mode == 'select' and self.group_mode.currentData() == 'object'
                and original is not None
                and self._selection_text_style == self.current_text_style()
                and abs(rect.width() - original.width()) <= .1
                and abs(rect.height() - original.height()) <= .1):
            dx, dy = rect.x() - original.x(), rect.y() - original.y()
            if abs(dx) <= .1 and abs(dy) <= .1:
                return self.data
            bounds = QRectF(*self.selected_entries()[0].rect)
            for entry in self.selected_entries()[1:]:
                bounds = bounds.united(QRectF(*entry.rect))
            target = bounds.translated(dx, dy)
            return transform_objects(
                self.data, indexes, (bounds.x(), bounds.y(), bounds.width(), bounds.height()),
                (target.x(), target.y(), target.width(), target.height()),
            )
        move_indexes=[];move_down=0.0
        base = self._flow_base_rect
        if (self.mode == 'select' and self.flow_following.isChecked()
                and self.group_mode.currentData() == 'paragraph' and base is not None
                and abs(rect.x() - base.x()) <= .1 and abs(rect.y() - base.y()) <= .1):
            move_down = max(0.0, rect.height() - base.height())
            if move_down>.01:
                move_indexes=following_flow_indexes(inspect_page(self.data)[2],indexes,
                    (self._flow_base_rect.x(),self._flow_base_rect.y(),self._flow_base_rect.width(),self._flow_base_rect.height()),
                    move_down,self.height)
        return edit_page(self.data, indexes, text=None if self.mode in ('image','replace_image') else self.text.toPlainText(),
            image=self.processed_image() if self.mode in ('image','replace_image') else None,
            rect=(rect.x(), rect.y(), rect.width(), rect.height()), size=self.size.value(),
            family=self.font.currentFont().family(), color=self.color.currentData(), bold=self.bold.isChecked(),
            alignment=self.alignment.currentData(),
            selected_chars=(self.selected_chars() or None) if self.mode == 'select' else None,
            auto_fit=self.auto_fit.isChecked() and move_down <= .01,
            move_indexes=move_indexes, move_down=move_down,
            invisible_text=self.mode == 'select' and self.group_mode.currentData() == 'ocr')

    def preview_change(self):
        try:
            self.draft = self.make_change(); self.canvas.set_page(self.draft)
            self.showing_after = True
            self.update_compare_controls()
            if self.mode in ('table', 'edit_table'):
                self.canvas.highlight(self.rect())
                self.show_table_boundaries()
            self.status.setText('هذه معاينة فقط. اضغط «تطبيق على الصفحة» للاحتفاظ بها داخل المحرر.')
        except Exception as exc:
            QMessageBox.warning(self, 'تعذر التعديل', str(exc))

    def toggle_before_after(self):
        if self.draft is None:return
        self.showing_after=not self.showing_after
        self.canvas.set_page(self.draft if self.showing_after else self.data)
        self.update_compare_controls()
        if self.mode in ('table', 'edit_table'):
            self.canvas.highlight(self.rect())
            if self.showing_after:
                self.show_table_boundaries()

    def table_parts(self, axis):
        columns = axis == 'x'
        count = max(map(len, self.table_rows)) if columns else len(self.table_rows)
        values = self.table_column_widths if columns else self.table_row_heights
        parts = list(values) if values and len(values) == count else [100] * count
        return parts[::-1] if columns and self.table_rtl else parts

    def open_table_cell(self, point):
        rect = self.rect()
        columns = self.table_parts('x')
        rows = self.table_parts('y')

        def edges(parts, start, length):
            total = sum(parts)
            positions = [start]
            for part in parts:
                positions.append(positions[-1] + length * part / total)
            return positions

        xs = edges(columns, rect.left(), rect.width())
        ys = edges(rows, rect.top(), rect.height())
        visual = next((i for i, edge in enumerate(xs[1:]) if point.x() <= edge), len(columns)-1)
        row = next((i for i, edge in enumerate(ys[1:]) if point.y() <= edge), len(rows)-1)
        column = len(columns)-1-visual if self.table_rtl else visual
        height = width = 1
        for top, left, rowspan, colspan in self.table_spans:
            if top <= row < top+rowspan and left <= column < left+colspan:
                row, column, height, width = top, left, rowspan, colspan
                break
        visual = len(columns)-column-width if self.table_rtl else column
        old_row = self.table_rows[row]
        original = old_row[column] if column < len(old_row) else ''
        field = TableCellInput(original)
        field.setMinimumSize(0, 0)
        field.setLayoutDirection(Qt.LayoutDirection.RightToLeft if self.table_rtl else Qt.LayoutDirection.LeftToRight)
        field.setToolTip('Enter لتأكيد قيمة الخلية، وEsc للإلغاء')
        proxy = self.canvas.scene().addWidget(field)
        self.canvas.table_cell_proxy = proxy
        proxy.setZValue(20)
        proxy.setGeometry(QRectF(xs[visual], ys[row], xs[visual+width]-xs[visual], ys[row+height]-ys[row]))

        def close_cell():
            self.canvas.table_cell_proxy = None
            self.canvas.scene().removeItem(proxy)
            proxy.deleteLater()

        def commit_cell():
            value = field.text()
            close_cell()
            if value == original:
                return
            updated = old_row + [''] * max(0, column+1-len(old_row))
            updated[column] = value
            self.table_rows[row] = updated
            before = self.draft
            self.preview_change()
            if self.draft is before:
                self.table_rows[row] = old_row

        field.cancelled.connect(close_cell)
        field.returnPressed.connect(commit_cell)
        field.setFocus()
        field.selectAll()

    def show_table_boundaries(self):
        rect = self.rect()
        radius = 5 / self.canvas.transform().m11()
        for axis in ('x', 'y'):
            parts = self.table_parts(axis)
            offset = 0
            for index, part in enumerate(parts[:-1]):
                offset += part / sum(parts)
                x = rect.left() + rect.width() * offset if axis == 'x' else rect.left()
                y = rect.top() if axis == 'x' else rect.top() + rect.height() * offset
                handle = self.canvas.scene().addRect(
                    x-radius, y-radius, radius*2, radius*2,
                    QPen(QColor('white')), QColor('#087a63'),
                )
                handle.setZValue(10)
                handle.setCursor(Qt.CursorShape.SizeHorCursor if axis == 'x' else Qt.CursorShape.SizeVerCursor)
                self.canvas.table_guides[handle] = (axis, index)

    def resize_table_boundary(self, axis, index, delta):
        rect = self.rect()
        extent = rect.width() if axis == 'x' else rect.height()
        parts = self.table_parts(axis)
        total = sum(parts)
        minimum = min(12 * total / extent, parts[index], parts[index + 1])
        change = round(max(minimum - parts[index],
                           min(delta * total / extent, parts[index + 1] - minimum)))
        if not change:
            return
        parts[index] += change
        parts[index + 1] -= change
        attribute = 'table_column_widths' if axis == 'x' else 'table_row_heights'
        previous = getattr(self, attribute)
        setattr(self, attribute, parts[::-1] if axis == 'x' and self.table_rtl else parts)
        before = self.draft
        self.preview_change()
        if self.draft is before:
            setattr(self, attribute, previous)

    def commit(self, data):
        if data == self.data:
            self.reload()
            return
        self.history.append(self.data); self.history = self.history[-30:]
        self.future.clear(); self.data = data; self.reload()

    def apply_change(self):
        if self.canvas.table_cell_proxy is not None:
            QMessageBox.information(self, 'تحرير الخلية', 'اضغط Enter لتأكيد قيمة الخلية أو Esc لإلغائها قبل تطبيق الجدول.')
            return
        try:
            self.commit(self.draft if self.draft is not None else self.make_change())
        except ValueError as exc:
            if 'هذا الخط المضمّن لا يسمح بتعديل جزء' in str(exc):
                selected=set(self.selected_indexes())
                self.group_mode.setCurrentIndex(self.group_mode.findData('object'))
                self.loading=True
                self.objects.clearSelection()
                for row,entry in enumerate(self.entries):
                    if entry.kind=='text' and entry.index in selected:
                        self.objects.item(row).setSelected(True)
                self.loading=False
                if self.objects.selectedItems():self.object_selected()
                self.status.setText('الخط المضمّن يتطلب تعديل عنصر النص كاملًا. حُدد العنصر على الورقة؛ عدّل النص ثم اضغط تطبيق.')
                return
            QMessageBox.warning(self, 'تعذر التعديل', str(exc))
        except Exception as exc:
            QMessageBox.warning(self, 'تعذر التعديل', str(exc))

    def delete_selected(self):
        indexes = self.selected_indexes()
        if indexes:
            try:
                self.commit(edit_page(self.data, indexes, selected_chars=self.selected_chars() or None))
            except Exception as exc:
                QMessageBox.warning(self, 'تعذر الحذف', str(exc))

    def undo(self):
        if self.history:
            self.future.append(self.data); self.data = self.history.pop(); self.reload()

    def redo(self):
        if self.future:
            self.history.append(self.data); self.data = self.future.pop(); self.reload()

    def navigate_page(self,direction):
        if self.pending or self.draft is not None:
            try:self.commit(self.draft if self.draft is not None else self.make_change())
            except Exception as exc:QMessageBox.warning(self,'تعذر الانتقال',str(exc));return
        self.navigate_requested.emit(direction)

    def finish(self):
        if self.pending or self.draft is not None:
            question = QMessageBox(self)
            question.setWindowTitle('تعديل لم يُطبّق')
            question.setText('يوجد تعديل في أدوات التحرير لم يُطبّق على الصفحة بعد.')
            apply = question.addButton('تطبيق وإنهاء', QMessageBox.ButtonRole.AcceptRole)
            discard = question.addButton('تجاهل هذا التعديل وإنهاء', QMessageBox.ButtonRole.DestructiveRole)
            question.addButton('متابعة التحرير', QMessageBox.ButtonRole.RejectRole)
            question.exec()
            if question.clickedButton() == apply:
                try:
                    self.commit(self.draft if self.draft is not None else self.make_change())
                except Exception as exc:
                    QMessageBox.warning(self, 'تعذر التعديل', str(exc)); return
            elif question.clickedButton() != discard:
                return
        self.accept()
