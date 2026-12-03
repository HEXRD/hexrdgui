from __future__ import annotations

import copy
import traceback
from typing import Any, Callable, TYPE_CHECKING

import yaml

if TYPE_CHECKING:
    from hexrd.instrument import HEDMInstrument

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import QComboBox, QDoubleSpinBox, QMessageBox, QSpinBox

from hexrd.fitting.calibration.lmfit_param_handling import (
    create_beam_param_names,
    normalize_euler_convention,
    param_names_euler_convention,
)
from hexrd.fitting.calibration.relative_constraints import (
    RelativeConstraintsType,
    RotationCenter,
)

from hexrdgui import resource_loader
from hexrdgui.calibration.tree_item_models import (
    DefaultCalibrationTreeItemModel,
    DeltaCalibrationTreeItemModel,
)
from hexrdgui.constants import ViewType
from hexrdgui.hexrd_config import HexrdConfig
from hexrdgui.pinhole_correction_editor import PinholeCorrectionEditor
from hexrdgui.tree_views.multi_column_dict_tree_view import MultiColumnDictTreeView
from hexrdgui.ui_loader import UiLoader
from hexrdgui.utils import block_signals
from hexrdgui.utils.dialog import add_help_url
from hexrdgui.utils.guess_instrument_type import guess_instrument_type

import hexrdgui.resources.calibration


