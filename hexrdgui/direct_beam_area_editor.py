import copy

from PySide6.QtGui import QColor
from PySide6.QtWidgets import QColorDialog, QWidget

from hexrdgui.ui_loader import UiLoader
from hexrdgui.utils import block_signals


class DirectBeamAreaEditor:
    def __init__(self, parent: QWidget | None = None) -> None:
        """Initialize the direct beam area editor."""
        self._config_changed_callback = None

        loader = UiLoader()
        self.ui = loader.load_file('direct_beam_area_editor.ui', parent)

        self._config = self.default_config()

        self.setup_connections()
        self.update_gui()

    def show(self) -> None:
        self.update_gui()
        self.ui.show()

    def setup_connections(self) -> None:
        self.ui.diameter.valueChanged.connect(self.on_config_changed)

        self.ui.outline_enabled.toggled.connect(self.on_enabled_changed)
        self.ui.line_color.pressed.connect(lambda: self.pick_color('line_color'))
        self.ui.line_width.valueChanged.connect(self.on_config_changed)

        self.ui.fill_enabled.toggled.connect(self.on_enabled_changed)
        self.ui.fill_color.pressed.connect(lambda: self.pick_color('fill_color'))
        self.ui.fill_alpha.valueChanged.connect(self.on_config_changed)

    @property
    def all_widgets(self) -> list:
        return [
            self.ui.diameter,
            self.ui.outline_enabled,
            self.ui.line_color,
            self.ui.line_width,
            self.ui.fill_enabled,
            self.ui.fill_color,
            self.ui.fill_alpha,
        ]

    @staticmethod
    def default_config() -> dict:
        """Return default configuration dictionary."""
        return {
            'diameter': 2.6,
            'outline_enabled': True,
            'line_color': '#ff0000',
            'line_width': 1.0,
            'fill_enabled': True,
            'fill_color': '#ff0000',
            'fill_alpha': 0.3,
        }

    @property
    def config(self) -> dict:
        """Get the current configuration dictionary."""
        return copy.deepcopy(self._config)

    @config.setter
    def config(self, value: dict) -> None:
        """Set the configuration dictionary."""
        self._config = copy.deepcopy(value)
        self.update_gui()

    def update_gui(self) -> None:
        """Update GUI widgets from current configuration."""
        with block_signals(*self.all_widgets):
            self.ui.diameter.setValue(self._config['diameter'])

            self.ui.outline_enabled.setChecked(self._config['outline_enabled'])
            self.ui.line_color.setText(self._config['line_color'])
            self.ui.line_width.setValue(self._config['line_width'])

            self.ui.fill_enabled.setChecked(self._config['fill_enabled'])
            self.ui.fill_color.setText(self._config['fill_color'])
            self.ui.fill_alpha.setValue(self._config['fill_alpha'])

        self.update_button_colors()
        self.update_widgets_enabled()

    def on_config_changed(self) -> None:
        """Called when any configuration parameter changes."""
        self._config['diameter'] = self.ui.diameter.value()

        self._config['outline_enabled'] = self.ui.outline_enabled.isChecked()
        self._config['line_color'] = self.ui.line_color.text()
        self._config['line_width'] = self.ui.line_width.value()

        self._config['fill_enabled'] = self.ui.fill_enabled.isChecked()
        self._config['fill_color'] = self.ui.fill_color.text()
        self._config['fill_alpha'] = self.ui.fill_alpha.value()

        if self._config_changed_callback:
            self._config_changed_callback(self.config)

    def on_enabled_changed(self) -> None:
        """Called when the outline or fill checkbox changes."""
        self.update_widgets_enabled()
        self.on_config_changed()

    def update_widgets_enabled(self) -> None:
        """Enable/disable style widgets based on their checkboxes."""
        outline = self.ui.outline_enabled.isChecked()
        self.ui.line_color.setEnabled(outline)
        self.ui.line_width.setEnabled(outline)

        fill = self.ui.fill_enabled.isChecked()
        self.ui.fill_color.setEnabled(fill)
        self.ui.fill_alpha.setEnabled(fill)

    def pick_color(self, widget_name: str) -> None:
        """Open color picker for the specified widget."""
        w = getattr(self.ui, widget_name)
        color = w.text()

        dialog = QColorDialog(QColor(color), self.ui)
        if dialog.exec():
            w.setText(dialog.selectedColor().name())
            self.update_button_colors()
            self.on_config_changed()

    def update_button_colors(self) -> None:
        """Update button background colors to match selected colors."""
        for b in (self.ui.line_color, self.ui.fill_color):
            style = f'QPushButton {{background-color: {b.text()}}}'
            b.setStyleSheet(style)

    def set_config_changed_callback(self, callback) -> None:
        """
        Set callback function to be called when configuration changes.

        Args:
            callback: Function with signature callback(config: dict)
        """
        self._config_changed_callback = callback
