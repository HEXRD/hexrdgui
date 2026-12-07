from __future__ import annotations

import functools
import os
import time
import glob
import weakref
from concurrent.futures import ThreadPoolExecutor, Future
from dataclasses import dataclass
from typing import Any, TYPE_CHECKING
from collections.abc import Callable

import numpy as np

from PySide6.QtCore import QObject, QThreadPool, Signal
from PySide6.QtWidgets import QMessageBox

if TYPE_CHECKING:
    from PySide6.QtWidgets import QWidget

from hexrd import imageseries
from hexrd.imageseries.omega import OmegaImageSeries

from hexrdgui.async_worker import AsyncWorker, AsyncWorkerCancelled, check_cancelled
from hexrdgui.hexrd_config import HexrdConfig
from hexrdgui.image_file_manager import ImageFileManager
from hexrdgui.progress_dialog import ProgressDialog
from hexrdgui.constants import (
    UI_AGG_INDEX_MAXIMUM,
    UI_AGG_INDEX_MEDIAN,
    UI_AGG_INDEX_SUM,
    UI_DARK_INDEX_AVERAGE,
    UI_DARK_INDEX_EMPTY_FRAMES,
    UI_DARK_INDEX_FILE,
    UI_DARK_INDEX_MAXIMUM,
    UI_DARK_INDEX_MEDIAN,
    UI_DARK_INDEX_NONE,
    UI_TRANS_INDEX_FLIP_HORIZONTALLY,
    UI_TRANS_INDEX_FLIP_VERTICALLY,
    UI_TRANS_INDEX_NONE,
    UI_TRANS_INDEX_ROTATE_180,
    UI_TRANS_INDEX_ROTATE_90,
    UI_TRANS_INDEX_TRANSPOSE,
)
from hexrdgui.singletons import QSingleton


class NoEmptyFramesException(Exception):
    pass


@dataclass
class _ProcessedImages:
    images: dict[str, Any]
    detector_shapes: dict[str, tuple[int, int]]
    unaggregated: dict[str, Any] | None
    hdf5_path: list | None


class _CancellableFrames:
    """Check for cancellation when a statistic reads a frame."""

    def __init__(self, images: Any, check_cancelled: Callable[[], None]) -> None:
        self._images = images
        self._check_cancelled = check_cancelled

    def __len__(self) -> int:
        return len(self._images)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._images, name)

    def __getitem__(self, key: Any) -> Any:
        self._check_cancelled()
        return self._images[key]


