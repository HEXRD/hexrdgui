from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from hexrd.core.distortion.pixel_map_3d import PixelMap3D
from hexrd.instrument import HEDMInstrument, PlanarDetector
from hexrd.transforms.xfcapi import make_sample_rmat
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from hexrdgui.cal_tree_view import CalTreeItemModel
from hexrdgui.calibration.cartesian_plot import FakeDistortionObject
from hexrdgui.calibration.hedm.calibration_dialog import compute_meas_angs, compute_xyo
from hexrdgui.constants import ViewType
from hexrdgui.hexrd_config import HexrdConfig
from hexrdgui.main_window import MainWindow
from hexrdgui.overlays.powder_overlay import PowderOverlay
from hexrdgui.utils import block_signals


def mapped_instrument(tmp_path: Path) -> HEDMInstrument:
    instr = HEDMInstrument()
    instr.detectors.clear()
    panel = PlanarDetector(
        name='mapped',
        rows=10,
        cols=10,
        pixel_size=(1, 1),
        tvec=[0, 0, -100],
        saturation_level=65535,
    )
    instr.detectors['mapped'] = panel
    instr.chi = -0.02
    instr.tvec = np.array([0.4, 0.1, 0.2])
    y, x = panel.pixel_coords
    path = tmp_path / 'grid.npz'
    PixelMap3D.save(
        path,
        np.stack((x, y, np.ones_like(x)), axis=2),
        pixel_size=(1, 1),
        node_stride=10,
    )
    panel.panel_buffer = x < 4
    panel.distortion = PixelMap3D({'map_file': path})
    return instr


def test_fixed_map_in_instrument_editor(
    main_window: MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instr = mapped_instrument(tmp_path)
    # Named panel buffers survive both file formats.
    from hexrd.core.utils import panel_buffer

    panel = instr.detectors['mapped']
    valid = panel.panel_buffer
    monkeypatch.setattr(panel_buffer, '_load_panel_buffer_from_file', lambda _: valid)
    panel.panel_buffer = 'test-buffer'
    file = tmp_path / 'input.hexrd'
    instr.write_config(file, style='hdf5')
    cfg = HexrdConfig()
    monkeypatch.setitem(cfg.config, 'instrument', cfg.config['instrument'])
    widget = main_window.instrument_form_view_widget
    with block_signals(cfg):
        cfg.load_instrument_config(file, import_raw=True)
        widget.update_gui_from_config()
        assert widget.distortion == 'pixel_map_3d'
        assert widget.num_distortion_params == 0
        model = CalTreeItemModel()
        item = model.root_item
        for key in ('detectors', 'mapped', 'distortion'):
            item = next(x for x in item.child_items if x.data(0) == key)
        assert item.child_count() == 1
        index = model.createIndex(0, 1, item.child(0))
        assert index.data() == 'pixel_map_3d'
        assert not model.flags(index) & Qt.ItemFlag.ItemIsEditable

        params = cfg.detectors['mapped']['distortion']['parameters']
        for suffix in ('.yaml', '.hexrd'):
            out = tmp_path / f'output{suffix}'
            cfg.save_instrument_config(out)
            cfg.load_instrument_config(out, import_raw=True)
            assert cfg.detectors['mapped']['buffer'] == 'test-buffer'
            saved = cfg.detectors['mapped']['distortion']['parameters']
            for key, value in params.items():
                np.testing.assert_array_equal(saved[key], value)

        widget.ui.cal_det_function.setCurrentText('None')
        assert 'distortion' not in cfg.detectors['mapped']


def test_grain_overlay_uses_rotating_centroid(tmp_path: Path) -> None:
    instr = mapped_instrument(tmp_path)
    panel = instr.detectors['mapped']
    ideal = np.array([[1.0, 2.0, 0.0], [-2.0, 1.0, 0.9]])
    grain = np.array([0.0, 0.0, 0.0, 0.7, 0.3, 0.1])
    calibrator = SimpleNamespace(
        instr=instr, grain_params=grain, model=lambda: {'mapped': [ideal.copy()]}
    )
    raw = compute_xyo([calibrator])
    measured = compute_meas_angs([calibrator], raw)['mapped'][0]
    for xy, spot, angles in zip(ideal, raw['mapped'][0], measured):
        rotation = make_sample_rmat(instr.chi, xy[2])
        origin = instr.tvec + rotation @ grain[3:6]
        corrected = panel.apply_distortion(spot[None, :2], origin=origin)
        np.testing.assert_allclose(corrected[0], xy[:2], atol=1e-12)
        expected, _ = panel.cart_to_angles(
            xy[None, :2],
            rmat_s=rotation,
            tvec_s=instr.tvec,
            tvec_c=grain[3:6],
        )
        np.testing.assert_allclose(angles[:2], expected[0], atol=1e-12)


def test_ring_and_cartesian_projection(qapp: QApplication, tmp_path: Path) -> None:
    instr = mapped_instrument(tmp_path)
    panel = instr.detectors['mapped']
    overlay = PowderOverlay(next(iter(HexrdConfig().materials)), tvec=[0.1, 0.2, 0.3])
    overlay.instrument = instr
    rings, _ = overlay.generate_ring_points(
        instr, [0.02], np.linspace(-np.pi, np.pi, 361), panel, ViewType.raw
    )
    raw = panel.pixelToCart(rings[0][:-1, ::-1])
    origin = instr.tvec + make_sample_rmat(instr.chi, 0.0) @ overlay.tvec
    angles, _ = panel.cart_to_angles(raw, tvec_s=origin, apply_distortion=True)
    np.testing.assert_allclose(angles[:, 0], 0.02, atol=1e-12)

    display = PlanarDetector(tvec=[0, 0, -200])
    mapping = FakeDistortionObject(display, instr)
    xy = panel.map_to_plane(
        np.array([[1.0, 2.0], [4.5, 0.0]]),
        display.rmat,
        display.tvec,
        origin=instr.tvec,
    )
    ideal = mapping.apply(xy)
    assert np.isnan(ideal[1]).all()
    assert np.isnan(mapping.apply_inverse(xy)[1]).all()
    np.testing.assert_allclose(mapping.apply_inverse(ideal[:1]), xy[:1], atol=1e-10)
