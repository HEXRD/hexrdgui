from __future__ import annotations

import copy
import math
import logging
import sys
from typing import TYPE_CHECKING

from PySide6.QtCore import QThreadPool, QTimer, Signal, Qt
from PySide6.QtWidgets import QFileDialog, QMessageBox, QProgressDialog, QWidget

from matplotlib.axes import Axes
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg as FigureCanvas
from matplotlib.figure import Figure
from matplotlib.lines import Line2D
from matplotlib.colors import to_rgba
from matplotlib.patches import Circle, Polygon
from matplotlib.ticker import AutoLocator, AutoMinorLocator, Formatter, FuncFormatter

import matplotlib as mpl
import matplotlib.pyplot as plt
import matplotlib.transforms as tx

import numpy as np
from skimage import measure

from hexrd import distortion as distortion_pkg
from hexrd.projections.polar import num_valid_azimuthal_pixels

from hexrdgui import utils
from hexrdgui.async_worker import AsyncWorker
from hexrdgui.blit_manager import BlitManager
from hexrdgui.interactive_canvas import InteractiveCanvasMixin
from hexrdgui.calibration.cartesian_plot import cartesian_viewer
from hexrdgui.calibration.polar_plot import polar_viewer
from hexrdgui.calibration.raw_iviewer import raw_iviewer
from hexrdgui.calibration.stereo_plot import stereo_viewer
from hexrdgui.constants import OverlayType, PolarXAxisType, ViewType
from hexrdgui.create_hedm_instrument import create_view_hedm_instrument
from hexrdgui.hexrd_config import HexrdConfig
from hexrdgui.masking.constants import MaskType
from hexrdgui.masking.create_polar_mask import create_polar_line_data_from_raw
from hexrdgui.masking.mask_manager import MaskManager
from hexrdgui.scaling import create_scaling_function
from hexrdgui.snip_viewer_dialog import SnipViewerDialog
from hexrdgui.utils.array import split_array
from hexrdgui.utils.conversions import (
    angles_to_stereo,
    cart_to_angles,
    cart_to_pixels,
    q_to_tth,
    tth_to_q,
)
from hexrdgui.utils.matplotlib import remove_artist
from hexrdgui.utils.tth_distortion import apply_tth_distortion_if_needed
from hexrdgui.waterfall_plot import WaterfallPlotDialog
from collections.abc import Callable
from typing import Any, Sequence, cast

if TYPE_CHECKING:
    from matplotlib.collections import PathCollection

    from hexrd.instrument import Detector

    from hexrdgui.calibration.cartesian_plot import (
        InstrumentViewer as CartesianViewer,
    )
    from hexrdgui.calibration.polar_plot import (
        InstrumentViewer as PolarViewer,
    )
    from hexrdgui.calibration.raw_iviewer import (
        InstrumentViewer as RawViewer,
    )
    from hexrdgui.calibration.stereo_plot import (
        InstrumentViewer as StereoViewer,
    )
    from hexrdgui.overlays.overlay import Overlay
    from hexrdgui.overlays.powder_overlay import PowderOverlay
    from hexrdgui.polar_distortion_object import PolarDistortionObject

    IViewer = RawViewer | PolarViewer | CartesianViewer | StereoViewer

# Increase these font sizes (compared to the global font) by the specified
# amounts.
FONTSIZE_LABEL_INCREASE = 4
FONTSIZE_TICKS_INCREASE = 4

# Draw the azimuthal overlays above the azimuthal lineout lines (which use
# matplotlib's default zorder), so that they are easier to see.
AZIMUTHAL_OVERLAY_ZORDER = 5


