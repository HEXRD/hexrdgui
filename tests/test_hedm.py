from threading import Event

import numpy as np

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QDialogButtonBox

from hexrd import imageseries
from hexrdgui.constants import (
    UI_AGG_INDEX_MAXIMUM,
    UI_DARK_INDEX_NONE,
    UI_TRANS_INDEX_NONE,
)
from hexrdgui.hexrd_config import HexrdConfig
from hexrdgui.image_file_manager import ImageFileManager
from hexrdgui.image_load_manager import ImageLoadManager

from utils import select_files_when_asked


def test_load_data(qtbot, main_window, default_config_path, default_data_path):
    # Prove this gets changed
    assert 'GE' not in HexrdConfig().detectors

    # Load config file
    with select_files_when_asked(default_config_path):
        main_window.ui.action_open_instrument_file.triggered.emit()

    # Should have loaded the instrument config
    detectors = HexrdConfig().detectors
    assert len(detectors) == 1
    assert 'GE' in detectors

    def is_dummy_data():
        for ims in HexrdConfig().imageseries_dict.values():
            if len(ims) != 1 or not np.all(ims[0] == 1):
                return False

        return True

    # There should only be dummy data currently
    assert is_dummy_data()

    load_panel = main_window.simple_image_series_dialog
    # Press the "Select Image Files" button
    with select_files_when_asked(default_data_path):
        qtbot.mouseClick(load_panel.ui.image_files, Qt.LeftButton)

    qtbot.mouseClick(load_panel.ui.read, Qt.LeftButton)

    assert not is_dummy_data()
    ims = HexrdConfig().imageseries_dict['GE']
    assert len(ims) == 480


def test_cancel_max_overall_import(main_window, default_config_path, monkeypatch):
    with select_files_when_asked(default_config_path):
        main_window.ui.action_open_instrument_file.triggered.emit()

    config = HexrdConfig()
    previous_images = config.imageseries_dict.copy()
    previous_recent_images = config.recent_images.copy()
    previous_live_update = config.live_update
    shape = previous_images['GE'].shape
    frame_values = (2, 7, 4)
    frames = np.stack([np.full(shape, value, dtype=np.uint8) for value in frame_values])
    series = imageseries.open(None, 'array', data=frames)
    monkeypatch.setattr(
        ImageFileManager(), 'open_images', lambda *args, **kwargs: {'GE': series}
    )

    panel = main_window.simple_image_series_dialog
    panel.image_stack_loaded(
        {
            'files': [['scan_GE.npz']],
            'omega_min': [0],
            'omega_max': [3],
            'nsteps': [len(frames)],
            'empty_frames': 0,
            'total_frames': [len(frames)],
            'frame_data': None,
            'nframes': len(frames),
            'reverse_frames': False,
        }
    )
    panel.ui.aggregation.setCurrentIndex(UI_AGG_INDEX_MAXIMUM)
    panel.ui.dark_mode.setCurrentIndex(UI_DARK_INDEX_NONE)
    panel.ui.transform.setCurrentIndex(UI_TRANS_INDEX_NONE)

    # Pause in the detector thread until the Qt event loop clicks Cancel.
    started = Event()
    cancelled = Event()
    yielded = []
    max_iter = imageseries.stats.max_iter

    def pause_before_max(ims, nchunk):
        if not cancelled.is_set():
            started.set()
            assert cancelled.wait(5), 'Cancel was not clicked'
        for image in max_iter(ims, nchunk):
            yielded.append(image)
            yield image

    monkeypatch.setattr(imageseries.stats, 'max_iter', pause_before_max)
    manager = ImageLoadManager()
    timer = QTimer()

    def click_cancel():
        if started.is_set():
            timer.stop()
            dialog = manager.progress_dialog
            assert dialog is not None
            button = dialog.ui.cancel_button_box.button(
                QDialogButtonBox.StandardButton.Cancel
            )
            assert button.isVisible()
            button.click()
            assert dialog.ui.isVisible()
            cancelled.set()

    timer.timeout.connect(click_cancel)
    timer.start(10)
    try:
        assert panel.read_data() is False
    finally:
        timer.stop()

    assert cancelled.is_set()
    assert not yielded
    assert config.imageseries_dict == previous_images
    assert config.recent_images == previous_recent_images
    assert config.live_update == previous_live_update
    assert panel.ui.read.isEnabled()

    assert panel.read_data() is True
    assert np.all(config.imageseries_dict['GE'][0] == max(frame_values))
    assert config.unaggregated_images is not None
    assert len(config.unaggregated_images['GE']) == len(frames)
    assert config.recent_images == {'GE': ['scan_GE.npz']}
