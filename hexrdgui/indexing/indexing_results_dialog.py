from __future__ import annotations

import copy
from pathlib import Path
from typing import TYPE_CHECKING, Any

from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg as FigureCanvas
from matplotlib.figure import Figure
import numpy as np

from PySide6.QtCore import QMetaObject, Signal, QObject, Qt, Slot
from PySide6.QtWidgets import QFileDialog, QSizePolicy, QWidget

from hexrd.cli.fit_grains import GrainData
from hexrd.hedm.experiment import SeedSearch
from hexrd.hedm.find_orientations import _find_peaks
from hexrd.rotations import mapAngle

from hexrdgui.color_map_editor import ColorMapEditor
from hexrdgui.create_hedm_instrument import create_hedm_instrument
from hexrdgui.grains_viewer_dialog import GrainsViewerDialog
from hexrdgui.hexrd_config import HexrdConfig
from hexrdgui.indexing.eta_omega_maps import EtaOmeMaps, filter_maps
from hexrdgui.indexing.utils import write_grains_txt
from hexrdgui.navigation_toolbar import NavigationToolbar
from hexrdgui.scaling import SCALING_OPTIONS
from hexrdgui.ui_loader import UiLoader
from hexrdgui.utils import block_signals
from hexrdgui.utils.dialog import add_help_url
from hexrdgui.utils.matplotlib import remove_artist

if TYPE_CHECKING:
    from matplotlib.collections import PathCollection
    from numpy.typing import NDArray