class CalibrationDialog(QObject):
    draw_picks_toggled = Signal(bool)
    show_picks_from_all_xray_sources_toggled = Signal(bool)

    edit_picks_clicked = Signal()
    save_picks_clicked = Signal()
    load_picks_clicked = Signal()
    relative_constraints_changed = Signal(RelativeConstraintsType)
    tilt_center_of_rotation_changed = Signal(RotationCenter)
    engineering_constraints_changed = Signal(str)
    reset_relative_params_to_zero_clicked = Signal()

    pinhole_correction_settings_modified = Signal()

    # Emitted when a parameter is edited in the tree view
    params_modified = Signal()

    run = Signal()
    undo_run = Signal()
    finished = Signal()

    def __init__(
        self,
        instr: HEDMInstrument,
        params_dict: Any,
        format_extra_params_func: Callable[..., Any] | None = None,
        parent: QObject | None = None,
        relative_constraints: RelativeConstraintsType | None = None,
        engineering_constraints: str | None = None,
        window_title: str = 'Calibration Dialog',
        help_url: str = 'calibration/general_calibration/',
    ) -> None:
        super().__init__(parent)

        loader = UiLoader()
        self.ui = loader.load_file(
            'calibration_dialog.ui',
            parent,  # type: ignore[arg-type]
        )

        self.ui.setWindowFlags(self.ui.windowFlags() | Qt.WindowType.Tool)
        add_help_url(self.ui.button_box, help_url)
        self.ui.setWindowTitle(window_title)

        self.pinhole_correction_editor = PinholeCorrectionEditor(self.ui)
        editor = self.pinhole_correction_editor
        editor.synchronize_values()
        editor.update_gui_from_polar_distortion_object()
        self.ui.pinhole_distortion_layout.addWidget(editor.ui)
        editor.apply_panel_buffer_visible = False
        editor.settings_modified.connect(self.on_pinhole_correction_settings_modified)
        HexrdConfig().physics_package_modified.connect(
            self.on_pinhole_correction_settings_modified
        )

        self.populate_relative_constraint_options()
        self.populate_tilt_rotation_center_options()

        self.instr = instr
        self._params_dict = params_dict
        self.format_extra_params_func = format_extra_params_func
        self.relative_constraints = relative_constraints
        self.engineering_constraints = engineering_constraints

        self._ignore_next_tree_view_update = False

        self.initialize_advanced_options()

        self.load_tree_view_mapping()
        self.initialize_tree_view()

        self.update_edit_picks_enable_state()

        self.update_beam_names()
        self.update_visibility_states()

        self.load_settings()
        self.update_relative_constraint_visibilities()
        self.setup_connections()

    def setup_connections(self) -> None:
        self.ui.draw_picks.toggled.connect(self.on_draw_picks_toggled)
        self.ui.active_beam.currentIndexChanged.connect(self.on_active_beam_changed)
        self.ui.show_picks_from_all_xray_sources.toggled.connect(
            self.show_picks_from_all_xray_sources_toggled
        )
        self.ui.reset_relative_params_to_zero.clicked.connect(
            self.on_reset_relative_params_to_zero_clicked
        )
        self.ui.relative_constraints.currentIndexChanged.connect(
            self.on_relative_constraints_changed
        )
        self.ui.tilt_center_of_rotation.currentIndexChanged.connect(
            self.on_tilt_center_of_rotation_changed
        )
        self.ui.engineering_constraints.currentIndexChanged.connect(
            self.on_engineering_constraints_changed
        )
        self.ui.delta_boundaries.toggled.connect(self.on_delta_boundaries_toggled)
        self.ui.mirror_constraints_from_first_detector.clicked.connect(
            self.mirror_constraints_from_first_detector
        )
        self.ui.edit_picks_button.clicked.connect(self.on_edit_picks_clicked)
        self.ui.save_picks_button.clicked.connect(self.on_save_picks_clicked)
        self.ui.load_picks_button.clicked.connect(self.on_load_picks_clicked)
        self.ui.run_button.clicked.connect(self.on_run_button_clicked)
        self.ui.undo_run_button.clicked.connect(self.on_undo_run_button_clicked)
        self.ui.finished.connect(self.finish)

        # Picks editing is currently only supported in the polar mode
        HexrdConfig().image_mode_changed.connect(self.update_edit_picks_enable_state)

        HexrdConfig().active_beam_switched.connect(self.on_active_beam_switched)

    def show(self) -> None:
        self.update_visibility_states()
        self.ui.show()

    def hide(self) -> None:
        self.ui.hide()

    def load_settings(self) -> None:
        pass

    def populate_relative_constraint_options(self) -> None:
        # We are skipping group constraints until it is actually implemented
        options = [
            RelativeConstraintsType.none,
            RelativeConstraintsType.system,
            RelativeConstraintsType.group,
        ]
        w = self.ui.relative_constraints
        w.clear()
        for option in options:
            w.addItem(RELATIVE_CONSTRAINT_LABELS[option], option)

    def populate_tilt_rotation_center_options(self) -> None:
        # We are skipping group constraints until it is actually implemented
        w = self.ui.tilt_center_of_rotation
        w.clear()
        for label in ROTATION_CENTER_LABELS.values():
            w.addItem(label)

    def set_instrument_defaults(self) -> None:
        # This function should only be called after the Callbacks have been
        # connected, because the changes here may also affect the Calibrator
        # classes.
        instr_type = guess_instrument_type(self.instr.detectors)
        # Use delta boundaries by default for anything other than TARDIS
        # and PXRDIP. We might want to change this to a whitelist later.
        use_delta_boundaries = instr_type not in ('TARDIS', 'PXRDIP')
        self.delta_boundaries = use_delta_boundaries

        if instr_type == 'FIDDLE':
            self.relative_constraints = RelativeConstraintsType.system
            self.tilt_center_of_rotation = RotationCenter.lab_origin
        elif instr_type == 'DEXELAS_COMPOSITE':
            self.relative_constraints = RelativeConstraintsType.group
        elif instr_type == 'EIGER_COMPOSITE':
            self.relative_constraints = RelativeConstraintsType.system

    def update_edit_picks_enable_state(self) -> None:
        is_polar = HexrdConfig().image_mode == ViewType.polar

        polar_tooltip = ''
        not_polar_tooltip = 'Must be in polar view to edit picks'
        tooltip = polar_tooltip if is_polar else not_polar_tooltip

        self.ui.edit_picks_button.setEnabled(is_polar)
        self.ui.edit_picks_button.setToolTip(tooltip)

    def initialize_advanced_options(self) -> None:
        self.ui.advanced_options_group.setVisible(
            self.ui.show_advanced_options.isChecked()
        )

        self.advanced_options = self.default_advanced_options

    @property
    def default_advanced_options(self) -> dict[str, Any]:
        return {
            'ftol': 1e-8,
            'xtol': 1e-8,
            'gtol': 1e-8,
            'verbose': 2,
            'max_nfev': 1000,
            # Skip x_scale until we find a way to present it in the GUI
            # "x_scale": "jac",
            'method': 'trf',
            'jac': '3-point',
        }

    @property
    def advanced_options(self) -> dict[str, Any]:
        options = {}
        for key in self.default_advanced_options:
            # Widget name is the same name as the key
            w = getattr(self.ui, key)
            if isinstance(w, (QSpinBox, QDoubleSpinBox)):
                v: Any = w.value()
            elif isinstance(w, QComboBox):
                v = w.currentText()
            else:
                raise NotImplementedError(w)

            options[key] = v

        return options

    @advanced_options.setter
    def advanced_options(self, odict: dict[str, Any]) -> None:
        for key in self.default_advanced_options:
            if key not in odict:
                continue

            v = odict[key]
            w = getattr(self.ui, key)
            if isinstance(w, (QSpinBox, QDoubleSpinBox)):
                w.setValue(v)
            elif isinstance(w, QComboBox):
                w.setCurrentText(v)
            else:
                raise NotImplementedError(w)

    def update_visibility_states(self) -> None:
        has_multi_xrs = HexrdConfig().has_multi_xrs
        self.ui.active_beam.setVisible(has_multi_xrs)
        self.ui.active_beam_label.setVisible(has_multi_xrs)
        self.ui.show_picks_from_all_xray_sources.setVisible(has_multi_xrs)

        has_physics_package = HexrdConfig().physics_package is not None
        self.ui.pinhole_distortion_group.setVisible(has_physics_package)

    def update_relative_constraint_visibilities(self) -> None:
        visible = self.relative_constraints != RelativeConstraintsType.none

        tilt_center_widgets = [
            self.ui.reset_relative_params_to_zero,
            self.ui.tilt_center_of_rotation,
            self.ui.tilt_center_of_rotation_label,
        ]
        for w in tilt_center_widgets:
            w.setVisible(visible)

    def on_draw_picks_toggled(self, b: bool) -> None:
        self.draw_picks_toggled.emit(b)

    def on_show_picks_from_all_xray_sources_toggled(self, b: bool) -> None:
        self.show_picks_from_all_xray_sources_toggled.emit(b)

    def on_active_beam_switched(self) -> None:
        # Update the active beam on the instrument
        self.instr.active_beam_name = HexrdConfig().active_beam_name

        # This will also update the combo box to reflect the new active name
        self.update_beam_names()

    def update_beam_names(self) -> None:
        with block_signals(self.ui.active_beam):
            self.ui.active_beam.clear()
            self.ui.active_beam.addItems(HexrdConfig().beam_names)
            self.ui.active_beam.setCurrentText(HexrdConfig().active_beam_name)

    def on_active_beam_changed(self) -> None:
        HexrdConfig().active_beam_name = self.ui.active_beam.currentText()

    def on_run_button_clicked(self) -> None:
        if self.delta_boundaries:
            # If delta boundaries are being used, set the min/max according to
            # the delta boundaries. Lmfit requires min/max to run.
            self.apply_delta_boundaries()

        try:
            self.validate_parameters()
        except Exception as e:
            traceback.print_exc()
            msg = 'Parameter settings are invalid!\n\n' + str(e)
            print(msg)
            QMessageBox.critical(self.parent(), 'Invalid Parameters', msg)  # type: ignore[arg-type]
            return

        self.run.emit()

    def on_undo_run_button_clicked(self) -> None:
        self.undo_run.emit()

    def finish(self) -> None:
        self.finished.emit()

    def apply_delta_boundaries(self) -> None:
        # lmfit only uses min/max, not delta
        # So if we used a delta, apply that to the min/max

        if not self.delta_boundaries:
            # We don't actually need to apply delta boundaries...
            return

        def recurse(cur: dict[str, Any]) -> None:
            for k, v in cur.items():
                if '_param' in v:
                    param = v['_param']
                    if param.expr is not None:
                        # Expression parameters must stay unbounded, or
                        # lmfit clamps the expression's result.
                        continue

                    # There should be a delta.
                    # We want an exception if it is missing.
                    param.min = param.value - param.delta
                    param.max = param.value + param.delta
                elif isinstance(v, dict):
                    recurse(v)

        recurse(self.tree_view.model().config)

    def validate_parameters(self) -> None:
        # Recursively look through the tree dict, and add on errors
        config = self.tree_view.model().config
        errors = []
        path = []

        has_tardis_constraints = self.has_tardis_constraints
        tardis_ip4_y_path = self.tardis_ip4_y_path

        def recurse(cur: dict[str, Any]) -> None:
            for k, v in cur.items():
                path.append(k)
                if '_param' in v:
                    param = v['_param']
                    if param.min > param.max:
                        full_path = '->'.join(path)
                        msg = f'{full_path}: min is greater than max'
                        errors.append(msg)
                    elif param.min == param.max:
                        # Slightly modify these to prevent lmfit
                        # from raising an exception.
                        param.min -= 1e-8
                        param.max += 1e-8
                    elif has_tardis_constraints and tuple(path) == tardis_ip4_y_path:
                        # Don't allow the min/max to invalidate the value,
                        # because the value is computed, not set.
                        msg = (
                            'When TARDIS engineering constraints are set, '
                            'the Y translation of IMAGE-PLATE-4 is computed. '
                            'The min must be less than the computed value, '
                            'and the max must be greater than the computed '
                            'value.'
                        )
                        # We can't use `param.value`, because the min/max might
                        # affect that. Let's compute the expression instead.
                        value = param._expr_eval(param._expr)
                        if param.min > value:
                            errors.append(msg)
                        elif param.max < value:
                            errors.append(msg)
                elif isinstance(v, dict):
                    recurse(v)
                path.pop(-1)

        recurse(config)
        if errors:
            error_str = '\n\n'.join(errors)
            raise Exception(error_str)

    @property
    def params_dict(self) -> Any:
        return self._params_dict

    @params_dict.setter
    def params_dict(self, v: Any) -> None:
        self._params_dict = v
        self.update_tree_view()

    @property
    def undo_enabled(self) -> bool:
        return self.ui.undo_run_button.isEnabled()

    @undo_enabled.setter
    def undo_enabled(self, b: bool) -> None:
        self.ui.undo_run_button.setEnabled(b)

    @property
    def relative_constraints(self) -> RelativeConstraintsType:
        ret = self.ui.relative_constraints.currentData()
        return ret if ret is not None else RelativeConstraintsType.none

    @relative_constraints.setter
    def relative_constraints(self, v: RelativeConstraintsType) -> None:
        v = v if v is not None else RelativeConstraintsType.none
        w = self.ui.relative_constraints
        w.setCurrentText(RELATIVE_CONSTRAINT_LABELS[v])

        self.update_relative_constraint_visibilities()

    @property
    def tilt_center_of_rotation(self) -> RotationCenter:
        w = self.ui.tilt_center_of_rotation
        return ROTATION_CENTER_LABELS_R[w.currentText()]

    @tilt_center_of_rotation.setter
    def tilt_center_of_rotation(self, v: RotationCenter) -> None:
        w = self.ui.tilt_center_of_rotation
        text = ROTATION_CENTER_LABELS[v]
        w.setCurrentText(text)

    @property
    def engineering_constraints(self) -> str:
        return self.ui.engineering_constraints.currentText()

    @engineering_constraints.setter
    def engineering_constraints(self, v: str | None) -> None:
        v = str(v)
        w = self.ui.engineering_constraints
        options = [w.itemText(i) for i in range(w.count())]
        if v not in options:
            raise Exception(f'Invalid engineering constraint: {v}')

        w.setCurrentText(v)

    @property
    def delta_boundaries(self) -> bool:
        return self.ui.delta_boundaries.isChecked()

    @delta_boundaries.setter
    def delta_boundaries(self, b: bool) -> None:
        self.ui.delta_boundaries.setChecked(b)

    def on_edit_picks_clicked(self) -> None:
        self.edit_picks_clicked.emit()

    def on_save_picks_clicked(self) -> None:
        self.save_picks_clicked.emit()

    def on_load_picks_clicked(self) -> None:
        self.load_picks_clicked.emit()

    @property
    def tth_distortion(self) -> Any:
        return self.pinhole_correction_editor.create_object_dict(self.instr)

    @tth_distortion.setter
    def tth_distortion(self, v: Any) -> None:
        if v is None:
            self.pinhole_correction_editor.correction_type = None
            return

        # They should all have identical settings. Just take the first one.
        first = next(iter(v.values()))
        self.pinhole_correction_editor.update_from_object(first)

    def on_reset_relative_params_to_zero_clicked(self) -> None:
        self.reset_relative_params_to_zero_clicked.emit()

    def on_relative_constraints_changed(self) -> None:
        # If the relative constraints is not None, then the engineering
        # constraints must be set to None
        enable = self.relative_constraints == RelativeConstraintsType.none
        if not enable:
            self._ignore_next_tree_view_update = True
            self.engineering_constraints = None

        self.ui.engineering_constraints.setEnabled(enable)
        self.ui.mirror_constraints_from_first_detector.setEnabled(enable)

        self.relative_constraints_changed.emit(self.relative_constraints)
        self.reinitialize_tree_view()
        self.update_relative_constraint_visibilities()

    def on_tilt_center_of_rotation_changed(self) -> None:
        self.tilt_center_of_rotation_changed.emit(self.tilt_center_of_rotation)

    def on_engineering_constraints_changed(self) -> None:
        self.update_disabled_editor_paths()
        self.engineering_constraints_changed.emit(self.engineering_constraints)

    def update_disabled_editor_paths(self) -> None:
        uneditable_paths = self.tree_view.model().uneditable_paths
        disabled_paths = self.tree_view.disabled_editor_paths

        uneditable_paths.clear()
        disabled_paths.clear()
        if self.has_tardis_constraints:
            model_class = self.tree_view_model_class

            # The checkbox is disabled
            disabled_paths.append(self.tardis_ip4_y_path + (model_class.VARY_IDX,))

            # The value is computed, and the bounds must stay unbounded
            # (lmfit would clamp the computed value to them), so none of
            # them are editable.
            for idx in model_class.BOUND_INDICES:
                uneditable_paths.append(self.tardis_ip4_y_path + (idx,))

        # A tree view update is necessary after changing the disabled editors
        self.update_tree_view()

    @property
    def has_tardis_constraints(self) -> bool:
        return self.engineering_constraints == 'TARDIS'

    @property
    def tardis_ip4_y_path(self) -> tuple[str, ...]:
        return (
            'detectors',
            'IMAGE-PLATE-4',
            'transform',
            'translation',
            'Y',
        )

    def on_delta_boundaries_toggled(self, b: bool) -> None:
        # The columns have changed, so we need to reinitialize the tree view
        self.reinitialize_tree_view()

    def mirror_constraints_from_first_detector(self) -> None:
        instr = self.instr
        config = self.tree_view.model().config
        detector_iterator = iter(config['detectors'])
        first_detector_name = next(detector_iterator)
        first_detector = config['detectors'][first_detector_name]
        tilts = first_detector['transform']['tilt']
        translations = first_detector['transform']['translation']
        first_distortion = first_detector.get('distortion parameters')
        first_distortion_obj = instr.detectors[first_detector_name].distortion
        first_distortion_type = (
            first_distortion_obj.maptype if first_distortion else None
        )

        statuses = {
            'tilt': {k: v['_param'].vary for k, v in tilts.items()},
            'translation': {k: v['_param'].vary for k, v in translations.items()},
        }

        if self.delta_boundaries:
            # Mirror the delta values too
            deltas = {
                'tilt': {k: v['_delta'] for k, v in tilts.items()},
                'translation': {k: v['_delta'] for k, v in translations.items()},
            }

        # Now loop through all other detectors and update them
        for det_name in detector_iterator:
            detector = config['detectors'][det_name]
            for transform, transform_vary in statuses.items():
                det_transform = detector['transform'][transform]
                for k, v in transform_vary.items():
                    param = det_transform[k]['_param']
                    if param.expr is not None:
                        # Skip over expression parameters
                        continue

                    param.vary = v
                    det_transform[k]['_vary'] = v

            if self.delta_boundaries:
                # Mirror the delta values too
                for transform, delta_dict in deltas.items():
                    det_transform = detector['transform'][transform]
                    for k, v in delta_dict.items():
                        param = det_transform[k]['_param']
                        param.delta = v
                        det_transform[k]['_delta'] = v

            # Check if we should copy distortion parameters too
            distortion = detector.get('distortion parameters')
            distortion_obj = instr.detectors[det_name].distortion
            distortion_type = distortion_obj.maptype if distortion else None
            copy_distortion = (
                distortion_type and distortion_type == first_distortion_type
            )
            if copy_distortion:
                # Copy all parameters if the distortion function matches
                for k, v in first_distortion.items():
                    first_param = v['_param']
                    param = distortion[k]['_param']
                    if param.expr is None:
                        # Only copy "vary" for non expression parameters
                        param.vary = first_param.vary
                        distortion[k]['_vary'] = first_param.vary

                    if self.delta_boundaries:
                        # Copy the deltas too
                        param.delta = v['_delta']
                        distortion[k]['_delta'] = v['_delta']

        self.tree_view.reset_gui()

    def update_from_calibrator(self, calibrator: Any) -> None:
        is_structureless = not hasattr(calibrator, 'calibrators')

        self.relative_constraints = calibrator.relative_constraints_type
        self.tilt_center_of_rotation = calibrator.relative_constraints.rotation_center
        self.engineering_constraints = calibrator.engineering_constraints

        if is_structureless:
            self.tth_distortion = calibrator.tth_distortion

        self.params_dict = calibrator.params

    def load_tree_view_mapping(self) -> None:
        module = hexrdgui.resources.calibration
        filename = 'calibration_params_tree_view.yml'
        text = resource_loader.load_resource(module, filename)
        self.tree_view_mapping = yaml.safe_load(text)

    @property
    def tree_view_dict_of_params(self) -> dict[str, Any]:
        params_dict = self.params_dict

        tree_dict: dict[str, Any] = {}
        template_dict = copy.deepcopy(self.tree_view_mapping)

        # Keep track of which params have been used.
        used_params = []

        def create_param_item(param: Any) -> dict[str, Any]:
            used_params.append(param.name)
            d = {
                '_param': param,
                '_value': param.value,
                '_vary': bool(param.vary),
            }
            if self.delta_boundaries:
                if not hasattr(param, 'delta'):
                    # We store the delta on the param object
                    # Default the delta to the minimum of the differences
                    diffs = [
                        abs(param.min - param.value),
                        abs(param.max - param.value),
                    ]
                    param.delta = min(diffs)

                d['_delta'] = param.delta
            else:
                d.update(
                    **{
                        '_min': param.min,
                        '_max': param.max,
                    }
                )
            return d

        # Treat these root keys specially
        special_cases = [
            'detectors',
            'Debye-Scherrer ring means',
        ]

        def recursively_set_items(
            this_config: dict[str, Any],
            this_template: dict[str, Any],
        ) -> bool:
            param_set = False
            for k, v in this_template.items():
                if k in special_cases:
                    # Skip over it
                    continue

                if isinstance(v, dict):
                    this_config.setdefault(k, {})
                    if recursively_set_items(this_config[k], v):
                        param_set = True
                    else:
                        # Pop this key if no param was set
                        this_config.pop(k)
                else:
                    # Assume it is a string. Grab it if in the params dict.
                    if v in params_dict:
                        this_config[k] = create_param_item(params_dict[v])
                        param_set = True

            return param_set

        if HexrdConfig().has_multi_xrs:
            # For multi-xrs, generate the beam in a special way
            special_cases.append('beam')

            beam_dict = tree_dict.setdefault('beam', {})
            beam_param_names = create_beam_param_names(self.instr)
            for beam_name in self.instr.beam_names:
                this_beam_dict = beam_dict.setdefault(beam_name, {})
                names = beam_param_names[beam_name]

                this_beam_dict['energy'] = create_param_item(
                    params_dict[names['beam_energy']]
                )
                vector_dict = this_beam_dict.setdefault('vector', {})
                vector_dict['azimuth'] = create_param_item(
                    params_dict[names['beam_azimuth']]
                )
                vector_dict['polar angle'] = create_param_item(
                    params_dict[names['beam_polar']]
                )

        # Now, recursively set items (except special cases)
        recursively_set_items(tree_dict, template_dict)

        # Now generate the detectors
        detector_template = template_dict['detectors'].pop('{det}')

        euler_convention = HexrdConfig().euler_angle_convention
        euler_normalized = normalize_euler_convention(euler_convention)

        def recursively_format_det(
            det: str,
            this_config: dict[str, Any],
            this_template: dict[str, Any],
        ) -> None:
            for k, v in this_template.items():
                if isinstance(v, dict):
                    this_config.setdefault(k, {})
                    recursively_format_det(det, this_config[k], v)
                elif k == 'distortion parameters':
                    # Special case. Generate distortion parameters if needed.
                    template = '{det}_distortion_param_{i}'
                    i = 0
                    current = template.format(det=det, i=i)
                    while current in params_dict:
                        param = params_dict[current]
                        # Wait to create this dict until now
                        # (when we know that we have at least one parameter)
                        this_dict = this_config.setdefault(k, {})
                        this_dict[i + 1] = create_param_item(param)
                        i += 1
                        current = template.format(det=det, i=i)
                elif k == 'tilt':
                    # Special case. Take into account euler angles.
                    param_names = param_names_euler_convention(
                        det,
                        euler_convention,
                    )
                    labels = TILT_LABELS_EULER[euler_normalized]
                    this_dict = this_config.setdefault(k, {})
                    for label, param_name in zip(labels, param_names):
                        param = params_dict[param_name]
                        this_dict[label] = create_param_item(param)
                else:
                    # Should be a string. Replace {det} with det if needed
                    if '{det}' in v:
                        v = v.format(det=det)

                    if v in params_dict:
                        this_config[k] = create_param_item(params_dict[v])

        def _format_relative_constraints(
            this_dict: dict[str, Any],
            prefix: str,
        ) -> None:
            tvec_names = [
                f'{prefix}_tvec_x',
                f'{prefix}_tvec_y',
                f'{prefix}_tvec_z',
            ]
            tilt_names = param_names_euler_convention(prefix, euler_convention)

            this_config = this_dict.setdefault('translation', {})
            tvec_keys = ['X', 'Y', 'Z']
            for key, name in zip(tvec_keys, tvec_names):
                this_config[key] = create_param_item(params_dict[name])

            this_config = this_dict.setdefault('tilt', {})
            tilt_keys = TILT_LABELS_EULER[euler_normalized]
            for key, name in zip(tilt_keys, tilt_names):
                this_config[key] = create_param_item(params_dict[name])

        if self.relative_constraints == RelativeConstraintsType.none:
            det_dict = tree_dict.setdefault('detectors', {})
            for det_key in self.instr.detectors:
                this_config = det_dict.setdefault(det_key, {})
                this_template = copy.deepcopy(detector_template)

                # For the parameters, we need to convert dashes to underscores
                det = det_key.replace('-', '_')
                recursively_format_det(det, this_config, this_template)
        elif self.relative_constraints == RelativeConstraintsType.group:
            group_dict = tree_dict.setdefault('detector panels', {})
            for group in self.instr.detector_groups:
                this_dict = group_dict.setdefault(group, {})
                prefix = group.replace('-', '_')
                _format_relative_constraints(this_dict, prefix)
        elif self.relative_constraints == RelativeConstraintsType.system:
            this_dict = tree_dict.setdefault('instrument', {})
            prefix = 'system'
            _format_relative_constraints(this_dict, prefix)
        else:
            raise NotImplementedError(self.relative_constraints)

        if self.format_extra_params_func is not None:
            self.format_extra_params_func(params_dict, tree_dict, create_param_item)

        # Now all keys should have been used. Verify this is true.
        if sorted(used_params) != sorted(list(params_dict)):
            used = ', '.join(sorted(used_params))
            params = ', '.join(sorted(params_dict))
            msg = (
                f'Internal error: used_params ({used})\n\ndid not match '
                f'params_dict! ({params})'
            )
            raise Exception(msg)

        return tree_dict

    def initialize_tree_view(self) -> None:
        if hasattr(self, 'tree_view'):
            # It has already been initialized
            return

        tree_dict = self.tree_view_dict_of_params
        self.tree_view = MultiColumnDictTreeView(
            tree_dict,
            self.tree_view_columns,
            parent=self.parent(),  # type: ignore[arg-type]
            model_class=self.tree_view_model_class,
        )
        self.tree_view.check_selection_index = 2
        self.tree_view.dict_modified.connect(self.params_modified)
        self.ui.tree_view_layout.addWidget(self.tree_view)

        # Make the key section a little larger
        self.tree_view.header().resizeSection(0, 300)

        self.update_disabled_editor_paths()

    def reinitialize_tree_view(self) -> None:
        # Keep the same scroll position
        scrollbar = self.tree_view.verticalScrollBar()
        scroll_value = scrollbar.value()

        self.ui.tree_view_layout.removeWidget(self.tree_view)
        self.tree_view.deleteLater()
        del self.tree_view
        self.initialize_tree_view()

        # Restore scroll bar position
        self.tree_view.verticalScrollBar().setValue(scroll_value)

    def update_tree_view(self) -> None:
        if self._ignore_next_tree_view_update:
            # Sometimes this is necessary when updating multiple
            # parameters at once.
            self._ignore_next_tree_view_update = False
            return

        tree_dict = self.tree_view_dict_of_params
        self.tree_view.model().config = tree_dict
        self.tree_view.reset_gui()

    def on_pinhole_correction_settings_modified(self) -> None:
        self.pinhole_correction_settings_modified.emit()

    def clear_polar_view_tth_correction(self, show_warning: bool = True) -> None:
        editor = self.pinhole_correction_editor
        if editor.apply_to_polar_view:
            if show_warning:
                msg = 'Polar view correction will be disabled for this operation'
                QMessageBox.information(self.parent(), 'HEXRD', msg)  # type: ignore[arg-type]
            editor.apply_to_polar_view = False

    @property
    def tree_view_columns(self) -> Any:
        return self.tree_view_model_class.COLUMNS

    @property
    def tree_view_model_class(self) -> Any:
        if self.delta_boundaries:
            return DeltaCalibrationTreeItemModel
        else:
            return DefaultCalibrationTreeItemModel


TILT_LABELS_EULER = {
    None: ('X', 'Y', 'Z'),
    ('xyz', True): ('X', 'Y', 'Z'),
    ('zxz', False): ('Z', "X'", "Z''"),
}

RELATIVE_CONSTRAINT_LABELS = {
    RelativeConstraintsType.none: 'None',
    RelativeConstraintsType.system: 'Instrument Rigid Body',
    RelativeConstraintsType.group: 'Detector Rigid Body',
}
ROTATION_CENTER_LABELS = {
    RotationCenter.instrument_mean_center: 'Mean Instrument Center',
    RotationCenter.group_mean_center: 'Detector Center',
    RotationCenter.lab_origin: 'Origin',
}
ROTATION_CENTER_LABELS_R = {v: k for k, v in ROTATION_CENTER_LABELS.items()}


def guess_engineering_constraints(instr: HEDMInstrument) -> str | None:
    # First guess the instrument type.
    instr_type = guess_instrument_type(instr.detectors)

    if instr_type == 'TARDIS':
        # Make sure it contains both image plates
        required_detectors = ['IMAGE-PLATE-2', 'IMAGE-PLATE-4']
        if all(x in instr.detectors for x in required_detectors):
            return instr_type

    return None
