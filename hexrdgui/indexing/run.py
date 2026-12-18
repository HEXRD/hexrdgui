from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import numpy as np

from PySide6.QtCore import QMetaObject, QObject, QThreadPool, Qt, Signal, Slot
from PySide6.QtWidgets import QMessageBox, QWidget

from hexrd import instrument
from hexrd.hedm.cli.fit_grains import write_results as write_fit_grains_results
from hexrd.hedm.experiment import HedmExperiment
from hexrd.hedm.find_orientations import (
    EtaOmegaMaps,
    build_eta_omega_maps,
    cluster_grains,
    generate_trial_orientations,
    load_plane_data,
    score_orientations,
    select_min_samples,
)
from hexrd.hedm.fitgrains import fit_grains

from hexrdgui.async_worker import AsyncWorker
from hexrdgui.hexrd_config import HexrdConfig
from hexrdgui.indexing.create_config import (
    create_indexing_config,
    get_indexing_material,
)
from hexrdgui.indexing.eta_omega_maps import EtaOmeMaps
from hexrdgui.indexing.fit_grains_options_dialog import FitGrainsOptionsDialog
from hexrdgui.indexing.fit_grains_results_dialog import FitGrainsResultsDialog
from hexrdgui.indexing.fit_grains_select_dialog import FitGrainsSelectDialog
from hexrdgui.indexing.indexing_results_dialog import IndexingResultsDialog
from hexrdgui.indexing.ome_maps_select_dialog import OmeMapsSelectDialog
from hexrdgui.indexing.ome_maps_viewer_dialog import OmeMapsViewerDialog
from hexrdgui.indexing.utils import generate_grains_table, hkls_missing_in_list
from hexrdgui.progress_dialog import ProgressDialog
from hexrdgui.utils import format_big_int


class Runner(QObject):
    progress_text = Signal(str)
    accept_progress_signal = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._parent = parent
        self.cancel_tracker: CancelTracker | None = None
        self._dialogs: dict[str, Any] = {}

        self.progress_dialog: ProgressDialog
        self._set_dialog('progress_dialog', ProgressDialog(self._parent))
        self.clear_cancel_tracker()

        self.setup_connections()

    def setup_connections(self) -> None:
        self.progress_text.connect(self.progress_dialog.setLabelText)
        self.accept_progress_signal.connect(self.progress_dialog.accept)
        self.progress_dialog.cancel_clicked.connect(self.on_cancel_clicked)

    def _set_dialog(self, name: str, dialog: Any) -> None:
        previous = self._dialogs.pop(name, None)
        if previous is not None:
            self._dispose_dialog(previous)

        # Controllers belong to the workflow. Their widgets keep the main
        # window as their visual parent, but must be deleted with the controller.
        dialog.setParent(self)
        dialog.destroyed.connect(dialog.ui.deleteLater)
        self._dialogs[name] = dialog
        setattr(self, name, dialog)

    @staticmethod
    def _dispose_dialog(dialog: Any) -> None:
        # Hiding avoids firing rejected signals, which can restart a workflow.
        dialog.ui.hide()
        if isinstance(dialog, ProgressDialog):
            dialog.messages_widget.release_output()
        dialog.ui.deleteLater()
        dialog.deleteLater()

    def _clear_dialogs(self) -> None:
        for name in list(self._dialogs):
            if name != 'progress_dialog':
                self._dispose_dialog(self._dialogs.pop(name))
                setattr(self, name, None)

    def dispose(self) -> None:
        """Release an idle workflow before replacing it with a new one."""
        self._clear_dialogs()
        self._dispose_dialog(self._dialogs.pop('progress_dialog'))
        self.deleteLater()

    @property
    def thread_pool(self) -> QThreadPool:
        return QThreadPool.globalInstance()

    def update_progress_text(self, text: str) -> None:
        self.progress_text.emit(text)

    def accept_progress(self) -> None:
        self.accept_progress_signal.emit()

        # Hide the cancel button again
        self.progress_dialog.cancel_visible = False

    def on_async_error(self, t: tuple) -> None:
        # In case the progress dialog is open...
        self.accept_progress()

        exctype, value, traceback = t
        msg = f'An ERROR occurred: {exctype}: {value}.'
        QMessageBox.critical(self._parent, 'Error', msg)

    def reset_cancel_tracker(self) -> None:
        self.cancel_tracker = CancelTracker()

    def clear_cancel_tracker(self) -> None:
        self.cancel_tracker = None

    def on_cancel_clicked(self) -> None:
        if self.cancel_tracker is not None:
            self.cancel_tracker.need_to_cancel = True

    @property
    def operation_canceled(self) -> bool:
        return self.cancel_tracker is not None and self.cancel_tracker.need_to_cancel