class ImageCanvas(InteractiveCanvasMixin, FigureCanvas):
    cmap_modified = Signal()
    norm_modified = Signal()
    transform_modified = Signal()

    _update_waterfall_plot_progress = Signal()

    def __init__(
        self,
        parent: QWidget | None = None,
        image_names: Sequence[str] | None = None,
    ) -> None:
        self.figure = Figure(tight_layout=True)
        super().__init__(self.figure)

        self.raw_axes: dict[str, Axes] = {}  # only used for raw currently
        self.axes_images: list[Any] = []
        self.cached_detector_borders: list[Line2D] = []
        self.saturation_texts: list[Any] = []
        self.cmap: str | mpl.colors.Colormap = HexrdConfig().default_cmap
        self.norm: mpl.colors.Normalize | None = None
        self.iviewer: IViewer | None = None
        self.azimuthal_integral_axis: Axes | None = None
        self.azimuthal_line_artist: Line2D | None = None
        self.wppf_plot: PathCollection | None = None
        self.wppf_background_plot: Line2D | None = None
        self.wppf_amorphous_plot: Line2D | None = None
        self.wppf_tds_plot: Line2D | None = None
        self.wppf_incoherent_plot: Line2D | None = None
        self.wppf_difference_plot: Line2D | None = None
        self.wppf_difference_axis: Axes | None = None
        self.auto_picked_data_artists: list[Any] = []
        self.beam_marker_artists: list[Any] = []
        self._scaling_name: str = 'none'
        self._last_stereo_size = None
        self.stereo_border_artists: list[Any] = []
        self.azimuthal_overlay_artists: list[Any] = []
        self.blit_manager = BlitManager(self)
        self.display_images_dict: dict[str, np.ndarray] = {}
        self.raw_view_images_dict: dict[str, np.ndarray] = {}
        self._mask_boundary_artists: list[Any] = []
        self._latest_compute_view_worker: AsyncWorker | None = None
        self._create_waterfall_progress: QProgressDialog | None = None
        self._waterfall_plot_dialog: WaterfallPlotDialog | None = None

        # Track the current mode so that we can more lazily clear on change.
        self.mode: str | None = None

        # Track the pixel size
        self.cartesian_res_config = HexrdConfig().config['image']['cartesian'].copy()
        self.polar_res_config = HexrdConfig().config['image']['polar'].copy()

        if image_names is not None:
            self.load_images(image_names)

        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)

        self._init_interactive()
        self.setup_connections()

    def setup_connections(self) -> None:
        HexrdConfig().overlay_config_changed.connect(self.update_overlays)
        HexrdConfig().show_saturation_level_changed.connect(self.show_saturation)
        HexrdConfig().show_stereo_border_changed.connect(self.draw_stereo_border)
        HexrdConfig().detector_transforms_modified.connect(
            self.on_detector_transforms_modified
        )
        HexrdConfig().rerender_detector_borders.connect(self.draw_detector_borders)
        HexrdConfig().rerender_wppf.connect(self.draw_wppf)
        HexrdConfig().force_rerender_polar.connect(self.force_rerender_polar)
        HexrdConfig().rerender_auto_picked_data.connect(self.draw_auto_picked_data)
        HexrdConfig().beam_vector_changed.connect(self.beam_vector_changed)
        HexrdConfig().beam_energy_correction_changed.connect(
            self.beam_energy_correction_changed
        )
        HexrdConfig().beam_marker_modified.connect(self.update_beam_marker)
        HexrdConfig().oscillation_stage_changed.connect(self.oscillation_stage_changed)
        MaskManager().polar_masks_changed.connect(self.polar_masks_changed)
        # Update mask highlights without re-running expensive mask logic
        MaskManager().mask_highlights_changed.connect(self.mask_highlights_changed)
        HexrdConfig().overlay_renamed.connect(self.overlay_renamed)
        HexrdConfig().azimuthal_options_modified.connect(
            self.update_azimuthal_integral_plot
        )
        HexrdConfig().azimuthal_plot_save_requested.connect(self.save_azimuthal_plot)
        HexrdConfig().polar_x_axis_type_changed.connect(
            self.on_polar_x_axis_type_changed
        )
        HexrdConfig().beam_energy_modified.connect(self.on_beam_energy_modified)
        HexrdConfig().panel_distortion_modified.connect(
            self.on_panel_distortion_changed
        )
        HexrdConfig().azimuthal_lineout_detectors_modified.connect(
            self.on_azimuthal_lineout_detectors_modified
        )

        # This *must* be a queued connection, because Mac requires the
        # progress to be updated on the GUI thread. Otherwise, it will
        # crash the application on Mac.
        self._update_waterfall_plot_progress.connect(
            self._update_waterfall_plot_progress_slot,
            Qt.ConnectionType.QueuedConnection,
        )

    @property
    def thread_pool(self) -> QThreadPool:
        return QThreadPool.globalInstance()

    @property
    def fontsize_label(self) -> int:
        return HexrdConfig().font_size + FONTSIZE_LABEL_INCREASE

    @property
    def fontsize_label_polar_y(self) -> int:
        # Reduce label fontsize by 2 if we are in polar and have
        # at least 5 gridspec rows.
        addend = 0
        if self.mode == ViewType.polar and self.num_polar_gridpsec_rows > 4:
            addend = -2

        return HexrdConfig().font_size + FONTSIZE_LABEL_INCREASE + addend

    @property
    def fontsize_ticks(self) -> int:
        return HexrdConfig().font_size + FONTSIZE_TICKS_INCREASE

    @property
    def label_kwargs(self) -> dict:
        return {
            'fontsize': self.fontsize_label,
            'family': 'serif',
        }

    @property
    def label_kwargs_polar_y(self) -> dict:
        return {
            'fontsize': self.fontsize_label_polar_y,
            'family': 'serif',
        }

    @property
    def major_tick_kwargs(self) -> dict:
        return {
            'left': True,
            'right': True,
            'bottom': True,
            'top': True,
            'which': 'major',
            'length': 10,
            'labelfontfamily': 'serif',
            'labelsize': self.fontsize_ticks,
        }

    @property
    def minor_tick_kwargs(self) -> dict:
        return {
            **self.major_tick_kwargs,
            'which': 'minor',
            'length': 2,
        }

    def __del__(self) -> None:
        # This is so that the figure can be cleaned up
        plt.close(self.figure)

    def clear(self) -> None:
        self._invalidate_interaction_cache()
        self.iviewer = None
        self.mode = None
        self.display_images_dict = {}
        self.raw_view_images_dict = {}
        self.clear_figure()

    def clear_figure(self) -> None:
        self._invalidate_interaction_cache()
        self.remove_all_overlay_artists()
        self.figure.clear()
        self.raw_axes.clear()
        self.axes_images.clear()
        self.clear_azimuthal_integral_axis()
        self.mode = None

    def clear_azimuthal_integral_axis(self) -> None:
        self.clear_wppf_plot()
        self.azimuthal_integral_axis = None
        self.azimuthal_line_artist = None
        self.clear_azimuthal_overlay_artists()
        HexrdConfig().last_unscaled_azimuthal_integral_data = None

    def clear_wppf_plot(self) -> None:
        if self.wppf_plot:
            remove_artist(self.wppf_plot)
            self.wppf_plot = None

        if self.wppf_background_plot:
            remove_artist(self.wppf_background_plot)
            self.wppf_background_plot = None

        if self.wppf_amorphous_plot:
            remove_artist(self.wppf_amorphous_plot)
            self.wppf_amorphous_plot = None

        if self.wppf_tds_plot:
            remove_artist(self.wppf_tds_plot)
            self.wppf_tds_plot = None

        if self.wppf_incoherent_plot:
            remove_artist(self.wppf_incoherent_plot)
            self.wppf_incoherent_plot = None

        if self.wppf_difference_plot:
            remove_artist(self.wppf_difference_plot)
            self.wppf_difference_plot = None

    def clear_auto_picked_data_artists(self) -> None:
        while self.auto_picked_data_artists:
            remove_artist(self.auto_picked_data_artists.pop(0))

    def load_images(
        self,
        image_names: Sequence[str],
        *,
        _tab_cache: dict[str, Any] | None = None,
    ) -> None:
        HexrdConfig().emit_update_status_bar('Loading image view...')

        if self.mode != ViewType.raw or len(image_names) != len(self.axes_images):
            # Either we weren't in image mode before, we have a different
            # number of images, or there are masks to apply. Clear and re-draw.
            self.clear()
            self.mode = ViewType.raw

            # This will be used for drawing the rings
            if _tab_cache is not None:
                self.iviewer = _tab_cache['iviewer']
            else:
                self.iviewer = raw_iviewer()

            if _tab_cache is not None:
                images_dict = _tab_cache['display_images']
            else:
                images_dict = self.create_raw_view_images(image_names)

            cols = 1
            if len(image_names) > 1:
                cols = 2

            rows = math.ceil(len(image_names) / cols)

            for i, name in enumerate(image_names):
                img = images_dict[name]
                axis = self.figure.add_subplot(rows, cols, i + 1)
                axis.set_title(name)
                kwargs = {
                    'X': img,
                    'cmap': self.cmap,
                    'norm': self.norm,
                    'interpolation': 'none',
                }
                self.axes_images.append(axis.imshow(**kwargs))
                axis.autoscale(False)
                self.raw_axes[name] = axis

            self.figure.tight_layout()
        else:
            if _tab_cache is not None:
                images_dict = _tab_cache['display_images']
            else:
                images_dict = self.create_raw_view_images(image_names)
            for i, name in enumerate(image_names):
                img = images_dict[name]
                self.axes_images[i].set_data(img)

        self.display_images_dict = images_dict

        assert self.iviewer is not None
        if _tab_cache is not None:
            computed_images_dict = _tab_cache['computed_images']
        elif MaskManager().contains_border_only_masks:
            # Create a computed version for the images dict
            computed_images_dict = self.scaled_image_dict
            if HexrdConfig().stitch_raw_roi_images:
                iviewer = cast('RawViewer', self.iviewer)
                computed_images_dict = iviewer.raw_images_to_stitched(
                    image_names, computed_images_dict
                )
        else:
            # The computed image is the same as the display image.
            # Save some computation time for faster rendering.
            computed_images_dict = images_dict

        self.raw_view_images_dict = computed_images_dict
        self.clear_mask_boundaries()
        self.clear_mask_highlights()
        for name, axis in self.raw_axes.items():
            self.draw_mask_boundaries(axis, name)
            self.highlight_masks(axis, name)

        # This will call self.draw_idle()
        self.show_saturation()

        self.update_beam_marker()
        self.update_auto_picked_data()
        self.update_overlays(skip_data_update=_tab_cache is not None)

        if _tab_cache is None:
            # This always emits the full images dict, even if we are in
            # tabbed mode and this canvas is only displaying one of the
            # images from the dict.
            HexrdConfig().image_view_loaded.emit(images_dict)

        msg = 'Image view loaded!'
        HexrdConfig().emit_update_status_bar(msg)

    def create_raw_view_images(self, image_names: Sequence[str]) -> dict:
        images_dict = self.scaled_display_image_dict
        if HexrdConfig().stitch_raw_roi_images:
            # The image_names is actually a list of group names
            assert self.iviewer is not None
            iviewer = cast('RawViewer', self.iviewer)
            images_dict = iviewer.raw_images_to_stitched(image_names, images_dict)

            # We also apply the scaling manually here
            scaling = create_scaling_function(self._scaling_name, self.unmasked_min)
            for k, img in images_dict.items():
                images_dict[k] = scaling(img)

        return images_dict

    def create_image_dict(self, display: bool = False) -> dict:
        # Returns a dict of the unscaled computation images
        if self.mode == ViewType.raw:
            return HexrdConfig().create_masked_images_dict(
                fill_value=np.nan,  # type: ignore[arg-type]
                display=display,
            )
        else:
            # Masks are already applied...
            assert self.iviewer is not None
            iviewer = cast('PolarViewer | CartesianViewer | StereoViewer', self.iviewer)
            img = iviewer.display_img if display else iviewer.img
            return {'img': img}

    @property
    def unscaled_image_dict(self) -> dict:
        return self.create_image_dict(display=False)

    @property
    def unscaled_display_image_dict(self) -> dict:
        return self.create_image_dict(display=True)

    @property
    def unscaled_images(self) -> list:
        # Returns a list of the unscaled computation images
        return list(self.unscaled_image_dict.values())

    @property
    def unscaled_display_images(self) -> list:
        # Returns a list of the unscaled display images
        return list(self.unscaled_display_image_dict.values())

    def create_scaled_image_dict(self, display: bool = False) -> dict:
        if display:
            unscaled = self.unscaled_display_image_dict
        else:
            unscaled = self.unscaled_image_dict
        return {k: self.transform(v) for k, v in unscaled.items()}

    @property
    def scaled_image_dict(self) -> dict:
        # Returns a dict of the scaled computation images
        return self.create_scaled_image_dict(display=False)

    @property
    def scaled_display_image_dict(self) -> dict:
        # Returns a dict of the scaled display images
        return self.create_scaled_image_dict(display=True)

    @property
    def scaled_images(self) -> list:
        return list(self.scaled_image_dict.values())

    @property
    def scaled_display_images(self) -> list:
        return list(self.scaled_display_image_dict.values())

    @property
    def image_ready(self) -> bool:
        return self.iviewer is not None

    @property
    def blit_artists(self) -> dict:
        return self.blit_manager.artists

    @property
    def overlay_artists(self) -> dict:
        return self.blit_artists.setdefault('overlays', {})

    @property
    def mask_highlight_artists(self) -> dict:
        return self.blit_artists.setdefault('mask_highlights', {})

    def remove_all_overlay_artists(self) -> None:
        self.blit_manager.remove_artists('overlays')
        self.blit_manager.artists['overlays'] = {}

    def remove_overlay_artists(self, key: str) -> None:
        self.blit_manager.remove_artists('overlays', key)

    def prune_overlay_artists(self) -> None:
        # Remove overlay artists that no longer have an overlay associated
        # with them
        overlay_names = [x.name for x in HexrdConfig().overlays]
        for key in list(self.overlay_artists):
            if key not in overlay_names:
                self.remove_overlay_artists(key)

    def overlay_renamed(self, old_name: str, new_name: str) -> None:
        if old_name in self.overlay_artists:
            self.overlay_artists[new_name] = self.overlay_artists[old_name]
            self.overlay_artists.pop(old_name)

    def overlay_axes_data(self, overlay: Overlay) -> list:
        # Return the axes and data for drawing the overlay
        if not overlay.data:
            return []

        if self.mode == ViewType.raw:
            assert self.iviewer is not None
            iviewer = cast('RawViewer', self.iviewer)
            data = iviewer.create_overlay_data(overlay)

            # If it's raw, there is data for each axis.
            # The title of each axis should match the detector key.
            # Add a safety check to ensure everything is synced up.
            if not all(x in data for x in self.raw_axes):
                return []

            return [(self.raw_axes[x], x, data[x]) for x in self.raw_axes]

        # If it is anything else, there is only one axis
        # Use the same axis for all of the data
        return [(self.axis, k, v) for k, v in overlay.data.items()]

    def overlay_draw_func(self, type: OverlayType) -> Callable:
        overlay_funcs = {
            OverlayType.powder: self.draw_powder_overlay,
            OverlayType.laue: self.draw_laue_overlay,
            OverlayType.rotation_series: self.draw_rotation_series_overlay,
            OverlayType.const_chi: self.draw_const_chi_overlay,
        }

        if type not in overlay_funcs:
            raise Exception(f'Unknown overlay type: {type}')

        return overlay_funcs[type]

    def draw_overlay(self, overlay: Overlay) -> None:
        if not overlay.visible:
            return

        if overlay.name in self.overlay_artists:
            # It's already present. Skip it.
            return

        type = overlay.type
        style = overlay.style
        highlight_style = overlay.highlight_style
        for axis, det_key, data in self.overlay_axes_data(overlay):
            highlights = [x[2] for x in overlay.highlights if x[0] == det_key]
            kwargs = {
                'artist_key': overlay.name,
                'det_key': det_key,
                'axis': axis,
                'data': data,
                'style': style,
                'highlight_indices': highlights,
                'highlight_style': highlight_style,
            }
            self.overlay_draw_func(type)(**kwargs)

        if self.mode == ViewType.polar and overlay.type == OverlayType.powder:
            self.draw_azimuthal_powder_lines(cast('PowderOverlay', overlay))

    def draw_powder_overlay(
        self,
        artist_key: str,
        det_key: str,
        axis: Axes,
        data: dict,
        style: dict,
        highlight_indices: list,
        highlight_style: dict,
    ) -> None:
        rings = data['rings']
        ranges = data['rbnds']
        rbnd_indices = data['rbnd_indices']
        ring_idx_map = data['ring_idx_map']

        data_style = style['data']
        ranges_style = style['ranges']

        merged_ranges_style = copy.deepcopy(ranges_style)
        merged_ranges_style['c'] = 'r'

        overlay_artists = self.overlay_artists.setdefault(artist_key, {})
        artists = overlay_artists.setdefault(det_key, {})

        def split(data: list) -> tuple[list, list]:
            if not highlight_indices or len(data) == 0:
                return [], data

            return split_array(data, highlight_indices)

        h_rings, rings = split(rings)

        # Find merged ranges and highlighted ranges
        # Some ranges will be both "merged" and "highlighted"
        merged_ranges = []
        h_ranges = []
        reg_ranges = []

        highlight_indices_mapped = [ring_idx_map[i] for i in highlight_indices]

        found = False
        for i, ind in enumerate(rbnd_indices):
            if len(ind) > 1:
                merged_ranges.append(ranges[i])
                found = True

            if highlight_indices and any(x in highlight_indices_mapped for x in ind):
                h_ranges.append(ranges[i])
                found = True

            if not found:
                # Not highlighted or merged
                reg_ranges.append(ranges[i])

            found = False

        def plot(data: list, key: str, kwargs: dict) -> None:
            # This logic was repeated
            if len(data) != 0:
                (artists[key],) = axis.plot(*np.vstack(data).T, animated=True, **kwargs)

        plot(rings, 'rings', data_style)
        plot(h_rings, 'h_rings', highlight_style['data'])

        plot(reg_ranges, 'ranges', ranges_style)
        plot(merged_ranges, 'merged_ranges', merged_ranges_style)
        # Highlighting goes after merged ranges to get precedence
        plot(h_ranges, 'h_ranges', highlight_style['ranges'])

    def draw_azimuthal_powder_lines(self, overlay: PowderOverlay) -> None:
        if (
            HexrdConfig().has_multi_xrs
            and overlay.xray_source is not None
            and HexrdConfig().active_beam_name != overlay.xray_source
        ):
            # This overlay's x-ray source does not match the active one.
            # Skip it.
            return

        az_axis = self.azimuthal_integral_axis
        if az_axis is None or not overlay.hkl_means:
            # Can't draw
            return

        style = overlay.style
        data_style = style['data']
        ranges_style = style['ranges']

        merged_ranges_style = copy.deepcopy(ranges_style)
        merged_ranges_style['c'] = 'r'

        overlay_artists = self.overlay_artists.setdefault(overlay.name, {})
        artists = overlay_artists.setdefault('__lineout', {})

        trans = tx.blended_transform_factory(az_axis.transData, az_axis.transAxes)

        rings = []
        ranges = []
        merged_ranges = []
        for data in overlay.hkl_means.values():
            rings.append(data['rings'])
            if 'rbnds' in data:
                joined = [data['rbnds']['lower'], data['rbnds']['upper']]
                if data['rbnds']['merged']:
                    merged_ranges.extend(joined)
                else:
                    ranges.extend(joined)

        def az_plot(data: list, key: str, kwargs: dict) -> None:
            if len(data) == 0:
                return

            xmeans = np.asarray(data)

            x = np.repeat(xmeans, 3)
            y = np.tile([0, 1, np.nan], len(xmeans))

            (artists[key],) = az_axis.plot(
                x, y, transform=trans, animated=True, **kwargs
            )

        az_plot(rings, 'rings', data_style)
        az_plot(ranges, 'ranges', ranges_style)
        az_plot(merged_ranges, 'merged_ranges', merged_ranges_style)

    def draw_laue_overlay(
        self,
        artist_key: str,
        det_key: str,
        axis: Axes,
        data: dict,
        style: dict,
        highlight_indices: list,
        highlight_style: dict,
    ) -> None:
        spots = data['spots']
        ranges = data['ranges']
        labels = data['labels']
        label_offsets = data['label_offsets']

        data_style = style['data']
        ranges_style = style['ranges']
        label_style = style['labels']

        def split(data: list) -> tuple[list, list]:
            if not highlight_indices or len(data) == 0:
                return [], data

            return split_array(data, highlight_indices)

        h_spots, spots = split(spots)
        h_ranges, ranges = split(ranges)
        h_labels, labels = split(labels)

        overlay_artists = self.overlay_artists.setdefault(artist_key, {})
        artists = overlay_artists.setdefault(det_key, {})

        def scatter(data: list, key: str, kwargs: dict) -> None:
            # This logic was repeated
            if len(data) != 0:
                artists[key] = axis.scatter(
                    *np.asarray(data).T, animated=True, **kwargs
                )

        def plot(data: list, key: str, kwargs: dict) -> None:
            # This logic was repeated
            if len(data) != 0:
                (artists[key],) = axis.plot(*np.vstack(data).T, animated=True, **kwargs)

        # Draw spots and highlighted spots
        scatter(spots, 'spots', data_style)
        scatter(h_spots, 'h_spots', highlight_style['data'])

        # Draw ranges and highlighted ranges
        plot(ranges, 'ranges', ranges_style)
        plot(h_ranges, 'h_ranges', highlight_style['ranges'])

        # Draw labels and highlighted labels
        if len(labels) or len(h_labels):

            def plot_label(
                x: float, y: float, label: str, style: dict
            ) -> mpl.text.Text:
                kwargs = {
                    'x': x + label_offsets[0],
                    'y': y + label_offsets[1],
                    's': label,
                    'clip_on': True,
                    **style,
                }
                return axis.text(**kwargs)

            # I don't know of a way to use a single artist for all labels.
            # FIXME: figure out how to make this faster, if needed.
            artists.setdefault('labels', [])
            for label, (x, y) in zip(labels, spots):
                artists['labels'].append(plot_label(x, y, label, label_style))

            # I don't know of a way to use a single artist for all labels.
            # FIXME: figure out how to make this faster, if needed.
            artists.setdefault('h_labels', [])
            style = highlight_style['labels']
            for label, (x, y) in zip(h_labels, h_spots):
                artists['h_labels'].append(plot_label(x, y, label, style))

    def draw_rotation_series_overlay(
        self,
        artist_key: str,
        det_key: str,
        axis: Axes,
        data: dict,
        style: dict,
        highlight_indices: list,
        highlight_style: dict,
    ) -> None:
        is_aggregated = HexrdConfig().is_aggregated
        ome_range = HexrdConfig().omega_ranges
        aggregated = data['aggregated'] or is_aggregated or ome_range is None

        # Compute the indices that are in range for the current omega value
        ome_points = data['omegas']

        slicer: Any
        if aggregated:
            # This means we will keep all
            slicer = slice(None)
        else:
            assert ome_range is not None
            ome_width = data['omega_width']
            ome_mean = np.mean(ome_range)
            ome_min = ome_mean - ome_width / 2
            ome_max = ome_mean + ome_width / 2

            in_range = np.logical_and(ome_min <= ome_points, ome_points <= ome_max)
            slicer = np.where(in_range)

        data_points = data['data']
        ranges = data['ranges']

        data_style = style['data']
        ranges_style = style['ranges']

        if len(data_points) == 0:
            return

        sliced_data = data_points[slicer]
        if len(sliced_data) == 0:
            return

        overlay_artists = self.overlay_artists.setdefault(artist_key, {})
        artists = overlay_artists.setdefault(det_key, {})

        artists['data'] = axis.scatter(*sliced_data.T, animated=True, **data_style)

        sliced_ranges = np.asarray(ranges)[slicer]
        (artists['ranges'],) = axis.plot(
            *np.vstack(list(sliced_ranges)).T,
            animated=True,
            **ranges_style,
        )

    def draw_const_chi_overlay(
        self,
        artist_key: str,
        det_key: str,
        axis: Axes,
        data: dict,
        style: dict,
        highlight_indices: list,
        highlight_style: dict,
    ) -> None:
        points = data['data']
        data_style = style['data']

        overlay_artists = self.overlay_artists.setdefault(artist_key, {})
        artists = overlay_artists.setdefault(det_key, {})

        def split(data: list) -> tuple[list, list]:
            if not highlight_indices or len(data) == 0:
                return [], data

            return split_array(data, highlight_indices)

        h_points, points = split(points)

        def plot(data: list, key: str, kwargs: dict) -> None:
            # This logic was repeated
            if len(data) != 0:
                (artists[key],) = axis.plot(*np.vstack(data).T, animated=True, **kwargs)

        plot(points, 'points', data_style)
        plot(h_points, 'h_points', highlight_style['data'])

    def redraw_overlay(self, overlay: Overlay) -> None:
        # Remove the artists for this overlay
        self.remove_overlay_artists(overlay.name)

        # Redraw the overlay
        self.draw_overlay(overlay)

    def update_overlays(self, *, skip_data_update: bool = False) -> None:
        if HexrdConfig().loading_state:
            # Skip the request if we are loading state
            return

        # iviewer is required for drawing rings
        if not self.iviewer:
            return

        self.remove_all_overlay_artists()
        if not HexrdConfig().show_overlays or not HexrdConfig().overlays:
            # Avoid proceeding if possible, as updating the blit manager
            # can be time consuming.
            self.remove_all_overlay_artists()
            self.draw_idle()
            return

        # Remove any artists that:
        # 1. Are no longer in the list of overlays
        # 2. Are not visible
        # 3. Need updating
        self.prune_overlay_artists()
        for overlay in HexrdConfig().overlays:
            if overlay.update_needed or not overlay.visible:
                self.remove_overlay_artists(overlay.name)

        if not skip_data_update:
            self.iviewer.update_overlay_data()

        for overlay in HexrdConfig().overlays:
            self.draw_overlay(overlay)

        self.blit_manager.update()

    def clear_detector_borders(self) -> None:
        while self.cached_detector_borders:
            remove_artist(self.cached_detector_borders.pop(0))

        self.draw_idle()

    def draw_detector_borders(self) -> None:
        self.clear_detector_borders()

        # Need an iviewer
        if not self.iviewer:
            return

        # Make sure this is allowed by the configuration
        if not HexrdConfig().show_detector_borders:
            return

        iviewer = cast('PolarViewer | CartesianViewer | StereoViewer', self.iviewer)
        borders = iviewer.all_detector_borders
        for border in borders.values():
            # Draw each line in the border
            for line in border:
                (plot,) = self.axis.plot(*line, color='y', lw=2)
                self.cached_detector_borders.append(plot)

    def clear_stereo_border_artists(self) -> None:
        while self.stereo_border_artists:
            remove_artist(self.stereo_border_artists.pop(0))

        self.draw_idle()

    def draw_stereo_border(self) -> None:
        self.clear_stereo_border_artists()

        skip = self.mode != ViewType.stereo or not HexrdConfig().stereo_show_border
        if skip:
            return

        stereo_size = HexrdConfig().stereo_size
        radius = stereo_size / 2
        center = (stereo_size / 2, stereo_size / 2)

        circle = Circle(
            **{
                'xy': center,
                'radius': radius,
                'linewidth': 2,
                'edgecolor': 'black',
                'facecolor': 'none',
                'linestyle': '--',
            }
        )
        artist = self.axis.add_patch(circle)
        self.stereo_border_artists.append(artist)

    def draw_wppf(self) -> None:
        self.update_wppf_plot()
        self.draw_idle()

    def draw_auto_picked_data(self) -> None:
        self.update_auto_picked_data()
        self.draw_idle()

    def clear_saturation(self) -> None:
        for t in self.saturation_texts:
            remove_artist(t)
        self.saturation_texts.clear()
        self.draw_idle()

    def show_saturation(self) -> None:
        self.clear_saturation()

        # Do not proceed without config approval
        if not HexrdConfig().show_saturation_level:
            return

        if not self.axes_images:
            return

        # Only show the saturation in raw mode.
        if self.mode != ViewType.raw:
            return

        # Use the unscaled image data to determine saturation
        images_dict = self.unscaled_image_dict

        def compute_saturation_and_size(detector_name: str) -> tuple[int, int]:
            detector = HexrdConfig().detector(detector_name)
            saturation_level = detector['saturation_level']

            array = images_dict[detector_name]

            num_sat = (array >= saturation_level).sum()

            return num_sat, array.size

        for img in self.axes_images:
            # The titles of the images are currently the detector names
            # If we change this in the future, we will need to change
            # our method for getting the saturation level as well.
            ax = img.axes

            axes_title = ax.get_title()

            if HexrdConfig().stitch_raw_roi_images:
                # The axes title is the group name
                assert self.iviewer is not None
                iviewer = cast('RawViewer', self.iviewer)
                det_keys = iviewer.roi_groups[axes_title]
                results = [compute_saturation_and_size(x) for x in det_keys]
                num_sat = sum(x[0] for x in results)
                size = sum(x[1] for x in results)
            else:
                # The axes_title is the detector name
                num_sat, size = compute_saturation_and_size(axes_title)

            percent = num_sat / size * 100.0
            str_sat = f'Saturation: {num_sat}\n%{percent:5.3f}'

            t = ax.text(
                0.05,
                0.05,
                str_sat,
                fontdict={'color': 'w'},
                transform=ax.transAxes,
            )
            self.saturation_texts.append(t)

        self.draw_idle()

    def clear_beam_marker(self) -> None:
        while self.beam_marker_artists:
            remove_artist(self.beam_marker_artists.pop(0))

    def update_beam_marker(self) -> None:
        self.clear_beam_marker()

        # Need an iviewer
        if not self.iviewer:
            self.draw_idle()
            return

        # Make sure this is allowed by the configuration
        if not HexrdConfig().show_beam_marker:
            self.draw_idle()
            return

        style = HexrdConfig().beam_marker_style

        instr = self.iviewer.instr
        for det_key, panel in instr.detectors.items():
            axis = self.detector_axis(det_key)
            if axis is None:
                # Probably, we are in tabbed view, and this is not the
                # right canvas for this detector...
                continue

            assert self.mode is not None
            func = transform_from_plain_cartesian_func(self.mode)
            cart_beam_position = panel.clip_to_panel(
                panel.beam_position, buffer_edges=False
            )[0]
            if cart_beam_position.size == 0:
                continue

            beam_position = func(cart_beam_position, panel, self.iviewer)[0]
            if utils.has_nan(beam_position):
                continue

            if self.mode == ViewType.raw:
                if HexrdConfig().stitch_raw_roi_images:
                    # Need to convert these to stitched coordinates
                    raw_iviewer_ = cast('RawViewer', self.iviewer)
                    beam_position = raw_iviewer_.raw_to_stitched(
                        np.array([beam_position[::-1]]), det_key
                    )[0][0][::-1]

            (artist,) = axis.plot(*beam_position, **style)
            self.beam_marker_artists.append(artist)

        self.draw_idle()

    def beam_vector_changed(self) -> None:
        if self.mode == ViewType.polar or self.is_stereo_from_polar:
            # Polar needs a complete re-draw
            # Only emit this once every 100 milliseconds or so to avoid
            # too many updates if the slider widget is being used.
            if not hasattr(self, '_beam_vec_update_polar_timer'):
                timer = QTimer()
                timer.setSingleShot(True)
                timer.timeout.connect(HexrdConfig().rerender_needed.emit)
                self._beam_vec_update_polar_timer = timer
            HexrdConfig().flag_overlay_updates_for_all_materials()
            self._beam_vec_update_polar_timer.start(100)
            return

        # If it isn't polar, only overlay updates are needed
        if not self.iviewer or not hasattr(self.iviewer, 'instr'):
            return

        # Re-draw all overlays from scratch
        HexrdConfig().clear_overlay_data()

        beam_config = HexrdConfig().active_beam
        bvec = beam_config['vector']
        self.iviewer.instr.beam_vector = (
            bvec['azimuth'],
            bvec['polar_angle'],
        )
        if not np.isinf(beam_config['source_distance']):
            # Right now, hexrd doesn't want this to be inf.
            # Maybe that will change in the future...
            self.iviewer.instr.source_distance = beam_config['source_distance']

        self.update_overlays()
        self.update_beam_marker()

    def beam_energy_correction_changed(self) -> None:
        # Only overlay updates are needed
        if not self.iviewer or not hasattr(self.iviewer, 'instr'):
            return

        # Re-draw all overlays from scratch
        # Technically this would only affect rotation series overlays,
        # but re-creating overlays is cheap...
        HexrdConfig().clear_overlay_data()

        beam_config = HexrdConfig().active_beam
        self.iviewer.instr.energy_correction = beam_config['energy_correction']

        self.update_overlays()

    def oscillation_stage_changed(self) -> None:
        if not self.iviewer or not hasattr(self.iviewer, 'instr'):
            return

        # Need to update the parameters on the instrument
        os_conf = HexrdConfig().instrument_config['oscillation_stage']
        self.iviewer.instr.chi = os_conf['chi']
        self.iviewer.instr.tvec = os_conf['translation']

        # Re-draw all overlays from scratch
        HexrdConfig().clear_overlay_data()
        self.update_overlays()

    def on_panel_distortion_changed(self, det_name: str) -> None:
        if not self.iviewer or not hasattr(self.iviewer, 'instr'):
            return

        panel = self.iviewer.instr.detectors[det_name]
        conf = HexrdConfig().instrument_config['detectors'][det_name]

        distortion = None
        distortion_cfg = conf.get('distortion', {})
        func_name = distortion_cfg.get('function_name')
        if func_name is not None and func_name.lower() != 'none':
            params = distortion_cfg['parameters']
            distortion = distortion_pkg.get_mapping(func_name, params)

        panel.distortion = distortion

        # Re-draw all overlays from scratch
        HexrdConfig().clear_overlay_data()
        self.update_overlays()

    def on_azimuthal_lineout_detectors_modified(self) -> None:
        self.update_azimuthal_integral_plot()
        self.update_polar_axis_xlabel()

    @property
    def azimuthal_lineout_detectors(self) -> list[str]:
        names = HexrdConfig().azimuthal_lineout_detectors
        if names is None:
            # `None` here means all detectors
            names = HexrdConfig().detector_names

        return names

    def show_cartesian(self) -> None:
        HexrdConfig().emit_update_status_bar('Loading Cartesian view...')
        if self.mode != ViewType.cartesian:
            self.clear()
            self.mode = ViewType.cartesian

        # Force a redraw when the pixel size changes.
        if self.cartesian_res_config != HexrdConfig().config['image']['cartesian']:
            self.cartesian_res_config = (
                HexrdConfig().config['image']['cartesian'].copy()
            )
            self.figure.clear()
            self.axes_images.clear()

        # Run the view generation in a background thread
        worker = AsyncWorker(cartesian_viewer)
        worker.print_error_traceback = False
        worker.signals._image_mode = self.mode  # type: ignore[attr-defined]
        self.thread_pool.start(worker)
        self._latest_compute_view_worker = worker

        # Get the results and close the progress dialog when finished
        worker.signals.result.connect(self.finish_show_cartesian)
        worker.signals.error.connect(self.async_worker_error)

    def finish_show_cartesian(self, iviewer: CartesianViewer) -> None:
        assert self._latest_compute_view_worker is not None
        if self.sender() is not self._latest_compute_view_worker.signals:
            # A new calculation must have been started while this was running.
            # Forget this one...
            return

        if self.mode != ViewType.cartesian:
            # Image mode was switched during generation. Ignore this.
            return

        self.iviewer = iviewer
        (img,) = self.scaled_display_images

        # It is important to persist the plot so that we don't reset the scale.
        rescale_image = True
        if len(self.axes_images) == 0:
            self.axis = self.figure.add_subplot(111)
            kwargs = {
                'X': img,
                'cmap': self.cmap,
                'norm': self.norm,
                'vmin': None,
                'vmax': None,
                'interpolation': 'none',
            }
            self.axes_images.append(self.axis.imshow(**kwargs))
            self.axis.set_xlabel(r'x (mm)')
            self.axis.set_ylabel(r'y (mm)')
        else:
            rescale_image = False
            self.axes_images[0].set_data(img)

        # We must adjust the extent of the image
        if rescale_image:
            self.axes_images[0].set_extent(iviewer.extent)
            self.axis.relim()
            self.axis.autoscale_view()
            self.axis.autoscale(False)
            self.figure.tight_layout()

        self.update_auto_picked_data()
        self.draw_detector_borders()
        self.update_beam_marker()
        self.update_overlays()

        HexrdConfig().image_view_loaded.emit({'img': img})

        msg = 'Cartesian view loaded!'
        HexrdConfig().emit_update_status_bar(msg)

    def show_polar(self) -> None:
        HexrdConfig().emit_update_status_bar('Loading polar view...')
        if self.mode != ViewType.polar:
            self.clear()
            self.mode = ViewType.polar

        polar_res_config = HexrdConfig().config['image']['polar']
        if self._polar_reset_needed(polar_res_config):
            # Reset the whole image when certain config items change
            self.clear()
            self.mode = ViewType.polar

        self.polar_res_config = polar_res_config.copy()

        # A previous polar view that is still being generated is outdated now
        if self._latest_compute_view_worker is not None:
            self._latest_compute_view_worker.cancel()

        # Run the view generation in a background thread
        worker = AsyncWorker(polar_viewer)
        worker.print_error_traceback = False
        worker.signals._image_mode = self.mode  # type: ignore[attr-defined]
        self.thread_pool.start(worker)
        self._latest_compute_view_worker = worker

        # Get the results and close the progress dialog when finished
        worker.signals.result.connect(self.finish_show_polar)
        worker.signals.error.connect(self.async_worker_error)

    def finish_show_polar(self, iviewer: PolarViewer) -> None:
        assert self._latest_compute_view_worker is not None
        if self.sender() is not self._latest_compute_view_worker.signals:
            # A new calculation must have been started while this was running.
            # Forget this one...
            return

        if self.mode != ViewType.polar:
            # Image mode was switched during generation. Ignore this.
            return

        self.iviewer = iviewer
        self.render_polar()

    def render_polar(self) -> None:
        if self.iviewer is None or self.mode != ViewType.polar:
            # Can't do anything
            return

        polar_iviewer = cast('PolarViewer', self.iviewer)
        (img,) = self.scaled_display_images
        extent = polar_iviewer._extent

        rescale_image = True

        # The polar image itself will take up 3 rows.
        # The azimuthal lineout will take up 1 row.
        # There are other optional plots as well, such as WPPF difference
        # plot, that may take up more rows after that.
        grid = plt.GridSpec(self.num_polar_gridpsec_rows, 1)

        # It is important to persist the plot so that we don't reset the
        # scale.
        if len(self.axes_images) == 0:
            self.axis = self.figure.add_subplot(grid[:3, 0])
            kwargs = {
                'X': img,
                'extent': extent,
                'cmap': self.cmap,
                'norm': self.norm,
                'picker': True,
                'interpolation': 'none',
            }
            self.axes_images.append(self.axis.imshow(**kwargs))
            self.axis.axis('auto')

            self.axis.yaxis.set_major_locator(AutoLocator())
            self.axis.yaxis.set_minor_locator(AutoMinorLocator())

            self.axis.xaxis.set_major_locator(PolarXAxisTickLocator(self))
            self.axis.xaxis.set_minor_locator(PolarXAxisMinorTickLocator(self))
            self.axis.tick_params(**self.major_tick_kwargs)
            self.axis.tick_params(**self.minor_tick_kwargs)

            # Do not allow the axis to autoscale, which could happen if
            # overlays are drawn out-of-bounds
            self.axis.autoscale(False)
            self.axis.set_ylabel(r'$\eta$ [deg]', **self.label_kwargs_polar_y)
            self.axis.label_outer()
        else:
            rescale_image = False
            self.axes_images[0].set_data(img)

        self.update_mask_boundaries(self.axis)
        self.update_mask_highlights(self.axis)

        # Get the "tth" vector
        angular_grid = polar_iviewer.angular_grid
        tth = np.degrees(angular_grid[1][0])

        if self.azimuthal_integral_axis is None:
            axis = self.figure.add_subplot(grid[3, 0], sharex=self.axis)
            data = (tth, self.compute_azimuthal_integral_sum())
            unscaled = (tth, self.compute_azimuthal_integral_sum(False))
            (self.azimuthal_line_artist,) = axis.plot(*data, '-k', lw=2.5)
            HexrdConfig().last_unscaled_azimuthal_integral_data = unscaled

            self.azimuthal_integral_axis = axis
            self.update_azimuthal_plot_overlays()

            # WPPF difference axis
            diff_axis = None
            if HexrdConfig().show_wppf_difference_axis:
                diff_axis = self.figure.add_subplot(
                    grid[4, 0],
                    sharex=self.axis,
                )
                self._setup_polar_axis(diff_axis)
                self.wppf_difference_axis = diff_axis
                self.update_wppf_difference_labels()
                # Remove tick values from lineout axis
                axis.label_outer()

            self.wppf_difference_axis = diff_axis

            self.update_wppf_plot()

            self.update_polar_axis_xlabel()
            axis.set_ylabel(r'Azimuthal Average', **self.label_kwargs_polar_y)
            is_bottom = diff_axis is None
            self._setup_polar_axis(axis, is_bottom=is_bottom)
        else:
            self.update_azimuthal_integral_plot()
            # Update the xlabel in case it was modified (via tth distortion)
            self.update_polar_axis_xlabel()

        if rescale_image:
            self.axis.relim()
            self.axis.autoscale_view()
            self.figure.tight_layout()

        self.update_auto_picked_data()
        self.draw_detector_borders()
        self.update_beam_marker()
        self.update_overlays()

        HexrdConfig().image_view_loaded.emit({'img': img})

        msg = 'Polar view loaded!'
        HexrdConfig().emit_update_status_bar(msg)

    def force_rerender_polar(self) -> None:
        self.figure.clf()
        self.azimuthal_integral_axis = None
        # Clear the axes images so we force re-create the polar figure
        self.axes_images.clear()
        self.render_polar()

    def show_stereo(self) -> None:
        HexrdConfig().emit_update_status_bar('Loading stereo view...')

        stereo_size = HexrdConfig().config['image']['stereo']['stereo_size']
        last_stereo_size = self._last_stereo_size

        reset_needed = self.mode != ViewType.stereo or stereo_size != last_stereo_size
        if reset_needed:
            self.clear()
            self.mode = ViewType.stereo

        self._last_stereo_size = stereo_size

        # Run the view generation in a background thread
        worker = AsyncWorker(stereo_viewer)
        worker.print_error_traceback = False
        worker.signals._image_mode = self.mode  # type: ignore[attr-defined]
        self.thread_pool.start(worker)
        self._latest_compute_view_worker = worker

        # Get the results and close the progress dialog when finished
        worker.signals.result.connect(self.finish_show_stereo)
        worker.signals.error.connect(self.async_worker_error)

    def finish_show_stereo(self, iviewer: StereoViewer) -> None:
        assert self._latest_compute_view_worker is not None
        if self.sender() is not self._latest_compute_view_worker.signals:
            # A new calculation must have been started while this was running.
            # Forget this one...
            return

        if self.mode != ViewType.stereo:
            # Image mode was switched during generation. Ignore this.
            return

        self.iviewer = iviewer
        (img,) = self.scaled_display_images

        rescale_image = True
        if len(self.axes_images) == 0:
            self.axis = self.figure.add_subplot(111)
            kwargs = {
                'X': img,
                'extent': iviewer.extent,
                'cmap': self.cmap,
                'norm': self.norm,
                'picker': True,
                'interpolation': 'none',
                # We want to flip the whole stereo image along the x-axis
                'origin': 'lower',
            }
            self.axes_images.append(self.axis.imshow(**kwargs))
        else:
            rescale_image = False
            self.axes_images[0].set_data(img)

        if rescale_image:
            self.axis.relim()
            self.axis.autoscale_view()
            self.figure.tight_layout()

        self.update_mask_boundaries(self.axis)
        self.update_mask_highlights(self.axis)

        self.draw_stereo_border()
        self.update_auto_picked_data()
        self.draw_detector_borders()
        self.update_beam_marker()
        self.update_overlays()

        HexrdConfig().image_view_loaded.emit({'img': img})

        msg = 'Stereo view loaded!'
        HexrdConfig().emit_update_status_bar(msg)

    def on_beam_energy_modified(self) -> None:
        # Update the beam energy on our instrument if we have one
        if not self.iviewer:
            # No need to do anything
            return

        # Update the beam energy on the instrument
        self.iviewer.instr.beam_energy = HexrdConfig().beam_energy

    def _setup_polar_axis(self, axis: Axes, is_bottom: bool = True) -> None:
        # Set up formatting for the x-axis
        # This is important in case "Q" is on the x axis instead
        # of two theta.
        if is_bottom:
            default_formatter = axis.xaxis.get_major_formatter()
            f = self.format_polar_x_major_ticks
            formatter = PolarXAxisFormatter(default_formatter, f)
            axis.xaxis.set_major_formatter(formatter)

        axis.yaxis.set_major_locator(AutoLocator())
        axis.yaxis.set_minor_locator(AutoMinorLocator())

        axis.xaxis.set_major_locator(PolarXAxisTickLocator(self))
        self.axis.xaxis.set_minor_locator(PolarXAxisMinorTickLocator(self))

        # change property of ticks
        axis.tick_params(**self.major_tick_kwargs)
        axis.tick_params(**self.minor_tick_kwargs)

        # Set up the grids
        # These are default kwargs for the grids.
        default_kwargs: dict[str, Any] = {
            'visible': True,
            'linewidth': 0.075,
            'linestyle': '--',
            'color': 'k',
            'alpha': 0.9,
        }

        # Grid for minor y tickers
        axis.grid(
            **{
                **default_kwargs,
                'which': 'minor',
                'axis': 'y',
                'linewidth': 0.25,
                'linestyle': '-',
                'alpha': 0.75,
            }
        )

        # Grid for major y tickers
        axis.grid(
            **{
                **default_kwargs,
                'which': 'major',
                'axis': 'y',
            }
        )

        # Grid for all x tickers
        axis.grid(
            **{
                **default_kwargs,
                'which': 'both',
                'axis': 'x',
            }
        )

    @property
    def polar_x_axis_type(self) -> str:
        return HexrdConfig().polar_x_axis_type

    def on_polar_x_axis_type_changed(self) -> None:
        # Update the x-label
        self.update_polar_axis_xlabel()

        # Still need to draw if the x-label was modified
        self.draw_idle()

    def format_polar_x_major_ticks(self, x: float, pos: int | None = None) -> str:
        if self.mode != ViewType.polar or not self.iviewer:
            # No need to do anything
            return ''

        x_axis_type = self.polar_x_axis_type
        if x_axis_type == PolarXAxisType.tth:
            # Use the default formatter.
            assert self.azimuthal_integral_axis is not None
            xaxis = self.azimuthal_integral_axis.xaxis
            formatter = xaxis.get_major_formatter()
            return formatter.default_formatter(x, pos)  # type: ignore[attr-defined]
        elif x_axis_type == PolarXAxisType.q:
            assert self.iviewer is not None
            q = tth_to_q(x, self.iviewer.instr.beam_energy)
            return f'{q:0.4g}'

        raise NotImplementedError(x_axis_type)

    def polar_tth_to_x_type(self, array: Any) -> Any:
        x_axis_type = self.polar_x_axis_type
        if x_axis_type == PolarXAxisType.tth:
            # Nothing to do
            return array
        elif x_axis_type == PolarXAxisType.q:
            assert self.iviewer is not None
            return tth_to_q(array, self.iviewer.instr.beam_energy)

        raise NotImplementedError(x_axis_type)

    def polar_x_type_to_tth(self, array: Any) -> Any:
        x_axis_type = self.polar_x_axis_type
        if x_axis_type == PolarXAxisType.tth:
            # Nothing to do
            return array
        elif x_axis_type == PolarXAxisType.q:
            assert self.iviewer is not None
            return q_to_tth(array, self.iviewer.instr.beam_energy)

        raise NotImplementedError(x_axis_type)

    @property
    def polar_xlabel_subscript(self) -> str:
        obj = HexrdConfig().polar_tth_distortion_object
        if obj is None:
            return 'nom'

        pdo = cast('PolarDistortionObject', obj)
        if pdo.pinhole_distortion_type == 'LayerDistortion':
            layer_type = pdo.pinhole_distortion_kwargs.get(
                'layer_type',
                'sample',
            )
            return layer_type[:3]
        else:
            return 'pin'

    @property
    def polar_xlabel_suffix(self) -> str:
        obj = HexrdConfig().polar_tth_distortion_object
        if obj:
            pdo = cast('PolarDistortionObject', obj)
            if pdo.pinhole_distortion_type == 'LayerDistortion':
                standoff = pdo.pinhole_distortion_kwargs.get('layer_standoff', None)
                if standoff is not None:
                    return f'@{standoff * 1e3:.5g}' + r'${\mu}m$'

        return ''

    @property
    def polar_xlabel(self) -> str:
        subscript = self.polar_xlabel_subscript
        suffix = self.polar_xlabel_suffix
        post_suffix = ''

        keep_detectors = HexrdConfig().azimuthal_lineout_detectors
        if (
            keep_detectors is not None
            and keep_detectors != HexrdConfig().detector_names
        ):
            post_suffix = ' (panel subset)'

        x_axis_type = self.polar_x_axis_type
        if x_axis_type == PolarXAxisType.tth:
            return rf'2$\theta_{{{subscript}}}${suffix} [deg]' + post_suffix
        elif x_axis_type == PolarXAxisType.q:
            return rf'$Q_{{{subscript}}}${suffix} [$\AA^{{-1}}$]' + post_suffix

        raise NotImplementedError(x_axis_type)

    def update_polar_axis_xlabel(self) -> None:
        if self.bottom_polar_axis is None:
            return
        self.bottom_polar_axis.set_xlabel(
            self.polar_xlabel,
            **self.label_kwargs,
        )

    @property
    def bottom_polar_axis(self) -> Axes | None:
        if self.wppf_difference_axis:
            return self.wppf_difference_axis

        return self.azimuthal_integral_axis

    @property
    def num_polar_gridpsec_rows(self) -> int:
        # Return 4 by default but 5 if WPPF difference plot is enabled.
        if HexrdConfig().show_wppf_difference_axis:
            return 5

        return 4

    @property
    def is_stereo_from_polar(self) -> bool:
        return bool(
            self.mode == ViewType.stereo
            and self.iviewer
            and cast('StereoViewer', self.iviewer).project_from_polar
        )

    def mask_highlights_changed(self) -> None:
        if not self.iviewer:
            return

        if self.mode == ViewType.raw:
            self.clear_mask_highlights()
            for det_name, ax in self.raw_axes.items():
                self.highlight_masks(ax, det_name)
            self.blit_manager.update()
            return

        if self.mode in (ViewType.polar, ViewType.stereo):
            self.update_mask_highlights(self.axis)
            self.blit_manager.update()

    def polar_masks_changed(self) -> None:
        skip = (
            not self.iviewer
            or self.mode not in (ViewType.polar, ViewType.stereo)
            or (self.mode == ViewType.stereo and not self.is_stereo_from_polar)
        )
        if skip:
            return

        self.update_mask_boundaries(self.axis)
        self.update_mask_highlights(self.axis)
        assert self.iviewer is not None
        iviewer = cast('PolarViewer | StereoViewer', self.iviewer)
        iviewer.reapply_masks()
        img = self.scaled_display_images[0]
        self.axes_images[0].set_data(img)
        self.update_azimuthal_integral_plot()
        self.update_overlays()
        self.draw_idle()

        HexrdConfig().polar_masks_reapplied.emit(img)

    def async_worker_error(self, error: tuple) -> None:
        assert self._latest_compute_view_worker is not None
        if self.sender() is not self._latest_compute_view_worker.signals:
            # A new calculation must have been started while this was running.
            # This error doesn't matter anymore...
            return

        if self.sender()._image_mode != self.mode:
            # We changed modes while this was running, and it doesn't matter
            # anymore...
            return

        # We disabled traceback printing in the async worker, so print it
        # now.
        print(error[2], file=sys.stderr)
        QMessageBox.critical(self, 'HEXRD', str(error[1]))
        msg = f'{str(self.mode)} view error!'
        HexrdConfig().emit_update_status_bar(msg)

        self.clear_figure()
        self.draw_idle()

    @property
    def unmasked_min(self) -> float | None:
        """The minimum from unmasked image data.

        Used by scaling functions so that the display doesn't jump
        when user-drawn masks happen to remove the current minimum
        pixel value.

        For non-raw views, each viewer stores an unmasked_min right
        before masks are applied during image generation.
        """
        try:
            if self.mode == ViewType.raw:
                images = HexrdConfig().images_dict
                # Skip fully-NaN images (e.g. after a bad dark
                # subtraction), so a single bad detector doesn't turn the
                # global minimum into NaN and wipe out every image after
                # scaling subtracts it.
                mins = [np.nanmin(img) for img in images.values()]
                finite = [m for m in mins if not np.isnan(m)]
                return float(min(finite)) if finite else None
            elif self.iviewer is not None:
                iviewer = cast(
                    'PolarViewer | CartesianViewer | StereoViewer',
                    self.iviewer,
                )
                return iviewer.unmasked_min
        except (ValueError, AttributeError):
            pass

        return None

    def transform(self, img: np.ndarray) -> np.ndarray:
        if self.mode == ViewType.raw and HexrdConfig().stitch_raw_roi_images:
            # We actually perform the transformation manually later.
            # Don't do it now.
            return img

        return create_scaling_function(self._scaling_name, self.unmasked_min)(img)

    def set_scaling(self, scaling_name: str) -> None:
        # Apply the scaling, and set the data
        self._scaling_name = scaling_name
        if self.mode == ViewType.raw and HexrdConfig().stitch_raw_roi_images:
            # Apply the transformation by loading the images
            image_names = list(self.raw_axes)
            self.load_images(image_names)
        else:
            # If the image is not ready, these will be set later
            if self.image_ready:
                for axes_img, img in zip(
                    self.axes_images,
                    self.scaled_display_images,
                ):
                    axes_img.set_data(img)

        self.update_azimuthal_integral_plot()
        self.draw_idle()
        self.transform_modified.emit()

    def set_cmap(self, cmap: str | mpl.colors.Colormap) -> None:
        self.cmap = cmap
        for axes_image in self.axes_images:
            axes_image.set_cmap(cmap)
        self.draw_idle()
        self.cmap_modified.emit()

    def set_norm(self, norm: mpl.colors.Normalize) -> None:
        self.norm = norm
        for axes_image in self.axes_images:
            axes_image.set_norm(norm)
        self.draw_idle()
        self.norm_modified.emit()

    def compute_azimuthal_integral_sum(self, scaled: bool = True) -> np.ndarray:
        # grab the polar image
        # !!! NOTE: currently not a masked image; just nans
        if scaled and HexrdConfig().polar_apply_scaling_to_lineout:
            pimg = self.scaled_images[0]
        else:
            pimg = self.unscaled_images[0]

        pimg = self._invalidate_skipped_detectors(pimg)
        return self._compute_azimuthal_integral_sum(pimg)

    def azimuthal_integral_num_pixels(self) -> np.ma.MaskedArray:
        # The number of pixels averaged into each point of the unscaled
        # azimuthal lineout
        pimg = self._invalidate_skipped_detectors(self.unscaled_images[0])
        return num_valid_azimuthal_pixels(pimg)

    def _invalidate_skipped_detectors(self, pimg: np.ndarray) -> np.ndarray:
        # If the user has selected a subset of detectors to use for the
        # azimuthal lineout, invalidate any polar view pixels that were
        # affected by unselected detectors by setting them to nan
        keep_detectors = HexrdConfig().azimuthal_lineout_detectors
        if (
            keep_detectors is None
            or keep_detectors == HexrdConfig().detector_names
            or self.iviewer is None
            or self.mode != ViewType.polar
        ):
            return pimg

        pimg = pimg.copy()
        polar_iviewer = cast('PolarViewer', self.iviewer)
        assert polar_iviewer.pv is not None
        panel_has_data = polar_iviewer.pv.panel_has_data

        for det_key in self.iviewer.instr.detectors:
            if det_key not in keep_detectors:
                pimg[panel_has_data[det_key]] = np.nan

        return pimg

    def _compute_azimuthal_integral_sum(self, pimg: np.ndarray) -> np.ndarray:
        # !!! NOTE: visible polar masks have already been applied
        #           in polarview.py
        offset = HexrdConfig().azimuthal_offset
        masked: np.ma.MaskedArray = np.ma.masked_array(pimg, mask=np.isnan(pimg))
        return masked.sum(axis=0) / np.sum(~masked.mask, axis=0) + offset

    def clear_azimuthal_overlay_artists(self) -> None:
        while self.azimuthal_overlay_artists:
            item = self.azimuthal_overlay_artists.pop(0)
            for artist in item['artists'].values():
                remove_artist(artist)

    def save_azimuthal_plot(self) -> None:
        if self.mode != ViewType.polar:
            # Nothing to do. Just return.
            return

        # Save just the second axis (the azimuthal integral plot)
        selected_file, selected_filter = QFileDialog.getSaveFileName(
            self, 'Save Azimuthal Integral Plot', HexrdConfig().working_dir
        )

        if not selected_file:
            return
        # Find and invert the physical inches from the bottom left corner
        size = self.figure.dpi_scale_trans.inverted()
        # Get the bbox for the second plot
        assert self.azimuthal_integral_axis is not None
        extent = self.azimuthal_integral_axis.get_window_extent().transformed(size)
        # The bbox does not include the axis so manually scale it up so it does
        new_extent = extent.from_extents(0, 0, extent.xmax * 1.05, extent.ymax * 1.05)
        # Save the clipped region of the figure
        self.figure.savefig(selected_file, bbox_inches=new_extent)

    def update_azimuthal_plot_overlays(self) -> None:
        if self.mode != ViewType.polar:
            # Nothing to do. Just return.
            return

        self.clear_azimuthal_overlay_artists()

        # Apply new, visible overlays
        data = HexrdConfig().last_unscaled_azimuthal_integral_data
        if data is None:
            return
        assert self.azimuthal_integral_axis is not None
        tth, sum = data
        for overlay in HexrdConfig().azimuthal_overlays:
            if not overlay['visible']:
                continue

            material = HexrdConfig().materials[overlay['material']]
            density = round(material.unitcell.density, 2)
            material.compute_powder_overlay(
                tth, fwhm=overlay['fwhm'], scale=overlay['scale']
            )
            result = material.powder_overlay
            # Plot the result so that the plot scales correctly with the data
            # since the fill artist is not taken into account for rescaling.
            # Draw the overlays on top of the lineout lines (which use the
            # default zorder) so they do not get hidden underneath them.
            (line,) = self.azimuthal_integral_axis.plot(
                tth, result, lw=0, zorder=AZIMUTHAL_OVERLAY_ZORDER
            )
            fill = self.azimuthal_integral_axis.fill_between(
                tth,
                result,
                color=overlay['color'],
                alpha=overlay['opacity'],
                zorder=AZIMUTHAL_OVERLAY_ZORDER,
            )
            fill.set_label(f'{overlay["name"]}({density}g/cm³)')
            self.azimuthal_overlay_artists.append(
                {
                    'name': overlay['name'],
                    'material': overlay['material'],
                    'artists': {
                        'fill': fill,
                        'line': line,
                    },
                }
            )
        if HexrdConfig().show_azimuthal_legend and len(self.azimuthal_overlay_artists):
            self.azimuthal_integral_axis.legend()
        elif (axis := self.azimuthal_integral_axis) and (legend := axis.get_legend()):
            # Only remove the legend if the axis exists and it has a legend
            remove_artist(legend)
        self.draw_idle()

    def update_azimuthal_integral_plot(self) -> None:
        if self.mode != ViewType.polar:
            # Nothing to do. Just return.
            return

        axis = self.azimuthal_integral_axis
        line = self.azimuthal_line_artist
        if any([x is None for x in [axis, line]]):
            # Nothing to do. Just return.
            return

        assert axis is not None
        assert line is not None
        assert self.iviewer is not None

        # Get the "tth" vector
        polar_iviewer = cast('PolarViewer', self.iviewer)
        tth = np.degrees(polar_iviewer.angular_grid[1][0])

        # Set the new data
        data = (tth, self.compute_azimuthal_integral_sum())
        line.set_data(*data)

        unscaled = (tth, self.compute_azimuthal_integral_sum(scaled=False))
        HexrdConfig().last_unscaled_azimuthal_integral_data = unscaled

        # Apply any selected overlays
        self.update_azimuthal_plot_overlays()

        # Update the wppf data if applicable
        self.update_wppf_plot()

        # Rescale the axes for the new data
        axis.relim()
        axis.autoscale_view(scalex=False)

    def update_wppf_plot(self) -> None:
        self.clear_wppf_plot()

        axis = self.azimuthal_integral_axis
        line = self.azimuthal_line_artist
        if any(x is None for x in (axis, line)):
            return

        assert axis is not None
        assert line is not None

        wppf_data = HexrdConfig().wppf_data
        if HexrdConfig().display_wppf_plot and wppf_data:
            style = HexrdConfig().wppf_plot_style

            if style.get('marker', 'o') not in Line2D.filled_markers:
                # Marker is unfilled
                if 'edgecolors' in style:
                    # Unfilled markers can't have edge colors.
                    # Remove this to avoid a matplotlib warning.
                    style = copy.deepcopy(style)
                    del style['edgecolors']

            self.wppf_plot = axis.scatter(*wppf_data, **style)

        background = HexrdConfig().wppf_background_lineout
        if HexrdConfig().display_wppf_background and background:
            style = HexrdConfig().wppf_background_style
            (self.wppf_background_plot,) = axis.plot(*background, **style)

        amorphous = HexrdConfig().wppf_amorphous_lineout
        if HexrdConfig().display_wppf_amorphous and amorphous:
            style = HexrdConfig().wppf_amorphous_style
            (self.wppf_amorphous_plot,) = axis.plot(*amorphous, **style)

        tds = HexrdConfig().wppf_tds_lineout
        if HexrdConfig().display_wppf_tds and tds:
            style = HexrdConfig().wppf_tds_style
            (self.wppf_tds_plot,) = axis.plot(*tds, **style)

        incoherent = HexrdConfig().wppf_incoherent_lineout
        if HexrdConfig().display_wppf_incoherent and incoherent:
            style = HexrdConfig().wppf_incoherent_style
            (self.wppf_incoherent_plot,) = axis.plot(*incoherent, **style)

        last_lineout = HexrdConfig().last_unscaled_azimuthal_integral_data
        diff_axis = self.wppf_difference_axis

        # Rescale.
        # This actually ignores the scatter plot data when rescaling,
        # which is fine. We will stay zoomed in on the line.
        axis.relim()
        axis.autoscale_view(scalex=False)

        if diff_axis and wppf_data and last_lineout:
            is_percent = HexrdConfig().show_wppf_difference_as_percent
            style = {
                'c': '#000000',
                'ls': 'solid',
                'lw': 1.0,
            }
            x = wppf_data[0]
            y = wppf_data[1] - last_lineout[1].filled(np.nan)
            if is_percent:
                # Express `y` as a percentage instead
                y *= 100 / last_lineout[1].filled(np.nan)
            else:
                weights = HexrdConfig().wppf_weights
                if weights is not None and len(weights) == len(y):
                    # Divide by the sigma the fit used, 1 / sqrt(w), which
                    # includes the pixel counts when statistical weights are on
                    y *= np.sqrt(np.where(weights > 0, weights, np.nan))
                else:
                    denom = np.sqrt(last_lineout[1].filled(np.nan))
                    denom[denom == 0] = np.nan
                    y /= denom

            (self.wppf_difference_plot,) = diff_axis.plot(x, y, **style)

            # Rescale
            diff_axis.relim()
            diff_axis.autoscale_view(scalex=False)

            # Force an auto-scale
            diff_axis.autoscale(enable=True, axis='y')

        # Update the difference label even if there's no data
        self.update_wppf_difference_labels()

    def update_wppf_difference_labels(self) -> None:
        axis = self.wppf_difference_axis
        if not axis:
            return

        if HexrdConfig().show_wppf_difference_as_percent:
            label = r'WPPF Diff (%)'
        else:
            label = r'$\Delta$I/$\sigma$(I)'

        axis.set_ylabel(label, **self.label_kwargs_polar_y)

    def detector_axis(self, detector_name: str) -> Axes | None:
        if self.mode == ViewType.raw:
            if HexrdConfig().stitch_raw_roi_images:
                assert self.iviewer is not None
                axes_name = self.iviewer.instr.detectors[detector_name].group
            else:
                axes_name = detector_name

            if axes_name not in self.raw_axes:
                return None

            return self.raw_axes[axes_name]
        else:
            # Only one axis for all detectors...
            return self.axis

    def update_auto_picked_data(self) -> None:
        self.clear_auto_picked_data_artists()

        xys = HexrdConfig().auto_picked_data
        if xys is None or self.iviewer is None:
            return

        for det_key, panel in self.iviewer.instr.detectors.items():
            axis = self.detector_axis(det_key)
            if axis is None:
                # Probably, we are in tabbed view, and this is not the
                # right canvas for this detector...
                continue

            data = xys[det_key]
            if len(data) == 0:
                # Nothing to draw...
                continue

            assert self.mode is not None
            transform_func = transform_from_plain_cartesian_func(self.mode)
            rijs = transform_func(data, panel, self.iviewer)

            if self.mode == ViewType.raw:
                if HexrdConfig().stitch_raw_roi_images:
                    # Need to convert these to stitched coordinates
                    raw_iviewer_ = cast('RawViewer', self.iviewer)
                    rijs = raw_iviewer_.raw_to_stitched(rijs[:, ::-1], det_key)[0][
                        :, ::-1
                    ]

            if self.mode == ViewType.polar:
                rijs = apply_tth_distortion_if_needed(rijs, in_degrees=True)

            (artist,) = axis.plot(rijs[:, 0], rijs[:, 1], 'm+')
            self.auto_picked_data_artists.append(artist)

    def on_detector_transforms_modified(self, detectors: list[str]) -> None:
        if HexrdConfig().loading_state:
            # Skip the request if we are loading state
            return

        if self.mode is None:
            return

        assert self.iviewer is not None
        self.iviewer.update_detectors(detectors)  # type: ignore[union-attr]

        if self.mode == ViewType.raw:
            # Only overlays need to be updated
            HexrdConfig().flag_overlay_updates_for_all_materials()
            self.update_beam_marker()

            if HexrdConfig().any_intensity_corrections:
                # A re-render may be needed, as the images may change
                HexrdConfig().rerender_needed.emit()
            else:
                # Only overlays need updating
                self.update_overlays()

            return

        self.axes_images[0].set_data(self.scaled_display_images[0])
        if self.mode == ViewType.cartesian:
            old_extent = self.axes_images[0].get_extent()
            iviewer = cast('CartesianViewer | StereoViewer', self.iviewer)
            new_extent = iviewer.extent
            # If the extents have changed, that means the detector was
            # interactively moved out of bounds, and we need to relimit.
            if not np.allclose(old_extent, new_extent):
                self.axes_images[0].set_extent(new_extent)
                self.axis.set_xlim(new_extent[0], new_extent[1])
                self.axis.set_ylim(new_extent[2], new_extent[3])
                # Need to update overlays as well. They wouldn't have been
                # drawn in the expanded region yet.
                HexrdConfig().flag_overlay_updates_for_all_materials()
                self.update_overlays()

        # This will only run if we are in polar mode
        self.update_azimuthal_integral_plot()

        # Update the detector borders if we are showing them
        # This will call self.draw_idle()
        self.draw_detector_borders()

        # In polar/stereo mode, the overlays are clipped to the detectors, so
        # they must be re-drawn as well
        if self.mode in (ViewType.polar, ViewType.stereo):
            HexrdConfig().flag_overlay_updates_for_all_materials()
            self.update_overlays()

    def export_current_plot(self, filename: str) -> None:
        allowed_view_types = [
            ViewType.cartesian,
            ViewType.polar,
            ViewType.stereo,
        ]
        if self.mode not in allowed_view_types:
            msg = f'View mode not implemented: {self.mode}. Cannot export.'
            raise NotImplementedError(msg)

        if not self.iviewer:
            raise Exception('No iviewer. Cannot export')

        iviewer = cast('PolarViewer | CartesianViewer | StereoViewer', self.iviewer)
        iviewer.write_image(filename)

    def create_waterfall_plot(self) -> None:
        if self.mode != ViewType.polar:
            msg = 'Cannot create waterfall plot if we are not in polar mode'
            raise Exception(msg)

        if not self.iviewer:
            msg = 'Cannot create waterfall plot without an iviewer'
            raise Exception(msg)

        if self._waterfall_plot_dialog is not None:
            self._waterfall_plot_dialog.hide()
            self._waterfall_plot_dialog = None

        # Determine the number of lineouts
        num_lineouts = HexrdConfig().imageseries_length

        # Display a progress dialog indicating that we are
        # generating intensities...
        progress = QProgressDialog(
            'Generating azimuthal lineouts...',
            '',
            0,
            num_lineouts,
            self,
        )
        progress.setWindowTitle('HEXRD')
        progress.setValue(1)

        # No close button in the corner
        flags = progress.windowFlags()
        progress.setWindowFlags(
            (flags | Qt.WindowType.CustomizeWindowHint)
            & ~Qt.WindowType.WindowCloseButtonHint
        )

        self._create_waterfall_progress = progress

        # Compute azimuthal lineouts in a background thread
        worker = AsyncWorker(self._create_waterfall_lineouts)
        self.thread_pool.start(worker)
        self._latest_compute_view_worker = worker

        def on_finished() -> None:
            progress.reject()

        # Get the results and close the progress dialog when finished
        worker.signals.result.connect(self._finish_create_waterfall)
        worker.signals.finished.connect(on_finished)

        progress.exec()

    def _update_waterfall_plot_progress_slot(self) -> None:
        progress = self._create_waterfall_progress
        if progress is None:
            return

        progress.setValue(progress.value() + 1)

    def _create_waterfall_lineouts(self) -> list[np.ndarray | None]:
        # Determine the number of lineouts
        num_lineouts = HexrdConfig().imageseries_length
        lineouts: list[np.ndarray | None] = [None] * num_lineouts

        # We can already compute the lineout for the current frame
        current_idx = HexrdConfig().current_imageseries_idx
        lineouts[current_idx] = self.compute_azimuthal_integral_sum()

        # Make a deep copy of the iviewer, since we will modify it
        iviewer = cast('PolarViewer', copy.deepcopy(self.iviewer))
        assert iviewer.pv is not None

        # Now generate the lineouts for the other frames
        for i in range(num_lineouts):
            if i == current_idx:
                # We already generated this one
                continue

            # Create the new imageseries dict
            HexrdConfig().current_imageseries_idx = i
            try:
                new_images_dict = HexrdConfig().images_dict
            finally:
                # Always restore the previous index
                HexrdConfig().current_imageseries_idx = current_idx

            # Now force the image dict to change
            iviewer.pv.images_dict = new_images_dict

            # Generate the new image
            iviewer.pv.warp_all_images()

            # Grab the new image
            polar_img = iviewer.img
            if HexrdConfig().polar_apply_scaling_to_lineout:
                # Apply the transform
                polar_img = self.transform(polar_img)

            # Invalidate any skipped detectors
            polar_img = self._invalidate_skipped_detectors(polar_img)

            # Compute the integration
            lineouts[i] = self._compute_azimuthal_integral_sum(polar_img)

            # The progress must be updated in the GUI thread. Otherwise,
            # it will crash on Mac.
            self._update_waterfall_plot_progress.emit()

        return lineouts

    def _finish_create_waterfall(self, lineouts: list[np.ndarray | None]) -> None:
        # Now create the waterfall plot dialog with the lineouts
        # Create a matplotlib figure and set up everything
        figure = plt.figure()
        ax = figure.add_subplot()

        # Grab tth
        assert self.iviewer is not None
        polar_iviewer = cast('PolarViewer', self.iviewer)
        angular_grid = polar_iviewer.angular_grid
        tth = np.degrees(angular_grid[1][0])
        line_data = [
            (tth, np.ma.MaskedArray(lineout).filled(np.nan)) for lineout in lineouts
        ]

        # Set the labels
        ax.set_xlabel(self.polar_xlabel, **self.label_kwargs)
        ax.set_ylabel(r'Azimuthal Average', **self.label_kwargs_polar_y)

        # Set up the same azimuthal axes parameters as the polar view
        self._setup_polar_axis(ax)

        # Disable the tick labels
        ax.set_yticklabels([])

        # Now create and show the waterfall plot
        dialog = WaterfallPlotDialog(ax, line_data)
        dialog.show()
        self._waterfall_plot_dialog = dialog

    def export_to_maud(self, filename: str) -> None:
        if self.mode != ViewType.polar:
            msg = 'Must be in polar mode. Cannot export.'
            raise Exception(msg)

        if not self.iviewer:
            raise Exception('No iviewer. Cannot export')

        polar_iviewer = cast('PolarViewer', self.iviewer)
        polar_iviewer.write_maud(filename)

    def _polar_reset_needed(self, new_polar_config: dict) -> bool:
        # If any of the entries on this list were changed, a reset is needed
        reset_needed_list = [
            'pixel_size_tth',
            'pixel_size_eta',
            'tth_min',
            'tth_max',
            'eta_min',
            'eta_max',
        ]

        for key in reset_needed_list:
            if self.polar_res_config[key] != new_polar_config[key]:
                return True

        return False

    def polar_show_snip1d(self) -> None:
        if self.mode != ViewType.polar:
            print('snip1d may only be shown in polar mode!')
            return

        if self.iviewer is None:
            print('No instrument viewer! Cannot generate snip1d!')
            return

        polar_iviewer = cast('PolarViewer', self.iviewer)

        if polar_iviewer.img is None:
            print('No image! Cannot generate snip1d!')
            return

        extent = polar_iviewer._extent

        if polar_iviewer.snip_background is not None:
            background = polar_iviewer.snip_background
        else:
            # We have to run it ourselves...
            assert polar_iviewer.raw_img is not None
            img = polar_iviewer.raw_img.data

            no_nan_methods = [utils.SnipAlgorithmType.Fast_SNIP_1D]
            if HexrdConfig().polar_snip1d_algorithm not in no_nan_methods:
                img[polar_iviewer.warp_mask] = np.nan

            background = utils.run_snip1d(img)

        self._snip_viewer_dialog = SnipViewerDialog(background, extent)
        self._snip_viewer_dialog.show()

    def update_mask_boundaries(self, axis: Axes) -> None:
        # Update is a clear followed by a draw
        self.clear_mask_boundaries()
        self.draw_mask_boundaries(axis)

    def clear_mask_boundaries(self) -> None:
        for artist in self._mask_boundary_artists:
            remove_artist(artist)

        self._mask_boundary_artists.clear()

    def update_mask_highlights(self, axis: Axes) -> None:
        # Update is a clear followed by a draw
        self.clear_mask_highlights()
        self.highlight_masks(axis)

    def clear_mask_highlights(self) -> None:
        self.remove_all_mask_highlight_artists()

    def get_mask_verts(
        self, visible_attr: str, det: str | None = None
    ) -> list[np.ndarray]:
        # Create an instrument once that we will re-use
        instr = create_view_hedm_instrument()
        all_verts = []
        options = {
            'boundaries': MaskManager().visible_boundaries,
            'highlights': MaskManager().visible_highlights,
        }
        for name in options[visible_attr]:
            mask = MaskManager().masks[name]
            verts = None
            if self.mode == ViewType.raw:
                if HexrdConfig().stitch_raw_roi_images:
                    assert self.iviewer is not None
                    raw_iviewer_ = cast('RawViewer', self.iviewer)
                    # Find masks to keep
                    dets_to_keep = raw_iviewer_.roi_info['groups'][det]
                    masks_to_keep = []
                    for k, v in mask.data:
                        if k in dets_to_keep:
                            masks_to_keep.append((k, v))

                    # Convert the vertices to their stitched versions.
                    verts = []
                    for k, v in masks_to_keep:
                        ij, _ = raw_iviewer_.raw_to_stitched(v[:, [1, 0]], k)
                        verts.append(ij[:, [1, 0]])
                else:
                    # Do not try to draw boundaries for threshold masks
                    if mask.type != MaskType.threshold:
                        verts = [v for k, v in mask.data if k == det]
            elif self.mode == ViewType.polar or self.mode == ViewType.stereo:
                # Do not try to draw boundaries for threshold masks
                if mask.type != MaskType.threshold:
                    # Do not apply tth distortion for the pinhole mask
                    apply_tth_distortion = mask.type != MaskType.pinhole
                    if self.mode == ViewType.polar and hasattr(self.iviewer, 'pv'):
                        polar_iviewer = cast('PolarViewer', self.iviewer)
                        pv = polar_iviewer.pv
                        polar_mask = pv.create_polar_mask_from_raw_data(
                            mask.data,
                            apply_tth_distortion=apply_tth_distortion,
                        )
                        contours = measure.find_contours(~polar_mask)
                        verts = []
                        for contour in contours:
                            rows, cols = contour[:, 0], contour[:, 1]
                            tth = (
                                np.degrees(pv.tth_min)
                                + (cols + 0.5) * pv.tth_pixel_size
                            )
                            eta = (
                                np.degrees(pv.eta_min)
                                + (rows + 0.5) * pv.eta_pixel_size
                            )
                            verts.append(np.column_stack([tth, eta]))
                    else:
                        verts = create_polar_line_data_from_raw(
                            instr,
                            mask.data,
                            apply_tth_distortion=apply_tth_distortion,
                        )
                        if self.mode == ViewType.polar:
                            for i, vert in enumerate(verts):
                                eta_diff = np.abs(np.diff(vert[:, 1]))
                                delta_eta_est = np.nanmedian(eta_diff)
                                tolerance = delta_eta_est * 10
                                (big_gaps,) = np.nonzero(eta_diff > tolerance)
                                verts[i] = np.insert(
                                    vert,
                                    big_gaps + 1,
                                    np.nan,
                                    axis=0,
                                )

                    if self.mode == ViewType.stereo:
                        # Now convert from polar to stereo
                        assert self.iviewer is not None
                        stereo_iviewer = cast('StereoViewer', self.iviewer)
                        for i, vert in enumerate(verts):
                            verts[i] = angles_to_stereo(
                                np.radians(vert),
                                stereo_iviewer.instr_pv,
                                HexrdConfig().stereo_size,
                            )

            if not verts:
                continue

            # Add nans so they split up in their drawing
            all_verts.append(
                np.vstack([np.vstack((x, (np.nan, np.nan))) for x in verts])
            )

        return all_verts

    def draw_mask_boundaries(self, axis: Axes, det: str | None = None) -> None:
        all_verts = self.get_mask_verts('boundaries', det)
        if not all_verts:
            return

        kwargs: dict[str, Any] = {
            'lw': MaskManager().boundary_width,
            'ls': MaskManager().boundary_style,
            'color': MaskManager().boundary_color,
        }
        self._mask_boundary_artists += axis.plot(
            *np.vstack(all_verts).T,
            **kwargs,
        )

    def highlight_masks(self, axis: Axes, det: str | None = None) -> None:
        # Don't update the blit manager here, so we can better control
        # it elsewhere
        if self._highlight_masks_polar(axis):
            return

        all_verts = self.get_mask_verts('highlights', det)
        if not all_verts:
            return

        polygon_kwargs: dict[str, Any] = {
            'facecolor': MaskManager().highlight_color,
            'alpha': MaskManager().highlight_opacity,
            'edgecolor': 'none',
            'fill': True,
        }

        highlight_artists = self.mask_highlight_artists.setdefault(det or 'default', [])

        for vert in all_verts:
            polygon = Polygon(vert, **polygon_kwargs)
            polygon.set_animated(True)
            axis.add_patch(polygon)
            highlight_artists.append(polygon)

    def _highlight_masks_polar(self, axis: Axes) -> bool:
        """Overlay polar mask highlights as an RGBA image.

        Returns True if handled (polar mode with PolarView available),
        False to fall back to polygon-based highlighting.
        """
        if self.mode != ViewType.polar or not hasattr(self.iviewer, 'pv'):
            return False

        polar_iviewer = cast('PolarViewer', self.iviewer)
        pv = polar_iviewer.pv

        visible = MaskManager().visible_highlights
        if not visible:
            return True
        combined_mask = np.ones(pv.shape, dtype=bool)
        for name in visible:
            mask = MaskManager().masks[name]
            if mask.type == MaskType.threshold:
                continue
            apply_tth_distortion = mask.type != MaskType.pinhole
            polar_mask = pv.create_polar_mask_from_raw_data(
                mask.data,
                apply_tth_distortion=apply_tth_distortion,
            )
            combined_mask &= polar_mask

        masked_pixels = ~combined_mask
        if not masked_pixels.any():
            return True

        rgba = to_rgba(MaskManager().highlight_color)
        overlay = np.zeros((*pv.shape, 4), dtype=np.float32)
        overlay[masked_pixels] = rgba
        overlay[masked_pixels, 3] = MaskManager().highlight_opacity

        extent = tuple(np.degrees(pv.extent))
        # Use aspect='auto' to match the main polar image. Otherwise, imshow
        # would reset the axis aspect to 'equal' and resize the canvas.
        im = axis.imshow(overlay, extent=extent, interpolation='none', aspect='auto')
        im.set_animated(True)
        # Keep it invisible to the normal draw so it isn't baked into the blit
        # background (matplotlib does not skip animated *images* during a draw).
        # BlitManager.draw_all_artists() makes it visible only while blitting.
        im.set_visible(False)

        highlight_artists = self.mask_highlight_artists.setdefault('default', [])
        highlight_artists.append(im)
        return True

    def remove_all_mask_highlight_artists(self) -> None:
        self.blit_manager.remove_artists('mask_highlights')
        self.blit_manager.artists['mask_highlights'] = {}

    def remove_mask_highlight_artists(self, key: str) -> None:
        self.blit_manager.remove_artists('mask_highlights', key)


