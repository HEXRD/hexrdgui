from PySide6.QtCore import QEvent, QMetaObject, QObject, Qt, Signal, Slot
from PySide6.QtGui import QKeyEvent

from hexrdgui.messages_widget import MessagesWidget
from hexrdgui.ui_loader import UiLoader


class ProgressDialog(QObject):
    cancel_clicked = Signal()

    def __init__(
        self, parent: QObject | None = None, *, close_on_cancel: bool = True
    ) -> None:
        super().__init__(parent)
        self.close_on_cancel = close_on_cancel

        loader = UiLoader()
        self.ui = loader.load_file(
            'progress_dialog.ui',
            parent,  # type: ignore[arg-type]
        )

        self.messages_widget = MessagesWidget(self.ui, capture_output=False)
        # Disable message widget buttons
        self.messages_widget.allow_copy = False
        self.messages_widget.allow_clear = False
        self.ui.messages_widget_layout.addWidget(self.messages_widget.ui)

        # By default, make the cancel button invisible
        self.cancel_visible = False

        # Some default window title and text
        self.setWindowTitle('Hexrd')
        self.setLabelText('Please wait...')

        self.block_escape_key_filter = BlockEscapeKeyFilter(self.ui)
        self.ui.installEventFilter(self.block_escape_key_filter)

        # No close button in the corner
        flags = self.ui.windowFlags()
        self.ui.setWindowFlags(
            (flags | Qt.WindowType.CustomizeWindowHint)
            & ~Qt.WindowType.WindowCloseButtonHint
        )

        self.setup_connections()

    def setup_connections(self) -> None:
        self.ui.installEventFilter(self)
        # Show the messages widget if a message is received
        self.messages_widget.message_written.connect(self.show_messages_widget)
        self.ui.cancel_button_box.rejected.connect(self.on_cancel_clicked)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        if obj is self.ui:
            if event.type() == QEvent.Type.Show:
                self.messages_widget.capture_output()
            elif event.type() == QEvent.Type.Hide:
                self.messages_widget.release_output()
        return super().eventFilter(obj, event)

    def on_cancel_clicked(self) -> None:
        if self.close_on_cancel:
            self.reject()
        else:
            self.ui.cancel_button_box.setEnabled(False)
            self.setWindowTitle('Cancelling...')
        self.cancel_clicked.emit()

    def show_messages_widget(self) -> None:
        self.messages_widget.ui.show()

    def clear_messages(self) -> None:
        self.messages_widget.clear_text()

    def shrink_later(self) -> None:
        QMetaObject.invokeMethod(
            self, '_adjust_size', Qt.ConnectionType.QueuedConnection
        )

    @Slot()
    def _adjust_size(self) -> None:
        self.ui.adjustSize()

    # We are copying some of the functions of QProgressDialog to ease
    # the transition to this...
    def setWindowTitle(self, title: str) -> None:
        self.ui.setWindowTitle(title)

    def setLabelText(self, text: str) -> None:
        self.ui.progress_label.setText(text)

    def setRange(self, minimum: int, maximum: int) -> None:
        self.ui.progress_bar.setRange(minimum, maximum)

    def value(self) -> int:
        return self.ui.progress_bar.value()

    def setValue(self, value: int) -> None:
        self.ui.progress_bar.setValue(value)

    def accept(self) -> None:
        self.ui.accept()

    def reject(self) -> None:
        self.ui.reject()

    def reset_messages(self) -> None:
        self.clear_messages()
        # Hide the messages widget until a message is received
        self.messages_widget.ui.hide()

        # Shrink the dialog to the size of the contents
        self.shrink_later()

    def show(self) -> None:
        self.reset_messages()
        self.ui.show()

    def hide(self) -> None:
        self.reset_messages()
        self.ui.hide()

    @Slot()
    def exec(self) -> None:
        self.reset_messages()
        self.ui.exec()

    def execlater(self) -> None:
        QMetaObject.invokeMethod(self, 'exec', Qt.ConnectionType.QueuedConnection)

    @property
    def cancel_visible(self) -> bool:
        return self.ui.cancel_button_box.isVisible()

    @cancel_visible.setter
    def cancel_visible(self, b: bool) -> None:
        self.ui.cancel_button_box.setVisible(b)


class BlockEscapeKeyFilter(QObject):
    # Prevent the user from closing the dialog with the escape key
    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        if (
            event.type() == QEvent.Type.KeyPress
            and isinstance(event, QKeyEvent)
            and event.key() == Qt.Key.Key_Escape
        ):
            return True
        return super().eventFilter(obj, event)
