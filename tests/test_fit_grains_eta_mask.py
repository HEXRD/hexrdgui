import numpy as np
import pytest
from pytestqt.qtbot import QtBot

from hexrdgui.hexrd_config import HexrdConfig
from hexrdgui.indexing.fit_grains_options_dialog import FitGrainsOptionsDialog
from hexrdgui.main_window import MainWindow


def test_fit_grains_eta_mask_override(
    main_window: MainWindow, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = HexrdConfig().indexing_config
    monkeypatch.setitem(config['find_orientations']['eta'], 'mask', 7.0)
    monkeypatch.setitem(config['fit_grains'], 'eta_mask', None)

    dialog = FitGrainsOptionsDialog(grains_table=np.zeros((1, 21)))
    qtbot.addWidget(dialog.ui)
    override = dialog.ui.override_eta_mask
    eta_mask = dialog.ui.eta_mask

    # Without an override, the find orientations eta mask is shown and used
    assert not override.isChecked() and not eta_mask.isEnabled()
    assert eta_mask.value() == 7.0
    dialog.update_config()
    assert config['fit_grains']['eta_mask'] is None

    override.setChecked(True)
    eta_mask.setValue(2.0)
    dialog.update_config()
    assert config['fit_grains']['eta_mask'] == 2.0

    # A saved override is restored when the dialog is opened again
    dialog = FitGrainsOptionsDialog(grains_table=np.zeros((1, 21)))
    qtbot.addWidget(dialog.ui)
    assert dialog.ui.override_eta_mask.isChecked()
    assert dialog.ui.eta_mask.value() == 2.0

    # Removing the override shows the find orientations eta mask again
    dialog.ui.override_eta_mask.setChecked(False)
    assert dialog.ui.eta_mask.value() == 7.0
    dialog.update_config()
    assert config['fit_grains']['eta_mask'] is None