class ImageLoadManager(QObject, metaclass=QSingleton):
    # Emitted when new images are loaded
    progress_text = Signal(str)
    update_needed = Signal()
    new_images_loaded = Signal()
    images_transformed = Signal()
    live_update_status = Signal(bool)
    state_updated = Signal()
    enable_transforms = Signal()
    omegas_updated = Signal()

    def __init__(self) -> None:
        super().__init__(None)
        self.transformed_images = False
        self.progress_dialog: ProgressDialog | None = None
        self._worker: AsyncWorker | None = None
        self._processing_succeeded = False
        self._reset_frame_index = False
        self.files: Any = []
        self.empty_frames = 0
        self.data: Any = {}
        self._ui_parent_ref: weakref.ref[QWidget] | None = None

    @property
    def ui_parent(self) -> QWidget | None:
        # Weak: this singleton outlives every window handed to it.
        return self._ui_parent_ref() if self._ui_parent_ref is not None else None

    @ui_parent.setter
    def ui_parent(self, parent: QWidget | None) -> None:
        self._ui_parent_ref = weakref.ref(parent) if parent is not None else None

    @property
    def thread_pool(self) -> QThreadPool:
        return QThreadPool.globalInstance()

    @property
    def naming_options(self) -> list[str]:
        dets = HexrdConfig().detector_names
        if HexrdConfig().instrument_has_roi:
            groups: list[Any] = [HexrdConfig().detector_group(d) for d in dets]
            dets.extend([g for g in groups if g is not None])
        return dets

    def load_images(self, fnames: list) -> tuple[list, bool]:
        files = self.explict_selection(fnames)
        manual = False
        if not files:
            files = self.match_files(fnames)
            matched = self.check_success(files)
            if not matched:
                manual = True
                files = [[fname] for fname in fnames]
        return files, manual

    def check_success(self, files: list) -> bool:
        dets = HexrdConfig().detector_names
        options = self.naming_options
        # Make sure there are the same number of files for each detector
        # and at least one file per detector
        if (
            not files[0]
            or len(files) != len(dets)
            or any(len(files[0]) != len(elem) for elem in files)
        ):
            return False
        # If the files do not contain detector or group names they will need
        # to be manually matched
        return all(any(o in f for o in options) for f in files[0])

    def explict_selection(self, fnames: list) -> list:
        # Assume the user has selected all of the files they would like to load
        dets = HexrdConfig().detector_names
        files: list[Any] = [[] for i in range(len(dets))]
        for fname in fnames:
            path, f = os.path.split(fname)
            matches = [i for i, det in enumerate(dets) if det in f]
            if matches:
                idx = matches[0]
                files[idx].append(fname)
        if self.check_success(files):
            return files
        else:
            return []

    def match_files(self, fnames: list) -> list:
        dets = HexrdConfig().detector_names
        options = self.naming_options
        # Look for files that match everything except detector name
        # ex: /home/user/images/Ruby_line_ff_000017_ge1.npz becomes
        # /home/user/images/Ruby_line_ff_000017_*.npz
        search = []
        for f in fnames:
            path, fname = os.path.split(f)
            files = [option for option in options if option in fname]
            if not files:
                search.append('/'.join([path, fname]))
            else:
                for o in options:
                    next_file = o.join(fname.rsplit(files[0]))
                    search.append('/'.join([path, next_file]))
        files = self.match_selected_files(options, set(search))
        if not self.check_success(files):
            # Look in sibling directories if the matching files were not
            # found in the current directory.
            revised_search = []
            for f in fnames:
                directory = os.path.basename(os.path.dirname(f))
                for d in dets:
                    revised_search.append(d.join(f.split(directory)))
            files = self.match_selected_files(options, revised_search)
        return files

    def match_selected_files(self, options: list, search: Any) -> list:
        dets = HexrdConfig().detector_names
        files: list[Any] = [[] for i in range(len(dets))]
        results = [f for f in search if glob.glob(f, recursive=True)]
        results = [glob.glob(f, recursive=True) for f in results]
        if results:
            for fname in [fname for f in results for fname in f]:
                path, f = os.path.split(fname)
                matches = [i for i, op in enumerate(options) if op in f]
                if not matches:
                    root, dirs = os.path.split(path)
                    matches = [i for i, op in enumerate(options) if op in dirs]
                if len(matches):
                    for m in matches:
                        idx = m % len(dets)
                        files[idx].append('/'.join([path, f]))
        return files

    def read_data(
        self,
        files: Any = None,
        data: Any = None,
        ui_parent: QWidget | None = None,
        *,
        cancellable: bool = False,
        **kwargs: Any,
    ) -> bool:
        if self._worker is not None:
            return False

        # When this is pressed read in a complete set of data for all detectors.
        # Run the imageseries processing in a background thread and display a
        # loading dialog
        previous_inputs = self.files, self.empty_frames, self.data
        if files:
            self.parent_dir = HexrdConfig().images_dir
            self.files = files
            self.empty_frames = data['empty_frames'] if data else 0
        self.data = {} if data is None else data
        self.ui_parent = ui_parent
        self.set_state(kwargs.get('state', None))
        loaded = self.begin_processing(
            kwargs.get('postprocess', False),
            cancellable=cancellable,
            reset_frame_index=True,
        )
        if not loaded:
            self.files, self.empty_frames, self.data = previous_inputs
        return loaded

    def begin_processing(
        self,
        postprocess: bool = False,
        *,
        cancellable: bool = False,
        reset_frame_index: bool = False,
    ) -> bool:
        if self._worker is not None:
            return False

        self.update_status = HexrdConfig().live_update
        was_transformed = self.transformed_images
        self._processing_succeeded = False
        self._reset_frame_index = reset_frame_index

        progress_dialog = ProgressDialog(self.ui_parent, close_on_cancel=False)
        progress_dialog.setWindowTitle('Loading Processed Imageseries')
        progress_dialog.cancel_visible = cancellable
        progress_dialog.setValue(0)
        self.progress_dialog = progress_dialog

        worker = AsyncWorker(self.process_ims, postprocess)
        self._worker = worker
        progress_dialog.cancel_clicked.connect(worker.cancel)
        self.progress_text.connect(progress_dialog.setLabelText)
        worker.signals.progress.connect(progress_dialog.setValue)
        worker.signals.result.connect(self._commit_processed_images)
        worker.signals.error.connect(self.on_process_ims_error)
        worker.signals.finished.connect(progress_dialog.accept)

        self.live_update_status.emit(False)
        try:
            self.thread_pool.start(worker)
            progress_dialog.exec()
        finally:
            loaded = self._processing_succeeded
            self.progress_text.disconnect(progress_dialog.setLabelText)
            self.progress_dialog = None
            self._worker = None
            progress_dialog.messages_widget.release_output()
            progress_dialog.ui.deleteLater()
            progress_dialog.deleteLater()
            if not loaded:
                self.transformed_images = was_transformed
                self.live_update_status.emit(self.update_status)

        return loaded

    def _check_aggregation_cancelled(self) -> None:
        # The aggregation threads run outside the AsyncWorker thread.
        if self._worker is not None and self._worker.cancelled:
            raise AsyncWorkerCancelled

    def set_state(
        self,
        state: dict[str, Any] | None = None,
    ) -> None:
        if state is None:
            self.state = HexrdConfig().load_panel_state
        else:
            self.state = state
        self.state_updated.emit()

    def process_ims(
        self,
        postprocess: bool,
        update_progress: Callable[[int], None],
    ) -> _ProcessedImages:
        check_cancelled()
        self.update_progress = update_progress
        self.update_progress(0)

        # Keep the displayed images and detector geometry intact until success.
        ims_dict = HexrdConfig().imageseries_dict.copy()
        hdf5_path = None
        if not postprocess:
            # Open selected images as imageseries
            self.parent_dir = HexrdConfig().images_dir
            det_names = HexrdConfig().detector_names

            options = {
                'empty-frames': self.data.get('empty_frames', 0),
                'max-file-frames': self.data.get('max_file_frames', 0),
                'max-total-frames': self.data.get('max_total_frames', 0),
            }

            if len(self.files[0]) > 1:
                for i, det in enumerate(det_names):
                    check_cancelled()
                    dirs = os.path.dirname(self.files[i][0])
                    ims = ImageFileManager().open_directory(
                        dirs, self.files[i], options
                    )
                    ims_dict[det] = ims
            else:
                file_manager = ImageFileManager()
                ims_dict = file_manager.open_images(det_names, self.files, options)
                if file_manager.remember:
                    hdf5_path = file_manager.path

        check_cancelled()
        self.setup_progress_variables(len(ims_dict))

        detector_shapes = self.apply_operations(ims_dict)
        unaggregated = None
        if self.data:
            self.add_omega_metadata(ims_dict)
            if self.state.get('agg'):
                unaggregated = ims_dict.copy()
                self.display_aggregation(ims_dict)

        check_cancelled()
        self.update_progress(100)
        return _ProcessedImages(ims_dict, detector_shapes, unaggregated, hdf5_path)

    def _commit_processed_images(self, result: _ProcessedImages) -> None:
        # Cancel can arrive while the worker's result is queued.
        if self._worker is None or self._worker.cancelled:
            return
        assert self.progress_dialog is not None
        self.progress_dialog.cancel_visible = False

        config = HexrdConfig()
        config.imageseries_dict.clear()
        config.imageseries_dict.update(result.images)
        config.unaggregated_images = result.unaggregated
        if self._reset_frame_index or result.unaggregated is not None:
            config.current_imageseries_idx = 0
        if result.hdf5_path is not None:
            config.hdf5_path = result.hdf5_path
        for key, (rows, columns) in result.detector_shapes.items():
            pixels = config.config['instrument']['detectors'][key]['pixels']
            pixels['rows'] = rows
            pixels['columns'] = columns

        self._processing_succeeded = True
        self.images_transformed.emit()
        self.finish_processing_ims()

    def finish_processing_ims(self) -> None:
        # Display processed images on completion
        self.new_images_loaded.emit()
        self.enable_transforms.emit()
        self.live_update_status.emit(self.update_status)
        if not self.update_status:
            self.update_needed.emit()
        if self.transformed_images:
            HexrdConfig().deep_rerender_needed.emit()

    def on_process_ims_error(self, error: tuple) -> None:
        if self._worker is not None and self._worker.cancelled:
            return
        if self.progress_dialog is not None:
            self.progress_dialog.cancel_visible = False
        exctype, value, tb = error
        msg = f'Failed to process imageseries.\n\n{value}'
        QMessageBox.critical(None, 'Error', msg)
        HexrdConfig().logger.critical(tb)

    def get_dark_aggr_op(self, ims: Any, idx: int) -> tuple:
        """
        Returns a tuple of the form (function, frames), where func is the
        function to be applied and frames is the number of frames to aggregate.
        """

        i = self.data['idx'] if 'idx' in self.data else idx
        dark_idx = self.state['dark'][i]
        if dark_idx == UI_DARK_INDEX_FILE:
            ims = ImageFileManager().open_file(self.state['dark_files'][idx])

        # Create or load the dark image if selected
        frames = len(ims)
        if dark_idx != UI_DARK_INDEX_FILE and frames > 120:
            frames = 120

        if dark_idx == UI_DARK_INDEX_MEDIAN:
            f = imageseries.stats.median_iter
        elif dark_idx == UI_DARK_INDEX_EMPTY_FRAMES:
            f = imageseries.stats.average_iter
            frames = self.empty_frames
        elif dark_idx == UI_DARK_INDEX_AVERAGE:
            f = imageseries.stats.average_iter
        elif dark_idx == UI_DARK_INDEX_MAXIMUM:
            f = imageseries.stats.max_iter
        else:
            f = imageseries.stats.median_iter

        return (f, frames, ims)

    def get_dark_aggr_ops(self, ims_dict: dict) -> dict:
        """
        Returns a dict of tuples of the form (function, frames), where func is the
        function to be applied and frames is the number of frames to aggregate.
        The key is the detector name.
        """
        ops = {}
        for i, key in enumerate(ims_dict.keys()):
            check_cancelled()
            if self.data:
                idx = self.data['idx'] if 'idx' in self.data else i
                if self.state['dark'][idx] != UI_DARK_INDEX_NONE:
                    if (
                        self.state['dark'][idx] == UI_DARK_INDEX_EMPTY_FRAMES
                        and self.empty_frames == 0
                    ):
                        msg = (
                            'ERROR: \n No empty frames set. '
                            + 'No dark subtracion will be performed.'
                        )
                        QMessageBox.warning(None, 'HEXRD', msg)
                    else:
                        op = self.get_dark_aggr_op(ims_dict[key], i)
                        ops[key] = op

        return ops

    def apply_operations(self, ims_dict: dict) -> dict[str, tuple[int, int]]:
        # First perform dark aggregation if we need to
        dark_aggr_ops = {}
        if 'dark' in self.state:
            dark_aggr_ops = self.get_dark_aggr_ops(ims_dict)

        # Now run the dark aggregation
        dark_images = {}
        if dark_aggr_ops:
            self.update_progress_text('Aggregating dark images...')
            dark_images = self.aggregate_dark_multithread(dark_aggr_ops, len(ims_dict))

        # Apply the operations to the imageseries
        detector_shapes = {}
        for idx, key in enumerate(ims_dict.keys()):
            check_cancelled()
            ops: list[Any] = []

            # Apply dark subtraction
            if key in dark_images:
                self.get_dark_op(ops, dark_images[key])

            if 'trans' in self.state:
                self.get_flip_op(ops, idx)

            if 'rect' in self.state:
                # Apply the rectangle op *last*, if we have one
                # For dexelas, we need to apply flip operations on the whole
                # images, and then extract the subpanels.
                ops.append(('rectangle', self.state['rect'][key]))

            frames = self.get_range(ims_dict[key])
            if self.state.get('frames_reversed', False):
                frames = frames[::-1]
            ims_dict[key] = imageseries.process.ProcessedImageSeries(
                ims_dict[key], ops, frame_list=frames
            )

            detector_shapes[key] = ims_dict[key].shape

        return detector_shapes

    def display_aggregation(self, ims_dict: dict) -> None:
        check_cancelled()
        self.update_progress_text('Aggregating images...')

        if self.state['agg'] == UI_AGG_INDEX_MAXIMUM:
            agg_func = imageseries.stats.max_iter
        elif self.state['agg'] == UI_AGG_INDEX_MEDIAN:
            agg_func = imageseries.stats.median_iter
        elif self.state['agg'] == UI_AGG_INDEX_SUM:
            agg_func = imageseries.stats.sum_iter
        else:
            agg_func = imageseries.stats.average_iter

        f = functools.partial(self.aggregate_images, agg_func=agg_func)

        for key, aggr_img in zip(
            ims_dict.keys(), self.aggregate_images_multithread(f, ims_dict)
        ):
            check_cancelled()
            ims_dict[key] = ImageFileManager().open_file(aggr_img)

    def add_omega_metadata(self, ims_dict: dict, data: Any = None) -> None:
        # Add on the omega metadata if there is any
        data = self.data if data is None else data
        files = self.data['yml_files'] if 'yml_files' in self.data else self.files
        for key, ims in ims_dict.items():
            check_cancelled()
            # Only override existing omega metadata if the user has explicitly
            # requested it
            if not len(ims.metadata.get('omega', [])) or data.get(
                'override_omegas', False
            ):
                nframes = data.get('nframes', 0)
                # If number of frames is 0 we assume that no value was provided
                # and we should infer that we are using all frames
                nframes = nframes if nframes > 0 else len(ims)
                omw = imageseries.omega.OmegaWedges(nframes)
                if 'wedges' in data:
                    for wedge in data['wedges']:
                        start, stop, nsteps = wedge
                        omw.addwedge(start, stop, nsteps)
                else:
                    for i in range(len(files[0])):
                        nsteps = data['nsteps'][i]
                        start = data['omega_min'][i]
                        stop = data['omega_max'][i]
                        omw.addwedge(start, stop, nsteps)
                ims_dict[key].metadata['omega'] = omw.omegas
            ims_dict[key] = OmegaImageSeries(ims_dict[key])

    def get_range(self, ims: Any) -> list:
        start = 0
        nsteps = sum(self.data.get('nsteps', [len(ims)]))
        if len(ims) != nsteps:
            # In the case of hdf5 and npz files we need to handle empty
            # frames via the ProcessedImageSeries 'frame_list' arg to slice
            # the frame list
            start = self.data.get('empty_frames', 0)

        # np.arange() would produce a list of np.uint32, which can overflow.
        # Convert to a list of python integers, which cannot overflow.
        return np.arange(start, len(ims)).tolist()

    def get_flip_op(self, oplist: list, idx: int) -> None:
        if self.data:
            idx = self.data.get('idx', idx)
        # Change the image orientation
        if self.state['trans'][idx] == UI_TRANS_INDEX_NONE:
            return

        self.transformed_images = True
        if self.state['trans'][idx] == UI_TRANS_INDEX_FLIP_VERTICALLY:
            key = 'v'
        elif self.state['trans'][idx] == UI_TRANS_INDEX_FLIP_HORIZONTALLY:
            key = 'h'
        elif self.state['trans'][idx] == UI_TRANS_INDEX_TRANSPOSE:
            key = 't'
        elif self.state['trans'][idx] == UI_TRANS_INDEX_ROTATE_90:
            key = 'r90'
        elif self.state['trans'][idx] == UI_TRANS_INDEX_ROTATE_180:
            key = 'r180'
        else:
            key = 'r270'

        oplist.append(('flip', key))

    def get_dark_op(self, oplist: list, dark: Any) -> None:
        oplist.append(('dark', dark))

    def setup_progress_variables(self, num_ims: int) -> None:
        self.current_progress_step = 0

        progress_macro_steps = 0
        for idx in range(num_ims):
            if self.data and 'idx' in self.data:
                idx = self.data['idx']

            if 'dark' in self.state and self.state['dark'][idx] != UI_DARK_INDEX_NONE:
                progress_macro_steps += 1

        if 'agg' in self.state and self.state['agg']:
            progress_macro_steps += num_ims

        self.progress_macro_steps = progress_macro_steps

    def update_progress_text(self, text: str) -> None:
        self.progress_text.emit(text)

    def calculate_nchunk(self, num_ims: int, frames: int) -> int:
        """
        Calculate the number of chunks

         :param num_ims: The number of image series.
         :param frames: The number of frames being processed.
        """
        step = int(frames * num_ims / 100)
        step = step if step > 2 else 2
        nchunk = int(frames / step)
        if nchunk > frames or nchunk < 1:
            # One last sanity check
            nchunk = frames

        return nchunk

    def aggregate_images(
        self,
        key: str,
        ims: Any,
        agg_func: Callable[..., np.ndarray],
        progress_dict: dict,
    ) -> list:
        frames = len(ims)
        num_ims = len(progress_dict)
        nchunk = self.calculate_nchunk(num_ims, frames)

        frames_to_read = _CancellableFrames(ims, self._check_aggregation_cancelled)
        for i, img in enumerate(agg_func(frames_to_read, nchunk)):
            self._check_aggregation_cancelled()
            progress_dict[key] = (i + 1) / nchunk

        return [img]

    def wait_with_progress(self, futures: list[Future], progress_dict: dict) -> None:
        """
        Wait for futures to be resolved and update progress using the progress
        dict.
        """
        while not all(f.done() for f in futures):
            if self._worker is not None and self._worker.cancelled:
                for future in futures:
                    future.cancel()
                raise AsyncWorkerCancelled
            total = self.current_progress_step + sum(progress_dict.values())
            self.update_progress(int(100 * total / self.progress_macro_steps))
            time.sleep(0.1)
        self.current_progress_step += len(futures)

    def aggregate_images_multithread(
        self,
        f: Callable[..., Any],
        ims_dict: dict,
    ) -> list:
        """
        Use ThreadPoolExecutor to aggregate images

        :param f: The aggregation function
        :param ims_dict: The imageseries to aggregate
        """
        max_workers = HexrdConfig().max_cpus

        futures = []
        progress_dict = {key: 0.0 for key in ims_dict.keys()}
        with ThreadPoolExecutor(max_workers=max_workers) as tp:
            for key, ims in ims_dict.items():
                futures.append(tp.submit(f, key, ims, progress_dict=progress_dict))

            self.wait_with_progress(futures, progress_dict)

        return [f.result() for f in futures]

    def aggregate_dark(
        self,
        key: str,
        func: Callable[..., np.ndarray],
        ims: Any,
        frames: int,
        progress_dict: dict,
        num_ims: int,
    ) -> tuple:
        """
        Generate aggregated dark image.

        :param key: The detector
        :param func: The aggregation function
        :param ims: The imageseries
        :param frames: The number of frames to use
        :param progress_dict: Dict for progress reporting
        :param num_ims: Total number of detector image series
        """
        nchunk = self.calculate_nchunk(num_ims, frames)

        frames_to_read = _CancellableFrames(ims, self._check_aggregation_cancelled)
        for i, darkimg in enumerate(func(frames_to_read, nchunk, nframes=frames)):
            self._check_aggregation_cancelled()
            progress_dict[key] = (i + 1) / nchunk

        return (key, darkimg)

    def aggregate_dark_multithread(self, aggr_op_dict: dict, num_ims: int) -> dict:
        """
        Use ThreadPoolExecutor to dark aggregation. Returns a dict mapping the
        detector name to dark image.

        :param aggr_op_dict: A dict mapping the detector name to a
                            tuple of the form (func, frames, ims),
                            where func is the function to use to do
                            the aggregation, frames is number of
                            images to aggregate, and ims is the
                            image series to perform the aggregation
                            on.
        """
        max_workers = HexrdConfig().max_cpus

        futures = []
        progress_dict = {key: 0.0 for key in aggr_op_dict.keys()}
        with ThreadPoolExecutor(max_workers=max_workers) as tp:
            for key, (op, frames, ims) in aggr_op_dict.items():
                futures.append(
                    tp.submit(
                        self.aggregate_dark,
                        key,
                        op,
                        ims,
                        frames,
                        progress_dict,
                        num_ims,
                    )
                )

            self.wait_with_progress(futures, progress_dict)

        return {f.result()[0]: f.result()[1] for f in futures}
