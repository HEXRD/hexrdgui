import math

from hexrdgui.hexrd_config import HexrdConfig
from hexrdgui.main_window import MainWindow


def test_form_view_saturation_level(main_window: MainWindow) -> None:
    # 32-bit detectors (like the Eiger) saturate at 2^32 - 1, and `inf`
    # turns off the saturation filter. The form view must display both
    # without clamping, and editing it must store them unchanged.
    config = HexrdConfig()
    widget = main_window.instrument_form_view_widget
    box = widget.ui.cal_det_saturation
    # The form view only syncs with the config when its tab is shown
    widget.update_gui_from_config()
    path = ['detectors', widget.get_current_detector(), 'saturation_level']

    for value in (2.0**32 - 1, math.inf):
        config.set_instrument_config_val(path, value)
        widget.update_gui_from_config()
        assert box.value() == value

        # Editing the box writes the value back to the config
        box.setValue(1.0)
        box.setValue(value)
        assert config.get_instrument_config_val(path) == value
