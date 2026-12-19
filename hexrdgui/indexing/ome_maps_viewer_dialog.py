from __future__ import annotations

import copy
from pathlib import Path
from typing import TYPE_CHECKING, Any

from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg as FigureCanvas
from matplotlib.figure import Figure
import numpy as np
import yaml

from PySide6.QtCore import Signal, SignalInstance, QObject, QTimer, Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QMessageBox,
    QSizePolicy,
    QSpinBox,
    QWidget,
)

from hexrd.constants import sigma_to_fwhm
from hexrd.hedm.experiment import SeedSearch
from hexrd.hedm.find_orientations import _find_peaks

from hexrdgui import resource_loader

from hexrdgui.color_map_editor import ColorMapEditor
from hexrdgui.hand_picked_fibers_widget import HandPickedFibersWidget
from hexrdgui.hexrd_config import HexrdConfig
from hexrdgui.indexing.eta_omega_maps import filter_maps
from hexrdgui.navigation_toolbar import NavigationToolbar
from hexrdgui.scaling import SCALING_OPTIONS
from hexrdgui.select_items_widget import SelectItemsWidget
from hexrdgui.ui_loader import UiLoader
from hexrdgui.utils import block_signals
from hexrdgui.utils.dialog import (
    add_help_url,
    fit_window_to_screen,
    restore_window_geometry,
    save_window_geometry,
)

# QSettings key for persisting this dialog's size/position across sessions.
GEOMETRY_SETTINGS_KEY = 'ome_maps_viewer_dialog/geometry'
# Leave a small margin so the window (and its resize handle) is not flush to the
# screen edge after auto-fitting.
FIT_MARGIN = 50
from hexrdgui.utils.matplotlib import remove_artist

import hexrdgui.constants
import hexrdgui.resources.indexing

if TYPE_CHECKING:
    import matplotlib as mpl
    from matplotlib.patches import Rectangle


DEFAULT_FWHM = sigma_to_fwhm