class IndexingRunner(Runner):
    clustering_ran = Signal(bool)
    indexing_results_rejected = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._fit_grains_runner: FitGrainsRunner | None = None
        self.clear()

    def clear(self) -> None:
        self._clear_dialogs()
        if self._fit_grains_runner is not None:
            self._fit_grains_runner.dispose()
            self._fit_grains_runner = None
        self.ome_maps_select_dialog: OmeMapsSelectDialog | None = None
        self.ome_maps_viewer_dialog: OmeMapsViewerDialog | None = None
        self.indexing_results_dialog: IndexingResultsDialog | None = None
        self.ome_maps: EtaOmeMaps | None = None
        self.orientation_maps: EtaOmegaMaps | None = None
        self.grains_table: np.ndarray | None = None
        self.qfib = np.empty((4, 0))
        self.qbar = np.empty((4, 0))
        self.completeness = np.empty(0)
        self.is_rerunning_clustering = False

    def dispose(self) -> None:
        self.clear()
        super().dispose()

    def run(self) -> None:
        # We will go through these steps:
        # 1. Have the user select/generate eta omega maps
        # 2. Have the user view and threshold the eta omega maps
        # 3. Run the indexing
        self.select_ome_maps()

    def select_ome_maps(self) -> None:
        dialog = OmeMapsSelectDialog(self._parent)
        dialog.accepted.connect(self.ome_maps_selected)
        dialog.rejected.connect(self.clear)
        dialog.show()
        self._set_dialog('ome_maps_select_dialog', dialog)

    def ome_maps_selected(self) -> None:
        dialog = self.ome_maps_select_dialog
        if dialog is None:
            return

        indexing_config = HexrdConfig().indexing_config
        omaps = indexing_config['find_orientations']['orientation_maps']
        if dialog.method_name == 'load':
            self.ome_maps = EtaOmeMaps(dialog.file_name)
            self.ome_maps_select_dialog = None

            # Validate that the file's HKLs are present in the material.
            # If the file is a subset, exclude the extra material HKLs.
            pd = self.ome_maps.planeData
            material = get_indexing_material()

            file_hkls = pd.getHKLs().tolist()
            mat_hkls = material.planeData.getHKLs().tolist()
            in_mat_not_file = hkls_missing_in_list(mat_hkls, file_hkls)
            in_file_not_mat = hkls_missing_in_list(file_hkls, mat_hkls)
            if in_file_not_mat:
                msg = (
                    'The loaded eta omega maps contain HKLs that are '
                    'not present in the selected material:\n\n'
                )
                msg += ', '.join([str(x) for x in in_file_not_mat])
                print(msg)
                QMessageBox.critical(self._parent, 'Error', msg)
                return

            if in_mat_not_file:
                self._exclude_hkls_not_in_file(material, in_mat_not_file)

            # Save selected hkls as the active hkls. Convert them to tuples.
            omaps['active_hkls'] = pd.getHKLs(*self.ome_maps.iHKLList).tolist()

            self.ome_maps_loaded()
        else:
            # First, save the currently selected hkls as the active hkls
            material = get_indexing_material()
            omaps['active_hkls'] = material.planeData.getHKLs().tolist()

            # Create a full indexing config
            config = create_indexing_config()

            # Setup to generate maps in background
            self.progress_dialog.setWindowTitle('Generating Eta Omega Maps')
            self.progress_dialog.setRange(0, 0)  # no numerical updates

            worker = AsyncWorker(self.run_eta_ome_maps, config)
            worker.signals.result.connect(self._on_eta_ome_maps_generated)
            worker.signals.error.connect(self.on_async_error)
            worker.signals.finished.connect(self.accept_progress)
            self.thread_pool.start(worker)
            self.progress_dialog.exec()

    @staticmethod
    def _exclude_hkls_not_in_file(material: Any, hkls_to_exclude: list) -> None:
        """Exclude HKLs on the material that are not present in the file."""
        mat_pd = material.planeData
        new_exclusions = mat_pd.exclusions.copy()
        for i, hkl_dict in enumerate(mat_pd.hklDataList):
            for hkl in hkls_to_exclude:
                if np.array_equal(hkl_dict['hkl'], hkl):
                    new_exclusions[i] = True

        mat_pd.exclusions = new_exclusions

        HexrdConfig().flag_overlay_updates_for_material(material.name)
        HexrdConfig().overlay_config_changed.emit()

    def run_eta_ome_maps(self, config: HedmExperiment) -> None:
        self.update_progress_text('Generating eta omega maps')
        maps = build_eta_omega_maps(config, load_plane_data(config))
        self.ome_maps = EtaOmeMaps.from_maps(
            maps, config.get_active_material()._material.planeData
        )

    @Slot()
    def ome_maps_loaded(self) -> None:
        self.view_ome_maps()

    def _on_eta_ome_maps_generated(self) -> None:
        # Close progress before constructing the viewer on the GUI thread.
        self.accept_progress()
        QMetaObject.invokeMethod(
            self, 'ome_maps_loaded', Qt.ConnectionType.QueuedConnection
        )

    def view_ome_maps(self) -> None:
        # Now, show the Ome Map viewer
        dialog = OmeMapsViewerDialog(self.ome_maps, self._parent)
        dialog.accepted.connect(self.ome_maps_viewed)
        # Don't clear if this is rejected because we might have just
        # gone back after rejecting indexing results, and the user
        # might want to rerun the clustering.

        # Show later so the dialog will move to the front on Mac
        self._set_dialog('ome_maps_viewer_dialog', dialog)
        dialog.show_later()

    def ome_maps_viewed(self) -> None:
        find_orientations = HexrdConfig().indexing_config['find_orientations']
        dialog = self.ome_maps_viewer_dialog
        assert dialog is not None

        # Save the quaternion method used so we can check it in other places
        find_orientations['_quaternion_method'] = dialog.quaternion_method_name

        if dialog.quaternions_hand_picked:
            # If we did the hand-picked method, go ahead and skip now to
            # generating the grains table and running fit grains
            self.qbar = dialog.hand_picked_quaternions
            self.generate_grains_table()
            self.start_fit_grains_runner()
            return

        # The dialog should have automatically updated our internal config
        # Let's go ahead and run the indexing!

        # Create a full indexing config
        config = create_indexing_config()

        # Index the filtered preview while retaining the original maps for
        # revisiting the viewer.
        self.orientation_maps = copy.deepcopy(dialog.data.to_maps())

        # Setup to run indexing in background
        self.progress_dialog.setWindowTitle('Find Orientations')
        self.progress_dialog.setRange(0, 0)  # no numerical updates

        worker = AsyncWorker(self.generate_orientation_fibers, config)
        worker.signals.result.connect(self.orientation_fibers_generated)
        worker.signals.error.connect(self.on_async_error)
        self.thread_pool.start(worker)

        self.progress_dialog.exec()

    def generate_orientation_fibers(self, config: HedmExperiment) -> None:
        # Generate the orientation fibers
        self.update_progress_text('Generating orientation fibers')
        assert self.orientation_maps is not None
        self.qfib = generate_trial_orientations(
            config, load_plane_data(config), self.orientation_maps
        )
        if isinstance(self.qfib, np.memmap):
            # Release the user's grid file, including its Windows file lock.
            self.qfib = np.array(self.qfib)

    def orientation_fibers_generated(self) -> None:
        # Perform some validation
        qfib_warning_threshold = 1e8
        if self.qfib.shape[1] > qfib_warning_threshold:
            formatted = format_big_int(self.qfib.shape[1])
            msg = (
                f'Over {formatted} test orientations were '
                'generated. This may use up too much memory.\n\n'
                'Proceed anyways?'
            )

            response = QMessageBox.question(self._parent, 'WARNING', msg)
            if response == QMessageBox.StandardButton.No:
                # Go back to the eta omega maps viewer
                self.accept_progress()
                self.view_ome_maps()
                return

        worker = AsyncWorker(self.run_indexer)
        worker.signals.result.connect(self.indexer_finished)
        worker.signals.error.connect(self.on_async_error)
        self.thread_pool.start(worker)

    def run_indexer(self) -> None:
        config = create_indexing_config()
        assert self.orientation_maps is not None

        # Find orientations
        self.update_progress_text('Scoring orientations')
        self.completeness = score_orientations(
            config, self.orientation_maps.plane_data, self.orientation_maps, self.qfib
        )
        print('Scoring complete')

        orientations_cfg = HexrdConfig().indexing_config['find_orientations']
        if orientations_cfg.get('_write_scored_orientations'):
            # Write out the scored orientations
            filename = config.scored_orientations_file
            print(f'Writing scored orientations to {filename} ...')
            Path(filename).parent.mkdir(parents=True, exist_ok=True)
            np.savez_compressed(
                filename, test_quaternions=self.qfib, score=self.completeness
            )

    def indexer_finished(self) -> None:
        # Compute number of orientations run_cluster() will use
        # to make sure there aren't too many
        config = create_indexing_config()
        min_compl = config.find_orientations.clustering.completeness
        num_orientations = (np.array(self.completeness) > min_compl).sum()

        num_orientations_warning_threshold = 1e6
        if num_orientations > num_orientations_warning_threshold:
            formatted = format_big_int(num_orientations)
            msg = (
                f'Over {formatted} orientations are staged for '
                'clustering. This may use up too much memory.\n\n'
                'Proceed anyways?'
            )

            response = QMessageBox.question(self._parent, 'WARNING', msg)
            if response == QMessageBox.StandardButton.No:
                # Go back to the eta omega maps viewer
                self.accept_progress()
                self.view_ome_maps()
                return

        worker = AsyncWorker(self.run_cluster_functions)
        worker.signals.result.connect(
            self._on_run_cluster_functions_finished, Qt.ConnectionType.QueuedConnection
        )
        worker.signals.error.connect(self.on_async_error)
        self.thread_pool.start(worker)

    def _on_run_cluster_functions_finished(self) -> None:
        # This function was previously a nested function, but for some reason,
        # in the latest version of Qt (Qt 6.8.1), a queued connection on a
        # nested function no longer seems to work (the application freezes).
        # It appears to work, however, if this is a method on the object.

        # Since this is a QueuedConnection, we must accept the progress
        # before proceeding.
        self.accept_progress()
        self.confirm_indexing_results()

    @property
    def clustering_needs_min_samples(self) -> bool:
        # Determine whether we need the min_samples for clustering
        find_orientations = HexrdConfig().indexing_config['find_orientations']
        return all(
            (
                find_orientations['use_quaternion_grid'] is None,
                find_orientations.get('direct_search') is None,
                find_orientations['clustering']['algorithm'] != 'fclusterdata',
            )
        )

    def run_cluster_functions(self) -> None:
        if self.clustering_needs_min_samples:
            self.create_clustering_parameters()
        else:
            self.min_samples = 1

        self.run_cluster()

    def create_clustering_parameters(self) -> None:
        print('Creating cluster parameters...')
        self.update_progress_text('Creating cluster parameters')
        config = create_indexing_config()
        assert self.orientation_maps is not None
        self.min_samples = select_min_samples(
            config, self.orientation_maps.plane_data, self.orientation_maps, self.qfib
        )

    def run_cluster(self) -> None:
        print('Running cluster...')
        self.update_progress_text('Running cluster')
        config = create_indexing_config()
        plane_data = (
            self.orientation_maps.plane_data
            if self.orientation_maps is not None
            else load_plane_data(config)
        )
        self.qbar = cluster_grains(
            config,
            plane_data,
            self.qfib,
            np.asarray(self.completeness),
            min_samples=self.min_samples,
        )

        print('Clustering complete...')
        self.clustering_ran.emit(True)
        self.generate_grains_table()

    def generate_grains_table(self) -> None:
        self.update_progress_text('Generating grains table')
        num_grains = self.qbar.shape[1]
        if num_grains == 0:
            print('No grains found')
            self.grains_table = None
            return

        plural = 's' if num_grains != 1 else ''

        msg = f'{num_grains} grain{plural} found'
        self.update_progress_text(msg)
        print(msg)

        self.grains_table = generate_grains_table(self.qbar)
        HexrdConfig().find_orientations_grains_table = copy.deepcopy(self.grains_table)

    def confirm_indexing_results(self) -> None:
        if self.grains_table is None:
            msg = 'No grains found'
            QMessageBox.critical(self._parent, msg, msg)
            return

        dialog = IndexingResultsDialog(self.ome_maps, self.grains_table, self._parent)

        # We will automatically start fit grains after the indexing
        # is complete. The user can cancel this if they don't want to do it.
        dialog.accepted.connect(self.start_fit_grains_runner)

        def on_rejected() -> None:
            if not self.is_rerunning_clustering:
                # If the dialog is rejected, go back to the
                # eta-omega maps viewer
                self.view_ome_maps()

            self.indexing_results_rejected.emit()

        dialog.rejected.connect(on_rejected)

        # Show later so the dialog will move to the front on Mac
        self._set_dialog('indexing_results_dialog', dialog)
        dialog.show_later()

    def start_fit_grains_runner(self) -> None:
        if self.grains_table is None:
            msg = 'No grains found'
            QMessageBox.critical(self._parent, msg, msg)
            return

        if self._fit_grains_runner is not None:
            self._fit_grains_runner.dispose()
        runner = self._fit_grains_runner = FitGrainsRunner(
            grains_table=self.grains_table,
            indexing_runner=self,
            started_from_indexing=True,
            parent=self._parent,
        )
        runner.setParent(self)
        runner.run()