class PolarXAxisTickLocator(AutoLocator):
    """Subclass the tick locator so we can modify its behavior

    We will modify any value ranges provided so that the current x-axis type
    provides nice looking ticks.

    For instance, for Q, we want to see `1, 2, 3, 4, ...`.
    """

    def __init__(self, canvas: 'ImageCanvas', *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._hexrdgui_canvas = canvas

    def tick_values(  # type: ignore[override]
        self, vmin: float, vmax: float
    ) -> np.ndarray:
        canvas = self._hexrdgui_canvas
        # Convert to our current x type
        vmin, vmax = canvas.polar_tth_to_x_type([vmin, vmax])
        # Get the tick values for our x type range
        values = super().tick_values(vmin, vmax)
        # Convert back to tth
        return np.asarray(canvas.polar_x_type_to_tth(values))


class PolarXAxisMinorTickLocator(AutoMinorLocator):
    """Subclass the tick locator so we can modify its behavior

    We will modify any value ranges provided so that the current x-axis type
    provides nice looking ticks.

    For instance, for Q, we want to space minor ticks non-linearly between
    major ticks
    """

    ndivs: int | str | None  # type: ignore[assignment]

    def __init__(self, canvas: 'ImageCanvas', *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._hexrdgui_canvas = canvas

    def __call__(self) -> np.ndarray:  # type: ignore[override]
        canvas = self._hexrdgui_canvas
        if self.axis.get_scale() == 'log':  # type: ignore[union-attr]
            logging.warning(
                'PolarXAxisMinorTickLocator does not work on logarithmic scales'
            )
            return np.array([])

        majorlocs = np.unique(self.axis.get_majorticklocs())  # type: ignore[union-attr]
        if len(majorlocs) < 2:
            # Need at least two major ticks to find minor tick
            # locations.
            return np.array([])

        # Convert to our current x type
        majorlocs = canvas.polar_tth_to_x_type(majorlocs)
        majorstep = majorlocs[1] - majorlocs[0]

        if self.ndivs is None:
            self.ndivs = mpl.rcParams[  # type: ignore[assignment]
                (
                    'ytick.minor.ndivs'
                    if self.axis.axis_name == 'y'  # type: ignore[union-attr]
                    else 'xtick.minor.ndivs'
                )
            ]  # for x and z axis

        if self.ndivs == 'auto':
            majorstep_mantissa = 10 ** (np.log10(majorstep) % 1)
            if np.isclose(majorstep_mantissa, [1, 2.5, 5, 10]).any():
                ndivs = 5
            else:
                ndivs = 4
        else:
            ndivs = int(self.ndivs)

        minorstep = majorstep / ndivs

        vmin, vmax = sorted(self.axis.get_view_interval())  # type: ignore[union-attr]
        # Convert to our current x type
        vmin, vmax = canvas.polar_tth_to_x_type([vmin, vmax])
        t0 = majorlocs[0]
        tmin = round((vmin - t0) / minorstep)
        tmax = round((vmax - t0) / minorstep) + 1
        locs = (np.arange(tmin, tmax) * minorstep) + t0

        # Convert back to tth
        locs = canvas.polar_x_type_to_tth(locs)

        return self.raise_if_exceeds(locs)  # type: ignore[return-value]


class PolarXAxisFormatter(FuncFormatter):
    """Subclass the func formatter so we can keep the default formatter in sync

    If any settings are modified on the func formatter, modify the settings on
    the default formatter as well.
    """

    def __init__(
        self,
        default_formatter: Formatter,
        func: Callable[[float, int | None], str],
    ) -> None:
        super().__init__(func)
        self.default_formatter = default_formatter

    def set_locs(self, locs: np.ndarray) -> None:  # type: ignore[override]
        # Make sure the default formatter is updated as well
        self.default_formatter.set_locs(locs)  # type: ignore[arg-type]
        super().set_locs(locs)  # type: ignore[arg-type]


def transform_from_plain_cartesian_func(mode: str) -> Callable:
    # Get a function to transform from plain cartesian coordinates
    # to whatever type of view we are in.

    # The functions all have arguments like the following:
    # xys, panel, iviewer

    def to_pixels(xys: np.ndarray, panel: Detector, iviewer: IViewer) -> np.ndarray:
        return cart_to_pixels(xys, panel)

    def transform_cart(
        xys: np.ndarray, panel: Detector, iviewer: IViewer
    ) -> np.ndarray:
        dplane = iviewer.dplane  # type: ignore[union-attr]
        return panel.map_to_plane(xys, dplane.rmat, dplane.tvec)

    def to_angles(xys: np.ndarray, panel: Detector, iviewer: IViewer) -> np.ndarray:
        kwargs = {
            'xys': xys,
            'panel': panel,
            'eta_period': HexrdConfig().polar_res_eta_period,
            'tvec_s': iviewer.instr.tvec,
        }
        return cart_to_angles(**kwargs)

    def to_stereo(xys: np.ndarray, panel: Detector, iviewer: IViewer) -> np.ndarray:
        # First convert to angles, then to stereo from there
        angs = np.radians(to_angles(xys, panel, iviewer))
        return angles_to_stereo(
            angs,
            iviewer.instr,
            HexrdConfig().stereo_size,
        )

    funcs = {
        ViewType.raw: to_pixels,
        ViewType.cartesian: transform_cart,
        ViewType.polar: to_angles,
        ViewType.stereo: to_stereo,
    }

    if mode not in funcs:
        raise Exception(f'Unknown mode: {mode}')

    return funcs[mode]