class OmeMapsViewerDialog(QObject):
    accepted = Signal()
    rejected = Signal()

    def __init__(self, data: Any, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        loader = UiLoader()
        self.ui = loader.load_file('ome_maps_viewer_dialog.ui', parent)

        url = 'workflows/hedm/indexing/#find-orientations'
        add_help_url(self.ui.button_box, url)

        self._data: Any = None
        self.working_dir: str = HexrdConfig().working_dir
        self.data = data
        self.cmap: str | mpl.colors.Colormap = HexrdConfig().default_cmap
        self.norm = None
        self.transform = lambda x: x
        self.spots = None
        self.reset_internal_config()

        self.setup_widget_paths()

        self.setup_combo_box_item_data()

        # Hide these tab bars. The user selects them via combo boxes.
        self.ui.quaternion_method_tab_widget.tabBar().hide()
        self.ui.seed_search_method_tab_widget.tabBar().hide()

        self.create_tooltips()

        self.setup_plot()
        self.setup_color_map()
        self.setup_hkls_table()

        self.hand_picked_fibers_widget = HandPickedFibersWidget(
            data, self.canvas, self.ax, self.ui
        )
        self.ui.hand_picked_fibers_layout.addWidget(self.hand_picked_fibers_widget.ui)

        self.update_gui()

        self.setup_connections()

        # This will trigger a re-draw and update of everything
        self.filter_modified()

    def setup_connections(self) -> None:
        self.ui.active_hkl.currentIndexChanged.connect(self.hkl_index_changed)
        self.ui.label_spots.toggled.connect(self.update_spots)
        self.ui.export_button.pressed.connect(self.on_export_button_pressed)
        self.ui.accepted.connect(self.on_accepted)
        self.ui.rejected.connect(self.on_rejected)

        self.ui.quaternion_method.currentIndexChanged.connect(
            self.quaternion_method_changed
        )

        self.ui.seed_search_method.currentIndexChanged.connect(
            self.seed_search_method_changed
        )

        self.color_map_editor.ui.minimum.valueChanged.connect(self.update_config)

        self.ui.select_working_dir.pressed.connect(self.select_working_dir)
        self.ui.eta_mask.valueChanged.connect(self.update_eta_mask_spans)
        self.ui.eta_mask.valueChanged.connect(self.draw)

        self.select_hkls_widget.selection_changed.connect(self.update_config)

        def changed_signal(w: QWidget) -> SignalInstance:
            if isinstance(w, (QDoubleSpinBox, QSpinBox)):
                return w.valueChanged
            elif isinstance(w, QComboBox):
                return w.currentIndexChanged
            elif isinstance(w, QCheckBox):
                return w.toggled
            else:
                raise Exception(f'Unhandled widget type: {type(w)}')

        for w in self.filter_widgets:
            changed_signal(w).connect(self.filter_modified)

        for w in self.yaml_widgets:
            changed_signal(w).connect(self.update_config)

        for w in self.seed_search_method_parameter_widgets:
            changed_signal(w).connect(self.update_spots)

        self.ui.select_quaternion_grid_file.pressed.connect(
            self.select_quaternion_grid_file
        )

        self.hand_picked_fibers_widget.fiber_step_modified.connect(
            self.synchronize_fiber_step_boxes
        )
        self.ui.fiber_step.valueChanged.connect(self.synchronize_fiber_step_boxes)

    def setup_combo_box_item_data(self) -> None:
        # Set the item data for the combo boxes to be the names we want
        item_data = [
            'seed_search',
            'grid_search',
            'hand_picked',
        ]
        for i, data in enumerate(item_data):
            self.ui.quaternion_method.setItemData(i, data)

        item_data = ['label', 'blob_dog', 'blob_log']
        for i, data in enumerate(item_data):
            self.ui.seed_search_method.setItemData(i, data)

        item_data = ['dbscan', 'sph-dbscan', 'ort-dbscan', 'fclusterdata']
        for i, data in enumerate(item_data):
            self.ui.clustering_algorithm.setItemData(i, data)

    def create_tooltips(self) -> None:
        tooltip = (
            'Full width at half maximum (FWHM) to use for the Gaussian '
            f'Laplace filter.\nDefault: {DEFAULT_FWHM:.2f}'
        )
        self.ui.filtering_fwhm.setToolTip(tooltip)
        self.ui.filtering_fwhm_label.setToolTip(tooltip)

    def select_quaternion_grid_file(self) -> None:
        title = 'Select quaternion grid file'
        filters = 'NPY files (*.npy)'
        selected_file, selected_filter = QFileDialog.getOpenFileName(
            self.ui, title, HexrdConfig().working_dir, filters
        )

        if selected_file:
            HexrdConfig().working_dir = str(Path(selected_file).parent)
            self.quaternion_grid_file = selected_file

    def update_enable_states(self) -> None:
        filtering = self.ui.apply_filtering.isChecked()
        apply_gl = self.ui.filtering_apply_gaussian_laplace.isChecked()
        fwhm_enabled = filtering and apply_gl

        self.ui.filtering_apply_gaussian_laplace.setEnabled(filtering)
        self.ui.filtering_fwhm.setEnabled(fwhm_enabled)
        self.ui.filtering_fwhm_label.setEnabled(fwhm_enabled)

    def reset_internal_config(self) -> None:
        self.config = copy.deepcopy(HexrdConfig().indexing_config)

    def show(self) -> None:
        self.update_plot()

        # Restore the user's last size/position, if we have saved one.
        restore_window_geometry(self.ui, GEOMETRY_SETTINGS_KEY)

        # The .ui file specifies a large default size (1900x1149). On a smaller
        # display - especially over remote desktops - that opens larger than the
        # screen with its edges/resize-handle off-screen and unreachable.
        # Shrink it to fit BEFORE showing: some window managers (notably over
        # NoMachine) ignore a resize requested after an oversized window has been
        # mapped, so it must map at a size that already fits. The dialog content
        # is in a scroll area (see the .ui) so it can shrink to any size.
        fit_window_to_screen(self.ui, FIT_MARGIN)

        self.ui.show()

        # Backstop: clamp again after mapping, once decoration geometry is known
        # (also re-clamps a restored geometry saved on a larger display).
        QTimer.singleShot(0, lambda: fit_window_to_screen(self.ui, FIT_MARGIN))

    def show_later(self) -> None:
        # In case this was called in a separate thread (which will
        # happen if the maps were generated), post the show() to the
        # event loop. Otherwise, on Mac, the dialog will not move to
        # the front.
        QTimer.singleShot(0, lambda: self.show())

    def on_accepted(self) -> None:
        # Update the config just in case...
        self.update_config()
        try:
            self.validate()
        except ValidationException as e:
            QMessageBox.critical(self.ui, 'HEXRD', str(e))
            self.ui.show()
            return

        self.save_config()
        self._save_geometry()
        self.accepted.emit()

    def on_rejected(self) -> None:
        self._save_geometry()
        self.rejected.emit()

    def _save_geometry(self) -> None:
        # Remember the dialog's size/position for next time.
        save_window_geometry(self.ui, GEOMETRY_SETTINGS_KEY)

    def validate(self) -> None:
        if self.quaternion_method_name == 'hand_picked':
            if self.hand_picked_quaternions.size == 0:
                msg = 'At least one fiber must be picked'
                raise ValidationException(msg)
        elif self.quaternion_method_name == 'grid_search':
            # Make sure the file exists.
            q_file = self.config['find_orientations']['use_quaternion_grid']
            path = Path(self.working_dir) / q_file if q_file else None
            if path is None or not path.is_file():
                msg = f'Quaternion file "{q_file}" does not exist!'
                raise ValidationException(msg)

            # Load the file and validate the shape
            try:
                quats = np.load(path)
            except ValueError:
                msg = f'Failed to load quaternion file "{q_file}" with numpy'
                raise ValidationException(msg)

            if quats.ndim != 2 or quats.shape[0] != 4:
                msg = (
                    f'The quaternion array in "{q_file}" must have a shape of '
                    f'(4, n), but instead has a shape of "{quats.shape}".'
                )
                raise ValidationException(msg)
        elif self.quaternion_method_name == 'seed_search':
            # Seed search. Make sure hkls were chosen.
            hkls = self.config['find_orientations']['seed_search']['hkl_seeds']
            if not hkls:
                raise ValidationException('No hkls selected')
        else:
            msg = f'Unhandled quaternion method: {self.quaternion_method_name}'
            raise ValidationException(msg)

    def setup_widget_paths(self) -> None:
        text = resource_loader.load_resource(
            hexrdgui.resources.indexing, 'gui_config_maps.yml'
        )
        self.gui_config_maps = yaml.load(text, Loader=yaml.FullLoader)

        paths = {}

        def recursive_get_paths(
            cur_config: dict[str, Any],
            cur_path: list[str],
        ) -> None:
            for key, value in cur_config.items():
                new_path = cur_path + [key]
                if isinstance(value, str):
                    paths[value] = new_path
                    continue

                recursive_get_paths(value, new_path)

        initial_path: list[str] = []
        recursive_get_paths(self.gui_config_maps, initial_path)
        self.widget_paths = paths

    @property
    def seed_search_method_parameter_widgets(
        self,
    ) -> list[QWidget]:
        maps = self.gui_config_maps
        methods = maps['find_orientations']['seed_search']['method']
        names = [v for d in methods.values() for v in d.values()]
        return [getattr(self.ui, x) for x in names]

    @property
    def quaternion_method_name(self) -> str:
        return self.ui.quaternion_method.currentData()

    @quaternion_method_name.setter
    def quaternion_method_name(self, v: str) -> None:
        w = self.ui.quaternion_method
        for i in range(w.count()):
            if v == w.itemData(i):
                w.setCurrentIndex(i)
                self.update_visibilities()
                self.update_quaternion_method_tab()
                self.update_hand_picked_active_state()
                return

        raise Exception(f'Unable to set quaternion_method: {v}')

    @property
    def quaternions_hand_picked(self) -> bool:
        return self.quaternion_method_name == 'hand_picked'

    @property
    def quaternion_grid_file(self) -> str:
        return self.ui.quaternion_grid_file.text()

    @quaternion_grid_file.setter
    def quaternion_grid_file(self, v: str) -> None:
        self.ui.quaternion_grid_file.setText(v)

    def update_visibilities(self) -> None:
        self.update_seed_search_visibilities()
        self.update_indexing_visibilities()
        self.update_clustering_visibilities()

    def update_hand_picked_active_state(self) -> None:
        self.hand_picked_fibers_widget.active = self.quaternions_hand_picked

    @staticmethod
    def set_widgets_visible(widgets: list[QWidget], visible: bool) -> None:
        for w in widgets:
            w.setVisible(visible)

    def update_seed_search_visibilities(self) -> None:
        widgets = [
            self.ui.select_hkls_group,
            self.ui.label_spots,
        ]
        visible = self.quaternion_method_name == 'seed_search'

        self.set_widgets_visible(widgets, visible)

    def update_indexing_visibilities(self) -> None:
        widgets = [
            self.ui.omega_group_box,
            self.ui.eta_group_box,
        ]
        visible = self.quaternion_method_name in ('seed_search', 'grid_search')

        self.set_widgets_visible(widgets, visible)

    def update_clustering_visibilities(self) -> None:
        widgets = [
            self.ui.clustering_group_box,
        ]
        visible = self.quaternion_method_name in ('seed_search', 'grid_search')

        self.set_widgets_visible(widgets, visible)

    @property
    def seed_search_method_name(self) -> str:
        return self.ui.seed_search_method.currentData()

    @seed_search_method_name.setter
    def seed_search_method_name(self, v: str) -> None:
        w = self.ui.seed_search_method
        for i in range(w.count()):
            if v == w.itemData(i):
                w.setCurrentIndex(i)
                self.update_seed_search_method_tab()
                return

        raise Exception(f'Unable to set seed_search_method: {v}')

    def filter_modified(self) -> None:
        self.update_enable_states()
        self.update_config()
        self.reset_filters()
        self.update_plot()

    @property
    def filter_widgets(self) -> list[QWidget]:
        return [
            self.ui.apply_filtering,
            self.ui.filtering_apply_gaussian_laplace,
            self.ui.filtering_fwhm,
        ]

    @property
    def filter_maps(self) -> bool | float:
        if not self.ui.apply_filtering.isChecked():
            return False

        if not self.ui.filtering_apply_gaussian_laplace.isChecked():
            return True

        # Keep this as a native type...
        return float(self.ui.filtering_fwhm.value())

    @filter_maps.setter
    def filter_maps(self, v: bool | float) -> None:
        if isinstance(v, bool):
            filtering = v
            apply_gl = False
            fwhm = DEFAULT_FWHM
        else:
            filtering = True
            apply_gl = True
            fwhm = v

        self.ui.apply_filtering.setChecked(filtering)
        self.ui.filtering_apply_gaussian_laplace.setChecked(apply_gl)
        self.ui.filtering_fwhm.setValue(fwhm)

    def quaternion_method_changed(self) -> None:
        self.update_quaternion_method_tab()
        self.update_visibilities()
        self.update_hand_picked_active_state()
        self.update_config()
        self.update_spots()

    def seed_search_method_changed(self) -> None:
        self.update_seed_search_method_tab()
        self.update_config()
        self.update_spots()

    def update_quaternion_method_tab(self) -> None:
        # Take advantage of the naming scheme...
        method_tab = getattr(self.ui, self.quaternion_method_name + '_tab')
        self.ui.quaternion_method_tab_widget.setCurrentWidget(method_tab)

    def update_seed_search_method_tab(self) -> None:
        # Take advantage of the naming scheme...
        method_tab = getattr(self.ui, self.seed_search_method_name + '_tab')
        self.ui.seed_search_method_tab_widget.setCurrentWidget(method_tab)

    @property
    def hkls(self) -> list[str]:
        return self.data.planeData.getHKLs(*self.data.iHKLList, asStr=True)

    def update_hkl_options(self) -> None:
        # This won't trigger a re-draw. Can change in the future if needed.
        with block_signals(self.ui.active_hkl):
            self.ui.active_hkl.clear()
            self.ui.active_hkl.addItems(self.hkls)

    def setup_plot(self) -> None:
        # Create the figure and axes to use
        canvas = FigureCanvas(Figure(tight_layout=True))

        # Get the canvas to take up the majority of the screen most of the time
        canvas.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        fig = canvas.figure
        ax = fig.add_subplot()
        ax.set_title('Eta Omega Maps')
        ax.set_xlabel(r'$\eta$ ($\deg$)')
        ax.set_ylabel(r'$\omega$ ($\deg$)')
        ax.format_coord = self.format_coord  # type: ignore[method-assign]
        self.ui.canvas_layout.addWidget(canvas)

        self.toolbar = NavigationToolbar(canvas, self.ui, coordinates=True)
        self.ui.canvas_layout.addWidget(self.toolbar)

        # Center the toolbar
        self.ui.canvas_layout.setAlignment(self.toolbar, Qt.AlignmentFlag.AlignCenter)

        self.fig = fig
        self.ax = ax
        self.canvas = canvas

    def format_coord(self, x: float, y: float) -> str:
        # Format the coordinates to be displayed on the navigation toolbar.
        # The coordinates are displayed when the mouse is moved.
        float_format = '8.3f'
        delimiter = ',  '
        prefix = '   '

        labels = []
        labels.append(f'eta = {x:{float_format}}')
        labels.append(f'omega = {y:{float_format}}')

        return prefix + delimiter.join(labels)

    def setup_color_map(self) -> None:
        self.color_map_editor = ColorMapEditor(self, self.ui)
        self.ui.color_map_editor_layout.addWidget(self.color_map_editor.ui)
        self.update_cmap_bounds()

        # Set the initial max as 20
        self.color_map_editor.ui.maximum.setValue(20)

        # Eta bins the panel buffer excludes (and bins off the detector)
        # are NaN in the maps. Show them as masked by default.
        self.color_map_editor.enable_show_invalid()

    def setup_hkls_table(self) -> None:
        selected = self.config['find_orientations']['seed_search']['hkl_seeds']
        hkls = self.hkls
        items = [(x, i in selected) for i, x in enumerate(hkls)]
        self.select_hkls_widget = SelectItemsWidget(items, self.ui)
        layout = self.ui.select_hkls_widget_layout
        layout.addWidget(self.select_hkls_widget.ui)

    @property
    def selected_hkls(self) -> list[int]:
        return self.select_hkls_widget.selected_indices

    @property
    def data(self) -> Any:
        return self._data

    @data.setter
    def data(self, d: Any) -> None:
        if hasattr(self, '_data') and d == self._data:
            return

        self.raw_data = copy.deepcopy(d)

        # This data will have filters applied to it
        # We will make a shallow copy, and deep copy the data store
        # when filters are applied.
        self._data = copy.copy(self.raw_data)
        self.reset_filters()

        self.update_extent()
        self.update_cmap_bounds()

    @property
    def scaled_image_data(self) -> Any:
        return self.transform(self.image_data)

    @property
    def image_data(self) -> Any:
        return self.data.dataStore[self.current_hkl_index]

    def update_extent(self) -> None:
        etas = np.degrees(self.data.etas)
        omes = np.degrees(self.data.omegas)
        self.extent = (etas[0], etas[-1], omes[-1], omes[0])

    def update_cmap_bounds(self) -> None:
        if not hasattr(self, 'color_map_editor'):
            return

        self.color_map_editor.update_bounds(self.scaled_image_data)

        w = self.color_map_editor.ui.minimum
        w.setStyleSheet('background-color: yellow')
        note = 'NOTE: this is used to set find_orientations:threshold'
        if note not in w.toolTip():
            w.setToolTip(f'{w.toolTip()}\n\n{note}')

    @property
    def display_spots(self) -> bool:
        return all(
            (
                self.quaternion_method_name == 'seed_search',
                self.ui.label_spots.isChecked(),
            )
        )

    def clear_spot_lines(self) -> None:
        if hasattr(self, '_spot_lines'):
            remove_artist(self._spot_lines)
            del self._spot_lines

    def update_spots(self) -> None:
        self.clear_spot_lines()
        if not self.display_spots:
            self.draw()
            return

        self.create_spots()
        assert self.spots is not None
        if self.spots.size:
            kwargs = {
                'x': self.spots[:, 1],
                'y': self.spots[:, 0],
                's': 18,
                'c': 'm',
                'marker': '+',
            }
            self._spot_lines = self.ax.scatter(**kwargs)

        self.draw()

    def clear_eta_mask_spans(self) -> None:
        for span in getattr(self, '_eta_mask_spans', []):
            remove_artist(span)
        self._eta_mask_spans: list[Rectangle] = []

    def update_eta_mask_spans(self) -> None:
        # Shade the eta ranges that the eta mask excludes from the
        # completeness scoring. The data underneath stays visible, since
        # seeds may still be picked there.
        self.clear_eta_mask_spans()
        mask = self.ui.eta_mask.value()
        eta_min, eta_max = sorted(self.extent[:2])
        for center in (-90, 90):
            lo = max(center - mask, eta_min)
            hi = min(center + mask, eta_max)
            if lo < hi:
                span = self.ax.axvspan(
                    lo,
                    hi,
                    facecolor=(0.2, 0.4, 1, 0.15),
                    edgecolor=(0.2, 0.4, 1, 0.6),
                    hatch='//',
                    linewidth=0,
                )
                self._eta_mask_spans.append(span)

    def hkl_index_changed(self) -> None:
        w = self.hand_picked_fibers_widget
        w.current_hkl_index = self.current_hkl_index
        self.update_plot()

    def update_plot(self) -> None:
        ax = self.ax

        data = self.scaled_image_data
        if not hasattr(self, 'im'):
            im = ax.imshow(data)
            self.im = im
            self.original_extent = im.get_extent()
        else:
            im = self.im
            im.set_data(data)

        self.color_map_editor.data = data

        im.set_cmap(self.cmap)
        im.set_norm(self.norm)

        self.update_spots()
        self.update_current_fiber_plot()

        im.set_extent(self.extent)
        self.update_eta_mask_spans()

        ax.relim()
        ax.autoscale_view()
        ax.axis('auto')

        # Now disable autoscaling
        ax.autoscale(False)

        self.draw()

    def draw(self) -> None:
        self.canvas.draw()

    @property
    def current_hkl_index(self) -> int:
        return self.ui.active_hkl.currentIndex()

    def set_cmap(self, cmap: str | mpl.colors.Colormap) -> None:
        self.cmap = cmap
        if hasattr(self, 'im'):
            self.im.set_cmap(cmap)
            self.draw()

    def set_norm(self, norm: mpl.colors.Normalize | None) -> None:
        self.norm = norm
        if hasattr(self, 'im'):
            self.im.set_norm(norm)
            self.draw()

    def set_scaling(self, scaling_name: str) -> None:
        self.transform = SCALING_OPTIONS[scaling_name]
        self.update_plot()

    def create_spots(self) -> None:
        # We will clean the data for spot labeling, so make a deep copy
        data = copy.deepcopy(self.image_data)
        seed_search = SeedSearch.from_dict(
            self.config['find_orientations']['seed_search'], 0.5
        )
        _, spots = _find_peaks(data, seed_search)

        if spots.size:
            # Rescale the points to match the extents
            old_extent = self.original_extent
            old_x_range = (old_extent[0], old_extent[1])
            old_y_range = (old_extent[3], old_extent[2])
            new_x_range = (self.extent[0], self.extent[1])
            new_y_range = (self.extent[3], self.extent[2])

            spots[:, 1] = np.interp(spots[:, 1], old_x_range, new_x_range)
            spots[:, 0] = np.interp(spots[:, 0], old_y_range, new_y_range)

        self.spots = spots

    def on_export_button_pressed(self) -> None:
        selected_file, selected_filter = QFileDialog.getSaveFileName(
            self.ui,
            'Export Eta Omega Maps',
            HexrdConfig().working_dir,
            'NPZ files (*.npz)',
        )

        if selected_file:
            HexrdConfig().working_dir = str(Path(selected_file).parent)
            if not selected_file.endswith('.npz'):
                selected_file += '.npz'

            # Save the raw data out...
            self.raw_data.save_eta_ome_maps(selected_file)

    def select_working_dir(self) -> None:
        caption = 'Select directory to write scored orientations to'
        d = QFileDialog.getExistingDirectory(self.ui, caption, dir=self.working_dir)

        if d:
            self.working_dir = d

    @property
    def threshold(self) -> float:
        return self.color_map_editor.ui.minimum.value()

    @threshold.setter
    def threshold(self, v: float) -> None:
        if self.color_map_editor.ui.maximum.value() <= v:
            # Move the maximum so we can set the minimum also
            self.color_map_editor.ui.maximum.setValue(v + 1)

        self.color_map_editor.ui.minimum.setValue(v)

    @property
    def write_scored_orientations(self) -> bool:
        return self.ui.write_scored_orientations.isChecked()

    @write_scored_orientations.setter
    def write_scored_orientations(self, v: bool) -> None:
        self.ui.write_scored_orientations.setChecked(v)

    @property
    def yaml_widgets(self) -> list[QWidget]:
        return [getattr(self.ui, x) for x in self.widget_paths.keys()]

    @property
    def all_widgets(self) -> list[QWidget]:
        return (
            self.yaml_widgets
            + self.filter_widgets
            + [
                self.ui.quaternion_method,
                self.ui.quaternion_method_tab_widget,
                self.ui.seed_search_method,
                self.ui.seed_search_method_tab_widget,
                self.ui.active_hkl,
            ]
        )

    def update_gui(self) -> None:
        # Updates all of the widgets with their settings from the config
        self.update_hkl_options()

        with block_signals(*self.all_widgets):

            def setter(w: Any) -> Any:
                if isinstance(w, QComboBox):
                    return lambda x: w.setCurrentIndex(w.findData(x))

                # Assume it is a spin box of some kind
                return w.setValue

            config = self.config

            def set_val(w: Any, path: list[str]) -> None:
                cur = config
                for x in path:
                    if x not in cur:
                        # If it's not in the config, skip over it
                        return
                    cur = cur[x]

                setter(w)(cur)

            for w, path in self.widget_paths.items():
                w = getattr(self.ui, w)
                set_val(w, path)

            find_orientations = config['find_orientations']

            if find_orientations.get('_hand_picked_quaternions', False):
                self.quaternion_method_name = 'hand_picked'
            elif find_orientations['use_quaternion_grid']:
                self.quaternion_method_name = 'grid_search'
            else:
                self.quaternion_method_name = 'seed_search'

            self.quaternion_grid_file = find_orientations.get('_quat_file', '')

            # Update the method name
            method = find_orientations['seed_search']['method']
            self.seed_search_method_name = next(iter(method))

            # Also set the color map minimum to the threshold value...
            self.threshold = find_orientations['threshold']

            orientation_maps = find_orientations['orientation_maps']
            filtering = orientation_maps['filter_maps']
            fwhm = orientation_maps.get('filter_fwhm')
            if filtering is True and fwhm is not None:
                filtering = fwhm
            self.filter_maps = filtering

            key = '_write_scored_orientations'
            self.write_scored_orientations = find_orientations.get(key, False)

            self.working_dir = config.get('working_dir', HexrdConfig().working_dir)

            self.synchronize_fiber_step_boxes(self.ui.fiber_step.value())

    def update_config(self) -> None:
        # Update all of the config with their settings from the widgets
        config = self.config
        find_orientations = config['find_orientations']

        key = '_hand_picked_quaternions'
        find_orientations[key] = self.quaternions_hand_picked

        if self.quaternion_method_name == 'grid_search':
            quat_file = self.quaternion_grid_file
        else:
            quat_file = None
        find_orientations['use_quaternion_grid'] = quat_file
        find_orientations['_quat_file'] = self.quaternion_grid_file

        # Clear the method so it can be set to a different one
        method = find_orientations['seed_search']['method']
        method.clear()

        # Give it some dummy contents so the setter below will run
        method_name = self.seed_search_method_name
        dummy_method = self.gui_config_maps['find_orientations']['seed_search'][
            'method'
        ]
        method[method_name] = copy.deepcopy(dummy_method[method_name])

        def getter(w: Any) -> Any:
            if isinstance(w, QComboBox):
                return w.currentData

            # Assume it is a spin box of some kind
            return w.value

        def set_val(val: Any, path: list[str]) -> None:
            cur = config
            for x in path[:-1]:
                if x not in cur:
                    # If it's not in the config, skip over it
                    return
                cur = cur[x]

            cur[path[-1]] = val

        for w, path in self.widget_paths.items():
            w = getattr(self.ui, w)
            val = getter(w)()
            set_val(val, path)

        # Also set the threshold to the minimum color map value...
        find_orientations['threshold'] = self.threshold
        find_orientations['seed_search']['hkl_seeds'] = self.selected_hkls
        find_orientations['orientation_maps']['filter_maps'] = self.filter_maps
        # The GUI stores the LoG width as a numeric FWHM. Drop any imported
        # FWHM so disabling LoG cannot leave a second, stale width behind.
        find_orientations['orientation_maps'].pop('filter_fwhm', None)

        key = '_write_scored_orientations'
        find_orientations[key] = self.write_scored_orientations

        config['working_dir'] = self.working_dir

    def save_config(self) -> None:
        HexrdConfig().config['indexing'] = copy.deepcopy(self.config)

    def reset_filters(self) -> None:
        self.data.dataStore = self.raw_data.dataStore.copy()
        filter_maps(self.data, {'filter_maps': self.filter_maps})

    def synchronize_fiber_step_boxes(self, v: float) -> None:
        self.ui.fiber_step.setValue(v)
        self.hand_picked_fibers_widget.fiber_step = v

    @property
    def hand_picked_quaternions(self) -> Any:
        return self.hand_picked_fibers_widget.picked_quaternions

    def update_current_fiber_plot(self) -> None:
        self.hand_picked_fibers_widget.update_current()
        self.hand_picked_fibers_widget.draw_selected()


class ValidationException(Exception):
    pass