class FitGrainsRunner(Runner):
    def __init__(
        self,
        grains_table: np.ndarray | None = None,
        indexing_runner: IndexingRunner | None = None,
        started_from_indexing: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        """
        If the grains_table is set, the user will not be asked to specify a
        grains table. Otherwise, a dialog will appear asking the user to
        provide a grains table.

        If the indexing_runner is set, and the grains_table is not set, then
        an option for the grains table will be to use the one found on the
        indexing runner.
        """
        super().__init__(parent)
        self.grains_table = grains_table
        self.indexing_runner = indexing_runner
        self.started_from_indexing = started_from_indexing
        self.clear()

    def clear(self) -> None:
        self._clear_dialogs()
        self.fit_grains_select_dialog: FitGrainsSelectDialog | None = None
        self.fit_grains_options_dialog: FitGrainsOptionsDialog | None = None
        self.fit_grains_results_dialog: FitGrainsResultsDialog | None = None
        self.fit_grains_results: list[Any] | None = None
        self.result_grains_table: np.ndarray | None = None
        self.spots_data: dict | None = None

    def dispose(self) -> None:
        self.clear()
        self.grains_table = None
        self.indexing_runner = None
        super().dispose()

    def run(self) -> None:
        # We will go through these steps:
        # 1. If the table is not set, get the user to select one
        # 2. Display the fit grains options
        # 3. Run fit grains
        # 4. View the results
        self.select_grains_table()

    def select_grains_table(self) -> None:
        if self.grains_table is not None:
            # The grains table is already set. Go ahead to the options.
            self.view_fit_grains_options()
            return

        dialog = FitGrainsSelectDialog(self.indexing_runner, self._parent)
        dialog.accepted.connect(self.grains_table_selected)
        dialog.rejected.connect(self.clear)
        dialog.show()
        self._set_dialog('fit_grains_select_dialog', dialog)

    def grains_table_selected(self) -> None:
        assert self.fit_grains_select_dialog is not None
        self.grains_table = self.fit_grains_select_dialog.grains_table
        self.view_fit_grains_options()

    def view_fit_grains_options(self) -> None:
        find_orientations = HexrdConfig().indexing_config['find_orientations']
        quaternion_method = find_orientations.get('_quaternion_method')
        ensure_active_hkls_not_excluded = (
            self.started_from_indexing and quaternion_method == 'seed_search'
        )

        # Run dialog for user options
        dialog = FitGrainsOptionsDialog(
            grains_table=self.grains_table,
            ensure_active_hkls_not_excluded=ensure_active_hkls_not_excluded,
            parent=self._parent,
        )
        dialog.accepted.connect(self.fit_grains_options_accepted)
        dialog.rejected.connect(self.clear)

        def on_grains_table_modified() -> None:
            # Update our grains table
            self.grains_table = dialog.grains_table

        dialog.grains_table_modified.connect(on_grains_table_modified)
        self._set_dialog('fit_grains_options_dialog', dialog)
        dialog.show()

    def fit_grains_options_accepted(self) -> None:
        # Setup to run in background
        self.progress_dialog.setWindowTitle('Running Fit Grains')
        self.progress_dialog.setRange(0, 0)  # no numerical updates

        # Reset the local cancel tracker (used to track if we have canceled)
        self.reset_cancel_tracker()

        worker = AsyncWorker(self.run_fit_grains)
        worker.signals.result.connect(self.fit_grains_finished)
        worker.signals.error.connect(self.on_async_error)
        worker.signals.finished.connect(self.accept_progress)

        self.progress_dialog.cancel_visible = True
        self.thread_pool.start(worker)
        self.progress_dialog.exec()

    def run_fit_grains(self) -> None:
        cfg = create_indexing_config()
        write_spots = HexrdConfig().indexing_config.get('_write_spots', False)

        assert self.grains_table is not None
        num_grains = self.grains_table.shape[0]
        self.update_progress_text(f'Running fit grains on {num_grains} grains')
        kwargs = {
            'experiment': cfg,
            'grains_table': self.grains_table,
            'write_spots_files': write_spots,
        }
        if self.cancel_tracker:
            kwargs['check_if_canceled_func'] = self.cancel_tracker.get_need_to_cancel

        kwargs['return_pull_spots_data'] = True
        result = fit_grains(**kwargs)
        if self.operation_canceled:
            # Operation was canceled
            return

        assert result is not None
        self.fit_grains_results, self.spots_data = result
        self.result_grains_table = create_grains_table(self.fit_grains_results)
        print('Fit Grains Complete')
        HexrdConfig().fit_grains_grains_table = copy.deepcopy(self.result_grains_table)

        # If we wrote out the spots, let's write out the grains.out file too
        if write_spots:
            write_fit_grains_results(self.fit_grains_results, cfg)

    def fit_grains_finished(self) -> None:
        if self.operation_canceled:
            # Operation was canceled.
            self.view_fit_grains_options()
            return

        if self.fit_grains_results is None:
            msg = 'Grain fitting failed'
            QMessageBox.information(self._parent, msg, msg)
            return

        for result in self.fit_grains_results:
            # Convert to basic types before printing, so the print will look nice
            basic_types_result = tuple(
                (
                    x.item()
                    if isinstance(x, (np.generic, np.ndarray)) and x.ndim == 0
                    else (x.tolist() if isinstance(x, np.ndarray) else x)
                )
                for x in result
            )
            print(basic_types_result)

        self.view_fit_grains_results()

    def view_fit_grains_results(self) -> None:
        find_orientations = HexrdConfig().indexing_config['find_orientations']
        quaternion_method = find_orientations.get('_quaternion_method')
        allow_export_workflow = (
            self.started_from_indexing and quaternion_method == 'seed_search'
        )

        assert self.result_grains_table is not None
        spots_data = getattr(self, 'spots_data', None)
        dialog = create_fit_grains_results_dialog(
            grains_table=self.result_grains_table,
            allow_export_workflow=allow_export_workflow,
            spots_data=spots_data,
            initial_grains_table=self.grains_table,
            parent=self._parent,
        )
        self._set_dialog('fit_grains_results_dialog', dialog)
        dialog.show_later()


class CancelTracker:
    """This class is used to set/get whether a cancel is needed

    This will definitely be accessed by multiple threads, and a lock
    might be necessary in the future if it becomes more complex.
    """

    def __init__(self) -> None:
        self.need_to_cancel = False

    def get_need_to_cancel(self) -> bool:
        return self.need_to_cancel


def create_grains_table(fit_grains_results: list) -> np.ndarray:
    num_grains = len(fit_grains_results)
    shape = (num_grains, 21)
    grains_table = np.empty(shape)
    gw = instrument.GrainDataWriter(array=grains_table)
    for result in fit_grains_results:
        gw.dump_grain(*result)
    gw.close()
    return grains_table


def create_fit_grains_results_dialog(
    grains_table: np.ndarray,
    parent: QWidget | None = None,
    allow_export_workflow: bool = True,
    spots_data: dict | None = None,
    initial_grains_table: np.ndarray | None = None,
) -> FitGrainsResultsDialog:
    # Use the material to compute stress from strain
    indexing_config = HexrdConfig().indexing_config
    name: str | None = indexing_config.get('_selected_material')
    if name not in HexrdConfig().materials:
        name = HexrdConfig().active_material_name
    assert name is not None
    material = HexrdConfig().material(name)

    # Create the dialog
    dialog = FitGrainsResultsDialog(
        data=grains_table,
        material=material,
        parent=parent,
        allow_export_workflow=allow_export_workflow,
        spots_data=spots_data,
        initial_grains_table=initial_grains_table,
    )
    dialog.ui.resize(1200, 800)

    return dialog