class IndexingResultsDialog(QObject):
    accepted = Signal()
    rejected = Signal()

    def __init__(
        self,
        ome_maps: Any,
        grains_table: np.ndarray,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)

        loader = UiLoader()
        self.ui = loader.load_file('indexing_results_dialog.ui', parent)

        add_help_url(self.ui.button_box, 'workflows/hedm/indexing/#results')

        self.ome_maps = ome_maps
        self.grains_table = grains_table
        self.cmap = HexrdConfig().default_cmap
        self.norm = None
        self.transform = lambda x: x
        self._plot_grains_mode = False

        # Cache the sim results so we only have to compute them once
        self.cached_sim_results: dict[tuple[str, int], Any] = {}

        # Unindexed spots and the number of labeled spots for each hkl
        self.cached_unindexed_spots: dict[str, tuple[NDArray[np.float64], int]] = {}
        self._unindexed_lines: PathCollection | None = None

        self.setup_plot()
        self.setup_color_map()
        self.setup_grain_id_options()
        self.setup_hkl_options()
        self.update_enable_states()

        self.setup_connections()

    def setup_connections(self) -> None:
        self.ui.view_grains.clicked.connect(self.view_grains)
        self.ui.current_hkl.currentIndexChanged.connect(self.update_plot)
        self.ui.show_results.toggled.connect(self.show_results_toggled)
        self.ui.grain_id.currentIndexChanged.connect(self.update_spots)
        self.ui.show_all_grains.toggled.connect(self.show_all_grains_toggled)
        self.ui.export_grains.clicked.connect(self.on_export_grains_clicked)
        self.ui.show_unindexed_spots.toggled.connect(self.update_unindexed_spots)

        self.ui.accepted.connect(self.accepted.emit)
        self.ui.rejected.connect(self.rejected.emit)

    def update_enable_states(self) -> None:
        show_results = self.ui.show_results.isChecked()
        show_all_grains = self.ui.show_all_grains.isChecked()

        enable_grain_id = show_results and not show_all_grains
        self.ui.grain_id_label.setEnabled(enable_grain_id)
        self.ui.grain_id.setEnabled(enable_grain_id)

        self.ui.show_all_grains.setEnabled(show_results)

    def show_results_toggled(self) -> None:
        self.update_enable_states()
        self.update_spots()

    def show_all_grains_toggled(self) -> None:
        self.update_enable_states()
        self.update_spots()

    def exec(self) -> None:
        self.update_plot()
        self.ui.exec()

    @Slot()
    def show(self) -> None:
        self.update_plot()
        self.ui.show()

    def show_later(self) -> None:
        # In case this was called in a separate thread, post the show() to the
        # event loop. Otherwise, on Mac, the dialog will not move to the front.
        QMetaObject.invokeMethod(self, 'show', Qt.ConnectionType.QueuedConnection)

    def on_export_grains_clicked(self) -> None:
        selected_file, selected_filter = QFileDialog.getSaveFileName(
            self.ui,
            'Save Grains',
            HexrdConfig().working_dir,
            'Output files (*.out *.txt);; NPZ files (*.npz)',
        )

        if not selected_file:
            return

        HexrdConfig().working_dir = str(Path(selected_file).parent)

        self.export_grains(selected_file)

    def export_grains(self, filename: str | Path) -> None:
        filename = Path(filename)
        grains = self.grains_table
        if filename.suffix.lower() == '.npz':
            # Save as an npz
            grain_data = GrainData.from_array(grains)
            grain_data.save(filename)
        else:
            # Save as txt
            write_grains_txt(grains, str(filename))

    @property
    def extent(self) -> tuple[float, float, float, float]:
        etas = np.degrees(self.ome_maps.etas)
        omes = np.degrees(self.ome_maps.omegas)
        return (etas[0], etas[-1], omes[-1], omes[0])

    @property
    def hkls(self) -> list[str]:
        return self.plane_data.getHKLs(*self.ome_maps.iHKLList, asStr=True)

    @property
    def show_all_grains(self) -> bool:
        return self.ui.show_all_grains.isChecked()

    @property
    def selected_grain_ids(self) -> list[int]:
        # Currently: all or one
        if self.show_all_grains:
            return list(range(len(self.grains_table)))

        return [self.ui.grain_id.currentData()]

    def setup_grain_id_options(self) -> None:
        w = self.ui.grain_id
        with block_signals(w):
            w.clear()
            for i in range(len(self.grains_table)):
                display_id = int(self.grains_table[i][0])
                w.addItem(str(display_id), i)

    def setup_hkl_options(self) -> None:
        w = self.ui.current_hkl
        with block_signals(w):
            w.clear()
            w.addItems(self.hkls)

    @property
    def show_spots(self) -> bool:
        return self.ui.show_results.isChecked()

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

    @property
    def scaled_image_data(self) -> np.ndarray:
        return self.transform(self.image_data)

    @property
    def plane_data(self) -> Any:
        return self.ome_maps.planeData

    @property
    def munged_plane_data(self) -> Any:
        # This plane data object is a deep copy of the original one that
        # gets its hkls manipulated. We expect the original plane data to
        # not be modified while this dialog is open.
        if not hasattr(self, '_munged_plane_data'):
            self._munged_plane_data = copy.deepcopy(self.plane_data)

        return self._munged_plane_data

    @property
    def image_data(self) -> np.ndarray:
        return self.ome_maps.dataStore[self.current_hkl_index]

    @property
    def ome_period(self) -> np.ndarray:
        return self.ome_maps.omeEdges[0] + np.radians([0, 360])

    @property
    def eta_period(self) -> np.ndarray:
        return self.ome_maps.etaEdges[0] + np.radians([0, 360])

    def draw(self) -> None:
        self.canvas.draw()

    @property
    def current_hkl(self) -> str:
        return self.ui.current_hkl.currentText()

    @property
    def current_hkl_index(self) -> int:
        return self.ui.current_hkl.currentIndex()

    def set_cmap(self, cmap: Any) -> None:
        self.cmap = cmap
        if hasattr(self, 'im'):
            self.im.set_cmap(cmap)
            self.draw()

    def set_norm(self, norm: Any) -> None:
        self.norm = norm
        if hasattr(self, 'im'):
            self.im.set_norm(norm)
            self.draw()

    def set_scaling(self, scaling_name: str) -> None:
        self.transform = SCALING_OPTIONS[scaling_name]
        self.update_plot()

    def view_grains(self) -> None:
        if not hasattr(self, '_grains_viewer_dialog'):
            self._grains_viewer_dialog = GrainsViewerDialog(self.grains_table, self.ui)
            self._grains_viewer_dialog.plot_grains_visible = False

        self._grains_viewer_dialog.show()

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

        im.set_cmap(self.cmap)
        im.set_norm(self.norm)

        self.update_spots()
        self.update_unindexed_spots()

        im.set_extent(self.extent)

        ax.relim()
        ax.autoscale_view()
        ax.axis('auto')

        # We have fixed extents, so disable autoscaling.
        ax.autoscale(False)

        self.draw()

    def clear_spot_lines(self) -> None:
        if hasattr(self, '_spot_lines'):
            remove_artist(self._spot_lines)
            del self._spot_lines

    def update_spots(self) -> None:
        self.clear_spot_lines()
        if not self.show_spots:
            self.draw()
            return

        self.create_spots()
        if self.spots.size:
            kwargs: dict[str, Any] = {
                'x': self.spots[:, 0],
                'y': self.spots[:, 1],
                's': 30,
                'c': 'lime',
                'marker': 'o',
            }
            self._spot_lines = self.ax.scatter(**kwargs)

        self.draw()

    def simulate_rotation_series(self, hkl_str: str, grain_idx: int) -> dict[str, Any]:
        cache_key = (hkl_str, grain_idx)
        if cache_key in self.cached_sim_results:
            return self.cached_sim_results[cache_key]

        instr = create_hedm_instrument()

        plane_data = self.munged_plane_data

        # Put exclusions on everything except the current hkl
        all_hkls = plane_data.getHKLs(asStr=True, allHKLs=True)
        enabled_idx = all_hkls.index(hkl_str)

        exclusions = plane_data.exclusions
        exclusions[:] = True
        exclusions[enabled_idx] = False

        plane_data.exclusions = exclusions

        crystal_params = self.grains_table[grain_idx][3:15]

        kwargs = {
            'plane_data': plane_data,
            'grain_param_list': [crystal_params],
            'ome_period': self.ome_period,
        }
        sim_data = instr.simulate_rotation_series(**kwargs)

        self.cached_sim_results[cache_key] = sim_data
        return sim_data

    def generate_spots_data(self, grain_ids: list[int] | None = None) -> np.ndarray:
        if grain_ids is None:
            grain_ids = self.selected_grain_ids

        hkl_str = self.current_hkl

        all_angles = []
        for grain_id in grain_ids:
            # This will return cached results if they are available
            sim_data = self.simulate_rotation_series(hkl_str, grain_id)

            # Combine angles from all detectors
            for psim in sim_data.values():
                _, _, valid_angs, _, _ = psim
                for angles in valid_angs:
                    all_angles.append(angles[:, 1:])

        output = np.degrees(np.concatenate(all_angles))

        # Fix eta period
        output[:, 0] = mapAngle(
            output[:, 0], np.degrees(self.eta_period), units='degrees'
        )
        return output

    def create_spots(self) -> None:
        self.spots = self.generate_spots_data()

    @property
    def show_unindexed_spots(self) -> bool:
        return self.ui.show_unindexed_spots.isChecked()

    @property
    def seed_search_maps(self) -> EtaOmeMaps:
        # Find orientations labels spots on the filtered maps, so apply the
        # same filtering here as the eta omega maps viewer does.
        if not hasattr(self, '_seed_search_maps'):
            maps = copy.copy(self.ome_maps)
            # The filter works in place, so filter a copy of the data
            maps.dataStore = self.ome_maps.dataStore.copy()
            config = HexrdConfig().indexing_config['find_orientations']
            filter_maps(maps, config['orientation_maps'])
            self._seed_search_maps = maps

        return self._seed_search_maps

    def generate_labeled_spots(self) -> NDArray[np.float64]:
        # Label spots for the current hkl the same way that the seed search
        # does. Returns the (eta, omega) spot centers in degrees.
        config = HexrdConfig().indexing_config['find_orientations']

        # Defaults for other methods may have been merged into the method
        # dict. Use the first one, as the eta omega maps viewer does.
        seed_search_config = copy.copy(config['seed_search'])
        method = seed_search_config['method']
        method_name = next(iter(method))
        seed_search_config['method'] = {method_name: method[method_name]}
        seed_search = SeedSearch.from_dict(
            seed_search_config, config['omega']['tolerance']
        )

        # The peak finder cleans the map in place, so give it a copy
        ring_map = self.seed_search_maps.dataStore[self.current_hkl_index].copy()
        num_spots, coms = _find_peaks(ring_map, seed_search)
        coms = coms[:num_spots]
        coms = coms[~np.isnan(coms[:, 0])]

        # Convert bin indices to angles as the seed search does
        maps = self.ome_maps
        ome_step = maps.omegas[1] - maps.omegas[0]
        eta_step = maps.etas[1] - maps.etas[0]
        omes = maps.omeEdges[0] + (0.5 + coms[:, 0]) * ome_step
        etas = maps.etaEdges[0] + (0.5 + coms[:, 1]) * eta_step
        etas = mapAngle(etas, self.eta_period)

        return np.degrees(np.column_stack((etas, omes)))

    def update_unindexed_spots(self) -> None:
        if self._unindexed_lines is not None:
            remove_artist(self._unindexed_lines)
            self._unindexed_lines = None

        label = self.ui.unindexed_spots_label
        label.clear()
        if not self.show_unindexed_spots:
            self.draw()
            return

        if self.current_hkl not in self.cached_unindexed_spots:
            labeled = self.generate_labeled_spots()

            # Compare against every grain, not just the ones being shown
            all_grains = list(range(len(self.grains_table)))
            predicted = self.generate_spots_data(all_grains)

            config = HexrdConfig().indexing_config['find_orientations']
            tolerances = (config['eta']['tolerance'], config['omega']['tolerance'])
            unindexed = find_unindexed_spots(labeled, predicted, tolerances)
            self.cached_unindexed_spots[self.current_hkl] = (
                labeled[unindexed],
                len(labeled),
            )

        spots, num_labeled = self.cached_unindexed_spots[self.current_hkl]
        text = f'{len(spots)} of {num_labeled} labeled spots unindexed'
        if num_labeled:
            text += f' ({len(spots) / num_labeled:.1%})'
        label.setText(text)
        if spots.size:
            self._unindexed_lines = self.ax.scatter(
                x=spots[:, 0],
                y=spots[:, 1],
                s=40,
                c='red',
                marker='x',
                zorder=3,
            )

        self.draw()

    def update_cmap_bounds(self) -> None:
        if not hasattr(self, 'color_map_editor'):
            return

        self.color_map_editor.update_bounds(self.scaled_image_data)

    @property
    def plot_grains_mode(self) -> bool:
        return self._plot_grains_mode

    @plot_grains_mode.setter
    def plot_grains_mode(self, b: bool) -> None:
        if self.plot_grains_mode == b:
            return

        title = 'Grains Plot' if b else 'Indexing Results'
        show_results_text = 'Show grains?' if b else 'Show results?'

        self.ui.button_box.setVisible(not b)
        self.ui.setWindowTitle(title)
        self.ui.show_results.setText(show_results_text)

        self._plot_grains_mode = b


def find_unindexed_spots(
    labeled: NDArray[np.float64],
    predicted: NDArray[np.float64],
    tolerances: tuple[float, float],
) -> NDArray[np.bool_]:
    """Flag the labeled spots that no predicted spot lies within tolerance of

    Spots are (eta, omega) rows and tolerances are (eta, omega), all in
    degrees. Angle differences wrap around 360 degrees.
    """
    unindexed = np.ones(len(labeled), dtype=bool)
    for i, spot in enumerate(labeled):
        diff = np.abs((predicted - spot + 180) % 360 - 180)
        unindexed[i] = not np.any(np.all(diff <= tolerances, axis=1))

    return unindexed
