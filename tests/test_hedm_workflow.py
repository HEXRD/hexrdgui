"""
Full HEDM workflow integration test.

Exercises the complete pipeline:
  1. Load state file (roi_dexelas_hedm.h5)
  2. Load NPZ images
  3. Run indexing (generate eta-omega maps, find orientations, cluster)
  4. Verify indexing results (3 grains)
  5. Run fit grains with min structure factor filtering
  6. Verify fit grains results
  7. Export grains table and workflow
  8. Run CLI hexrd fit-grains on exported workflow
  9. Compare GUI and CLI results

Run with:
    cd hexrdgui/tests && python -m pytest test_hedm_workflow.py -v -s
"""

import subprocess
from pathlib import Path

import numpy as np
import pytest
import yaml

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication
from pytestqt.qtbot import QtBot

from hexrd.hedm.experiment import SeedSearch
from hexrd.hedm.find_orientations import _find_peaks, find_orientations
import hexrd.hedm.find_orientations as orientation_workflow

from hexrdgui.hexrd_config import HexrdConfig
from hexrdgui.indexing.create_config import create_indexing_config
from hexrdgui.indexing.indexing_results_dialog import IndexingResultsDialog
from hexrdgui.main_window import MainWindow

from utils import select_files_when_asked


@pytest.fixture
def dexelas_hedm_path(example_repo_path: Path) -> Path:
    return example_repo_path / 'state_examples' / 'Dexelas_HEDM'


