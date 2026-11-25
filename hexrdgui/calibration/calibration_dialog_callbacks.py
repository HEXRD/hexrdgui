from __future__ import annotations

from abc import abstractmethod
import copy
from typing import Any, TYPE_CHECKING

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QFileDialog, QPushButton

import lmfit

from hexrd.fitting.calibration.relative_constraints import (
    RelativeConstraintsType,
)
from hexrd.fitting.calibration.lmfit_param_handling import (
    create_instr_params,
    update_instrument_from_params,
)
from hexrd.instrument import HEDMInstrument

if TYPE_CHECKING:
    from matplotlib.artist import Artist

    from hexrd.fitting.calibration.relative_constraints import RotationCenter

    from hexrdgui.async_runner import AsyncRunner
    from hexrdgui.calibration.calibration_dialog import CalibrationDialog
    from hexrdgui.image_canvas import ImageCanvas

from hexrdgui.calibration.fit_report_dialog import FitReportDialog
from hexrdgui.hexrd_config import HexrdConfig
from hexrdgui.utils import instr_to_internal_dict
from hexrdgui.utils.abc_qobject import ABCQObject
from hexrdgui.utils.matplotlib import remove_artist


class CalibrationDialogCallbacks(ABCQObject):
    """A class with default behavior for calibration dialog callbacks"""

    # This gets emitted when the instrument is updated
    # (which also happens after the other params are updated too)
    instrument_updated = Signal()

    def __init__(
        self,
        dialog: CalibrationDialog,
        calibrator: Any,
        instr: HEDMInstrument,
        async_runner: AsyncRunner,
    ) -> None:
        super().__init__(dialog.ui)

        # This must be set before anything that may update the fit report,
        # such as constraint changes from `set_instrument_defaults()`.
        self.fit_report_dialog: FitReportDialog | None = None

        self.dialog = dialog
        self.calibrator = calibrator
        self.instr = instr
        self.async_runner = async_runner

        self.drawing_picks = True
        self.showing_picks_from_all_xray_sources = False

        self.draw_picks_lines: list[Artist] = []
        self.undo_stack: list[dict[str, Any]] = []

        # Make sure the tree view is updated
        self.dialog.update_tree_view()

        self.draw_picks()
        self.setup_connections()

        # Trigger the instrument defaults to be set on the dialog
        self.dialog.set_instrument_defaults()

    def setup_connections(self) -> None:
        dialog = self.dialog

        dialog.ui.draw_picks.setChecked(self.drawing_picks)
        dialog.draw_picks_toggled.connect(self.draw_picks)
        dialog.show_picks_from_all_xray_sources_toggled.connect(
            self.show_picks_from_all_xray_sources
        )
        dialog.edit_picks_clicked.connect(self.on_edit_picks_clicked)
        dialog.save_picks_clicked.connect(self.on_save_picks_clicked)
        dialog.load_picks_clicked.connect(self.on_load_picks_clicked)
        dialog.relative_constraints_changed.connect(
            self.on_relative_constraints_changed
        )
        dialog.reset_relative_params_to_zero_clicked.connect(
            self.on_reset_relative_params_to_zero_clicked
        )
        dialog.tilt_center_of_rotation_changed.connect(
            self.on_tilt_center_of_rotation_changed
        )
        dialog.engineering_constraints_changed.connect(
            self.on_engineering_constraints_changed
        )
        dialog.pinhole_correction_settings_modified.connect(
            self.on_pinhole_correction_settings_modified
        )
        dialog.run.connect(self.on_run_clicked)
        dialog.undo_run.connect(self.on_undo_run_clicked)
        dialog.finished.connect(self.on_finished)

        HexrdConfig().image_view_loaded.connect(self.on_image_view_loaded)

        # The fit report shows the parameters and materials, which may be
        # edited outside of a calibration run
        dialog.params_modified.connect(self.update_fit_report)
        HexrdConfig().overlay_config_changed.connect(self.update_fit_report)
        HexrdConfig().materials_dict_modified.connect(self.update_fit_report)

    @property
    def canvas(self) -> ImageCanvas | None:
        return HexrdConfig().active_canvas

    @property
    def euler_convention(self) -> dict[str, Any] | None:
        return HexrdConfig().euler_angle_convention

    @abstractmethod
    def draw_picks_on_canvas(self) -> None:
        pass

    @abstractmethod
    def on_edit_picks_clicked(self) -> None:
        pass

    @abstractmethod
    def on_edit_picks_accepted(self) -> None:
        pass

    @abstractmethod
    def save_picks_to_file(self, filename: str) -> None:
        pass

    @abstractmethod
    def load_picks_from_file(self, filename: str) -> Any:
        pass

    @abstractmethod
    def validate_picks(self, picks: Any) -> None:
        pass

    @abstractmethod
    def set_picks(self, picks: Any) -> None:
        pass

    @property
    def calibrator_is_structureless(self) -> bool:
        # The instrument calibrator will have a list of calibrators
        # The structureless calibrator will not
        return not hasattr(self.calibrator, 'calibrators')

    def set_focus_mode(self, b: bool) -> None:
        # This will disable some widgets in the GUI during focus mode
        # Be very careful to make sure focus mode won't be set permanently
        # if an exception occurs, or else this will ruin the user's session.
        # Therefore, this should only be turned on during important moments,
        # such as when a dialog is showing, and turned off during processing.
        HexrdConfig().enable_canvas_focus_mode.emit(b)

    def on_image_view_loaded(self, img_dict: dict[str, Any]) -> None:
        # If the image view is modified, it may have been because of
        # edits to tth distortion, so we should redraw the picks.
        self.redraw_picks()

    def update_dialog_from_calibrator(self) -> None:
        self.dialog.update_from_calibrator(self.calibrator)

    def push_undo_stack(self) -> None:
        stack_item = {
            'relative_constraints': self.calibrator.relative_constraints,
            'engineering_constraints': self.calibrator.engineering_constraints,
            'params': self.calibrator.params,
            # Create a custom instrument parameters list to use for undo
            'instr_params': _create_instr_params(self.instr),
            'advanced_options': self.dialog.advanced_options,
        }

        if self.calibrator_is_structureless:
            # Only save tth distortion for structureless calibration
            stack_item['tth_distortion'] = self.calibrator.tth_distortion

        # Make deep copies to ensure originals will not be edited
        stack_item = {k: copy.deepcopy(v) for k, v in stack_item.items()}

        self.undo_stack.append(stack_item)
        self.update_undo_enable_state()

    def pop_undo_stack(self) -> None:
        if not self.undo_stack:
            # Sometimes, this gets called faster than we can update.
            # Just ignore invalid calls.
            return

        stack_item = self.undo_stack.pop(-1)

        calibrator_items = [
            'relative_constraints',
            'engineering_constraints',
            'tth_distortion',
            # Put this later in the list so it will get set later
            'params',
        ]

        # Params should get set last
        for k in calibrator_items:
            if k not in stack_item:
                # This might happen for `tth_distortion` when we are not
                # doing a structureless calibration.
                continue

            v = stack_item[k]
            setattr(self.calibrator, k, v)

        # Update instrument and calibrators
        update_instrument_from_params(
            self.instr,
            stack_item['instr_params'],
        )
        if not self.calibrator_is_structureless:
            for calibrator in self.calibrator.calibrators:
                calibrator.update_from_lmfit_params(stack_item['params'])

        self.save_constraint_params()
        self.update_config_from_instrument()
        self.update_dialog_from_calibrator()
        self.dialog.advanced_options = stack_item['advanced_options']

        self.update_undo_enable_state()
        self.update_fit_report()

    def update_undo_enable_state(self) -> None:
        self.dialog.undo_enabled = bool(self.undo_stack)

    def on_relative_constraints_changed(
        self, new_constraint: RelativeConstraintsType
    ) -> None:
        self.calibrator.relative_constraints_type = new_constraint
        self.restore_constraint_params()
        # Reset the tilt center of rotation in the dialog
        self.dialog.tilt_center_of_rotation = (
            self.calibrator.relative_constraints.rotation_center
        )
        self.on_constraints_changed()

    def on_reset_relative_params_to_zero_clicked(self) -> None:
        self.reset_saved_constraint_params()

    def save_constraint_params(self) -> None:
        constraints = self.calibrator.relative_constraints
        if constraints.type == RelativeConstraintsType.none:
            # Nothing to save... Just make sure the old one is cleared.
            HexrdConfig()._instrument_rigid_body_params.clear()
            return

        HexrdConfig()._instrument_rigid_body_params = copy.deepcopy(constraints.params)

    def restore_constraint_params(self) -> None:
        constraints = self.calibrator.relative_constraints
        if constraints.type != RelativeConstraintsType.system:
            return

        params = copy.deepcopy(HexrdConfig()._instrument_rigid_body_params)
        if not params:
            return

        constraints.params.update(**params)
        self.calibrator.reset_lmfit_params()
        self.update_dialog_from_calibrator()

    def reset_saved_constraint_params(self) -> None:
        HexrdConfig()._instrument_rigid_body_params.clear()
        constraints = self.calibrator.relative_constraints
        constraints.reset_params()
        self.calibrator.reset_lmfit_params()
        self.update_dialog_from_calibrator()

    def on_tilt_center_of_rotation_changed(self, new_center: RotationCenter) -> None:
        relative_constraints = self.calibrator.relative_constraints
        if relative_constraints.rotation_center != new_center:
            # Some of the relative constraint types have a fixed getter
            # for this, and no setter. We should avoid causing an exception
            # if we are just setting it unnecessarily.
            relative_constraints.rotation_center = new_center

    def on_engineering_constraints_changed(self, new_constraint: str) -> None:
        self.calibrator.engineering_constraints = new_constraint
        self.on_constraints_changed()

    def on_constraints_changed(self) -> None:
        # Keep old settings in the dialog if they are present in the new params
        # Remember everything except the name (should be the same) and
        # the expression (which might be modified from the constraints).
        to_remember = [
            'value',
            'vary',
            'min',
            'max',
            'brute_step',
            'user_data',
        ]
        blacklist_params = []

        if self.has_tardis_constraints:
            # If TARDIS engineering constraints are on, do not remember
            # the previous value for the expression.
            blacklist_params.append('IMAGE_PLATE_4_tvec_y')

        for param_key, param in self.dialog.params_dict.items():
            if param_key in blacklist_params:
                continue

            if param_key in self.calibrator.params:
                current = self.calibrator.params[param_key]
                for attr in to_remember:
                    setattr(current, attr, getattr(param, attr))

        self.dialog.params_dict = self.calibrator.params
        self.update_fit_report()

    @property
    def has_tardis_constraints(self) -> bool:
        return self.calibrator.engineering_constraints == 'TARDIS'

    def on_pinhole_correction_settings_modified(self) -> None:
        self.update_tth_distortion_from_dialog()

        if self.dialog.pinhole_correction_editor.apply_to_polar_view:
            HexrdConfig().rerender_needed.emit()

        if self.calibrator_is_structureless:
            self.redraw_picks()

        self.update_fit_report()

    def on_run_clicked(self) -> None:
        self.async_runner.progress_title = 'Running calibration...'
        self.async_runner.success_callback = self.on_calibration_finished
        self.async_runner.run(self.run_calibration)

    def on_undo_run_clicked(self) -> None:
        print('Undo changes')
        self.pop_undo_stack()

    def clear_drawn_picks(self) -> None:
        while self.draw_picks_lines:
            remove_artist(self.draw_picks_lines.pop(0))

        canvas = self.canvas
        assert canvas is not None
        canvas.draw_idle()

    def redraw_picks(self) -> None:
        self.draw_picks(self.drawing_picks)

    def draw_picks(self, b: bool = True) -> None:
        self.drawing_picks = b
        self.clear_drawn_picks()

        if not b:
            return

        self.draw_picks_on_canvas()

    def show_picks_from_all_xray_sources(self, b: bool = True) -> None:
        self.showing_picks_from_all_xray_sources = b
        self.redraw_picks()

    def run_calibration(self, **extra_kwargs: Any) -> None:
        # Update the tth distortion on the calibrator from the dialog
        self.update_tth_distortion_from_dialog()

        # Add the current parameters to the undo stack
        self.push_undo_stack()

        odict = copy.deepcopy(self.dialog.advanced_options)
        x0 = self.calibrator.params.valuesdict()
        result = self.calibrator.run_calibration(odict=odict, **extra_kwargs)

        x1 = result.params.valuesdict()

        results_message = 'Calibration Results:\n'
        for name in x0:
            if not result.params[name].vary:
                continue

            old = x0[name]
            new = x1[name]
            results_message += f'{name}: {old:6.3g} ---> {new:6.3g}\n'

        print(results_message)

        self.results_message = results_message

    def on_calibration_finished(self) -> None:
        self.save_constraint_params()
        self.update_config_from_instrument()
        self.dialog.params_dict = self.calibrator.params
        self.update_fit_report()

    def update_config_from_instrument(self) -> None:
        output_dict = instr_to_internal_dict(self.instr)

        # Update the config
        HexrdConfig().config['instrument'] = output_dict

        # This adds in any missing keys. In particular, it is going to
        # add in any "None" detector distortions
        HexrdConfig().set_detector_defaults_if_missing()

        self.instrument_updated.emit()

        # Update the drawn picks with their new locations
        self.redraw_picks()

    def update_tth_distortion_from_dialog(self) -> None:
        if self.calibrator_is_structureless:
            # Only do this for structureless calibration
            self.calibrator.tth_distortion = self.dialog.tth_distortion

    def on_edit_picks_finished(self) -> None:
        # Show this again
        self.dialog.show()
        self.redraw_picks()

    def on_save_picks_clicked(self) -> None:
        title = 'Save Picks'

        selected_file, selected_filter = QFileDialog.getSaveFileName(
            self.dialog.ui, title, HexrdConfig().working_dir, 'HDF5 files (*.h5 *.hdf5)'
        )

        if not selected_file:
            # The user canceled
            return

        self.save_picks_to_file(selected_file)

    def on_load_picks_clicked(self) -> None:
        title = 'Load Picks'

        selected_file, selected_filter = QFileDialog.getOpenFileName(
            self.dialog.ui, title, HexrdConfig().working_dir, 'HDF5 files (*.h5 *.hdf5)'
        )

        if not selected_file:
            # The user canceled
            return

        picks = self.load_picks_from_file(selected_file)
        self.set_picks(picks)

    def on_finished(self) -> None:
        self.draw_picks(False)
        # Ensure focus mode is off (even if it wasn't set)
        self.set_focus_mode(False)

        if self.fit_report_dialog is not None:
            self.fit_report_dialog.hide()

    @property
    def calibrator_names(self) -> list[str] | None:
        # Names for each calibrator of an instrument calibrator.
        # Subclasses can override this.
        return None

    def add_fit_report_button(self) -> None:
        if not self.calibrator_is_structureless and not any(
            x.type == 'powder' for x in self.calibrator.calibrators
        ):
            # The fit report only shows powder rings
            return

        button = QPushButton('Show Fit Report', self.dialog.ui)
        button.setToolTip('View plots of the 2θ residuals of each Debye-Scherrer ring')
        button.clicked.connect(self.show_fit_report)
        self.dialog.ui.extra_widgets_layout.addWidget(button)

    def show_fit_report(self) -> None:
        if self.fit_report_dialog is None:
            self.fit_report_dialog = FitReportDialog(
                self.calibrator,
                self.dialog.ui,
                self.calibrator_names,
            )

        self.fit_report_dialog.show()
        self.update_fit_report()

    def update_fit_report(self) -> None:
        # Call this whenever anything that the fit report shows changes
        dialog = self.fit_report_dialog
        if dialog is not None and dialog.is_visible:
            # Use the distortion settings that a run would use. These may
            # change after a run, since the absorption length depends on
            # the beam energy.
            self.update_tth_distortion_from_dialog()
            dialog.update_data()


def _create_instr_params(instr: HEDMInstrument) -> lmfit.Parameters:
    params = create_instr_params(instr)
    params_dict = lmfit.Parameters()
    params_dict.add_many(*params)
    return params_dict
