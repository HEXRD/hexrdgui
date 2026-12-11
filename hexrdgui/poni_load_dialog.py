from pathlib import Path
from typing import Any

from hexrd.core.instrument.poni import read_poni
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QLabel,
    QSpinBox,
    QWidget,
)


class PoniLoadDialog(QDialog):
    """Ask for what PONI files do not contain before loading them

    PONI files have no beam direction, so the beam azimuth and polar angle
    are always asked for (prefilled from the HEXRD comment in files that
    HEXRD wrote). The detector shape is asked for files without one (old
    PONI versions), and the energy if no file has a wavelength.
    """

    def __init__(self, paths: list[str | Path], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle('Load PONI')

        # Raises if a file is not a PONI file
        ponis = {str(p): read_poni(p) for p in paths}
        meta = next(iter(ponis.values()))['hexrd_metadata']

        layout = QFormLayout(self)

        def double_spin_box(value: float, lo: float, hi: float) -> QDoubleSpinBox:
            w = QDoubleSpinBox()
            w.setRange(lo, hi)
            w.setDecimals(6)
            w.setValue(value)
            return w

        layout.addRow(QLabel('PONI files do not store the beam direction.'))
        self.beam_azimuth = double_spin_box(meta.get('beam_azimuth', 90.0), -360, 360)
        self.beam_polar = double_spin_box(meta.get('beam_polar', 90.0), 0, 180)
        layout.addRow('Beam azimuth (°):', self.beam_azimuth)
        layout.addRow('Beam polar angle (°):', self.beam_polar)

        self.energy = None
        if not any(p['Wavelength'] for p in ponis.values()):
            self.energy = double_spin_box(20.0, 0.001, 10000)
            layout.addRow('Beam energy (keV):', self.energy)

        self.shapes = {}
        for path, poni in ponis.items():
            if poni['max_shape'] is not None:
                continue

            rows, cols = QSpinBox(), QSpinBox()
            for w in (rows, cols):
                w.setRange(1, 100000)
                w.setValue(2048)
            self.shapes[path] = (rows, cols)
            layout.addRow(QLabel(f'{Path(path).name} has no detector shape:'))
            layout.addRow('    Rows:', rows)
            layout.addRow('    Columns:', cols)

        buttons = (
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        button_box = QDialogButtonBox(buttons)
        button_box.accepted.connect(self.accept)
        button_box.rejected.connect(self.reject)
        layout.addRow(button_box)

    @property
    def options(self) -> dict[str, Any]:
        """Keyword arguments for hexrd's `poni_files_to_config()`"""
        return {
            'beam_azimuth': self.beam_azimuth.value(),
            'beam_polar': self.beam_polar.value(),
            'energy': self.energy.value() if self.energy is not None else None,
            'shapes': {k: (r.value(), c.value()) for k, (r, c) in self.shapes.items()},
        }