@pytest.mark.parametrize(
    'use_estimate,filter_setting', [(False, False), (False, 1.5), (True, False)]
)
def test_hedm_full_workflow(
    qtbot: QtBot,
    main_window: MainWindow,
    message_boxes: list[str],
    dexelas_hedm_path: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    use_estimate: bool,
    filter_setting: bool | float,
) -> None:
    # ── paths ──────────────────────────────────────────────────────────
    state_file = dexelas_hedm_path / 'roi_dexelas_hedm.h5'
    npz1 = dexelas_hedm_path / 'mruby-0129_000004_ff1_000012-cachefile.npz'
    npz2 = dexelas_hedm_path / 'mruby-0129_000004_ff2_000012-cachefile.npz'

    for p in (state_file, npz1, npz2):
        assert p.exists(), f'Missing test file: {p}'

    # ── Step A: load state file ────────────────────────────────────────
    main_window.load_state_file(state_file)
    QApplication.processEvents()

    # Verify detectors were loaded (ROI config has 8 sub-panel detectors)
    detectors = HexrdConfig().detectors
    assert len(detectors) == 8

    # Override working_dir so it exists in CI
    HexrdConfig().working_dir = str(tmp_path)
    HexrdConfig().indexing_config['working_dir'] = str(tmp_path)

    # ── Step B: load NPZ images ────────────────────────────────────────
    def is_dummy_data() -> bool:
        for ims in HexrdConfig().imageseries_dict.values():
            if len(ims) != 1 or not np.all(ims[0] == 1):
                return False
        return True

    assert is_dummy_data()

    load_panel = main_window.simple_image_series_dialog
    with select_files_when_asked([str(npz1), str(npz2)]):
        qtbot.mouseClick(load_panel.ui.image_files, Qt.MouseButton.LeftButton)

    qtbot.mouseClick(load_panel.ui.read, Qt.MouseButton.LeftButton)
    QApplication.processEvents()

    assert not is_dummy_data()

    # ── Step C: trigger indexing ───────────────────────────────────────
    main_window.on_action_run_indexing_triggered()
    runner = main_window._indexing_runner

    # ── Step D: accept OmeMapsSelectDialog (generate maps) ─────────────
    dialog = runner.ome_maps_select_dialog
    assert dialog is not None
    # The state file should have set method to 'generate'
    assert dialog.method_name == 'generate'
    dialog.ui.accept()

    # After accept, ome maps are generated asynchronously via
    # progress_dialog.exec() which runs a nested event loop.
    # When the worker finishes, the progress dialog closes, and
    # view_ome_maps() is called, creating OmeMapsViewerDialog.
    QApplication.processEvents()

    # ── Step E: accept OmeMapsViewerDialog (run find-orientations) ─────
    dialog = runner.ome_maps_viewer_dialog
    assert dialog is not None
    dialog.filter_maps = filter_setting
    dialog.filter_modified()
    dialog.ui.accept()

    # This triggers fiber generation, scoring, and clustering via
    # progress_dialog.exec().  When done, confirm_indexing_results()
    # creates IndexingResultsDialog.
    QApplication.processEvents()

    # ── Step F: verify indexing results ────────────────────────────────
    assert runner.grains_table is not None
    num_grains = runner.grains_table.shape[0]
    print(f'\nIndexing found {num_grains} grains')
    assert num_grains == 3, f'Expected 3 grains, got {num_grains}'

    # Compare the staged GUI pipeline with the library's complete workflow
    # using the same in-memory inputs, before fitting changes exclusions.
    experiment = create_indexing_config()
    experiment.config['find_orientations']['orientation_maps']['file'] = str(
        tmp_path / 'reference-maps.npz'
    )
    with monkeypatch.context() as patch:
        patch.setattr(
            orientation_workflow,
            '_cache_dir',
            lambda experiment: str(tmp_path / 'reference-cache'),
        )
        reference = find_orientations(experiment)
    np.testing.assert_array_equal(runner.qfib, reference.test_orientations)
    np.testing.assert_array_equal(runner.completeness, reference.completeness)
    np.testing.assert_array_equal(runner.qbar, reference.grain_orientations)

    # Print grain orientations for reference
    for grain in runner.grains_table:
        print(f'  grain {int(grain[0])}: exp_map_c = {grain[3:6]}')

    # ── Step G: accept IndexingResultsDialog → start fit grains ────────
    indexing_dialog = runner.indexing_results_dialog
    assert indexing_dialog is not None

    # Leaving a grain out of the table should leave more of the labeled
    # spots unindexed, which is what this diagnostic is meant to reveal.
    def unindexed_spots(dialog: IndexingResultsDialog) -> tuple[np.ndarray, int]:
        dialog.ui.show_unindexed_spots.setChecked(True)
        return dialog.cached_unindexed_spots[dialog.current_hkl]

    unindexed, num_labeled = unindexed_spots(indexing_dialog)
    missing_grain_dialog = IndexingResultsDialog(
        runner.ome_maps, runner.grains_table[1:]
    )
    qtbot.addWidget(missing_grain_dialog.ui)
    missing_unindexed, missing_num_labeled = unindexed_spots(missing_grain_dialog)
    print(f'Unindexed spots: {len(unindexed)} of {num_labeled}, ', end='')
    print(f'{len(missing_unindexed)} without grain 0')
    assert num_labeled > 0
    assert missing_num_labeled == num_labeled
    assert len(missing_unindexed) > len(unindexed)
    assert set(map(tuple, unindexed)) <= set(map(tuple, missing_unindexed))
    label = indexing_dialog.ui.unindexed_spots_label.text()
    expected_label = f'{len(unindexed)} of {num_labeled} labeled spots unindexed'
    assert label == f'{expected_label} ({len(unindexed) / num_labeled:.1%})'

    # The labels should be the peaks that the seed search found on the maps
    # it indexed, even with another method's defaults merged into the
    # config, as happens when the settings are loaded at startup.
    find_orientations_config = HexrdConfig().indexing_config['find_orientations']
    seed_search = SeedSearch.from_dict(find_orientations_config['seed_search'], 0.5)
    maps = runner.orientation_maps
    num_spots, coms = _find_peaks(maps.ring_maps[0].copy(), seed_search)
    coms = coms[:num_spots]
    omes = maps.omega_edges[0] + (0.5 + coms[:, 0]) * (maps.omegas[1] - maps.omegas[0])
    etas = maps.eta_edges[0] + (0.5 + coms[:, 1]) * maps.eta_step
    expected = np.degrees(np.column_stack((etas, omes)))

    method = find_orientations_config['seed_search']['method']
    other_method = next(x for x in ('label', 'blob_log') if x not in method)
    method[other_method] = {}
    labeled = missing_grain_dialog.generate_labeled_spots()
    del method[other_method]
    assert len(labeled) == num_labeled
    np.testing.assert_allclose((labeled - expected + 180) % 360 - 180, 0, atol=1e-8)

    indexing_dialog.ui.accept()
    QApplication.processEvents()

    fit_runner = runner._fit_grains_runner
    assert fit_runner is not None

    # ── Step H: configure FitGrainsOptionsDialog ───────────────────────
    options_dialog = fit_runner.fit_grains_options_dialog
    assert options_dialog is not None

    # Apply minimum structure factor threshold of 5
    options_dialog.ui.min_sfac_value.setValue(5.0)
    options_dialog.apply_min_sfac_to_hkls()
    QApplication.processEvents()

    # ── Step I: click "Fit Grains" (accept options dialog) ─────────────
    # Applying min sfac excludes [0,0,6], which was an active HKL, so
    # validate() warns that it will re-enable those HKLs. The `message_boxes`
    # fixture recorded it rather than showing it; consume it.
    options_dialog.ui.accept()

    (hkl_warning,) = message_boxes
    assert 'Active HKLs' in hkl_warning and '[0, 0, 6]' in hkl_warning
    message_boxes.clear()

    # fit_grains runs asynchronously via progress_dialog.exec().
    # On completion, fit_grains_finished() → view_fit_grains_results()
    QApplication.processEvents()

    # ── Step J: verify fit grains results ──────────────────────────────
    gui_grains_table = fit_runner.result_grains_table
    assert gui_grains_table is not None
    assert gui_grains_table.shape[0] == 3
    assert gui_grains_table.shape[1] == 21

    print('\nFit grains results:')
    for grain in gui_grains_table:
        print(f'  grain {int(grain[0])}:')
        print(f'    completeness = {grain[1]:.4f}')
        print(f'    chi2         = {grain[2]:.6f}')
        print(f'    exp_map_c    = {grain[3:6]}')
        print(f'    tvec         = {grain[6:9]}')

    # Basic sanity checks
    completeness = gui_grains_table[:, 1]
    assert np.all(completeness > 0), 'All completeness values should be > 0'

    chi_squared = gui_grains_table[:, 2]
    assert np.all(chi_squared >= 0), 'All chi2 values should be >= 0'

    # ── Step K: export grains table ────────────────────────────────────
    results_dialog = fit_runner.fit_grains_results_dialog
    assert results_dialog is not None

    grains_out_path = tmp_path / 'gui_grains.out'
    with select_files_when_asked(str(grains_out_path)):
        results_dialog.on_export_button_pressed()

    assert grains_out_path.exists(), 'Grains export file was not created'
    gui_grains_from_file = np.loadtxt(str(grains_out_path), ndmin=2)
    # Text serialization introduces small rounding (up to ~1e-6)
    np.testing.assert_allclose(gui_grains_from_file, gui_grains_table, atol=1e-6)

    # ── Step L: export full workflow ───────────────────────────────────
    workflow_dir = tmp_path / 'workflow'
    workflow_dir.mkdir()
    estimate = workflow_dir / 'initial-grains.out'
    estimate.write_text('existing grain estimates\n')
    with select_files_when_asked(str(workflow_dir)):
        # The message-box fixture declines overwrites. This newly exported
        # file must receive the same protection as the existing workflow files.
        results_dialog.on_export_workflow_clicked()
    (overwrite_warning,) = message_boxes
    # The recorded text is a repr, so Windows backslashes are doubled
    assert repr(str(estimate))[1:-1] in overwrite_warning
    message_boxes.clear()
    assert estimate.read_text() == 'existing grain estimates\n'
    assert not (workflow_dir / 'workflow.yml').exists()
    estimate.unlink()

    with select_files_when_asked(str(workflow_dir)):
        results_dialog.on_export_workflow_clicked()

    QApplication.processEvents()

    # Verify expected workflow files exist
    expected_files = [
        'workflow.yml',
        'materials.h5',
        'instrument.hexrd',
        'initial-grains.out',
    ]
    for f in expected_files:
        assert (workflow_dir / f).exists(), f'Missing workflow file: {f}'

    # At least some detector NPZ files should be exported
    det_npz_files = list(workflow_dir.glob('*.npz'))
    assert len(det_npz_files) > 0, 'No detector NPZ files were exported'

    # ── Step M: modify workflow.yml to point to original images ────────
    # The exported workflow already uses group-level entries (ff1, ff2)
    # with ROIs preserved in the instrument config.  Just update the
    # file paths from the exported NPZs to the original monolith files.
    with open(workflow_dir / 'workflow.yml') as f:
        config = yaml.safe_load(f)

    assert config['fit_grains'].get('estimate') is None
    if use_estimate:
        config['fit_grains']['estimate'] = 'initial-grains.out'
    np.testing.assert_allclose(
        np.loadtxt(workflow_dir / 'initial-grains.out', ndmin=2),
        fit_runner.grains_table,
        atol=1e-6,
    )

    group_to_npz = {
        'ff1': str(npz1),
        'ff2': str(npz2),
    }
    for entry in config['image_series']['data']:
        panel = entry['panel']
        entry['file'] = group_to_npz[panel]

    with open(workflow_dir / 'workflow.yml', 'w') as f:
        yaml.dump(config, f)

    # ── Step N: run CLI hexrd fit-grains ───────────────────────────────
    result = subprocess.run(
        ['hexrd', 'fit-grains', str(workflow_dir / 'workflow.yml')],
        cwd=str(workflow_dir),
        capture_output=True,
        text=True,
        timeout=600,
    )

    print('\nhexrd fit-grains stdout:')
    print(result.stdout[-2000:] if len(result.stdout) > 2000 else result.stdout)
    if result.returncode != 0:
        print('hexrd fit-grains stderr:')
        print(result.stderr[-2000:] if len(result.stderr) > 2000 else result.stderr)
    assert result.returncode == 0, (
        f'hexrd fit-grains failed with return code {result.returncode}'
    )
    assert '=== end fit-grains ===' in result.stderr
    assert ('running find-orientations' in result.stderr) is not use_estimate

    # ── Step O: parse CLI output and compare with GUI export ───────────
    # Find the grains.out produced by the CLI
    cli_grains_out = find_grains_out(workflow_dir)
    assert cli_grains_out is not None, f'Could not find grains.out in {workflow_dir}'

    cli_grains = np.loadtxt(str(cli_grains_out), ndmin=2)
    assert cli_grains.shape[0] == gui_grains_from_file.shape[0], (
        f'CLI found {cli_grains.shape[0]} grains, '
        f'GUI found {gui_grains_from_file.shape[0]}'
    )

    # Sort both by grain ID for stable comparison
    gui_sorted = gui_grains_from_file[gui_grains_from_file[:, 0].argsort()]
    cli_sorted = cli_grains[cli_grains[:, 0].argsort()]

    # Compare all columns except grain ID (col 0)
    np.testing.assert_allclose(
        cli_sorted[:, 1:],
        gui_sorted[:, 1:],
        atol=1e-4,
        err_msg='CLI and GUI fit-grains results differ beyond tolerance',
    )
    print('\nCLI and GUI results match within tolerance!')


def find_grains_out(base_dir):
    """Search for grains.out file produced by hexrd CLI."""
    # hexrd writes to working_dir/analysis_name/grains.out
    for grains_file in Path(base_dir).rglob('grains.out'):
        return grains_file

    return None
