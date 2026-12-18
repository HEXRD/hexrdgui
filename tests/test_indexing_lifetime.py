"""Workflow ownership, output capture, and fast-worker regressions."""

import copy
import gc
import sys
import weakref

import numpy as np
import pytest
from PySide6.QtCore import QEvent, QSettings
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from hexrdgui.indexing import run as indexing_run
from hexrdgui.indexing.ome_maps_viewer_dialog import OmeMapsViewerDialog
from hexrdgui.main_window import MainWindow
from hexrdgui.messages_widget import MessagesWidget
from hexrdgui.progress_dialog import ProgressDialog

from test_orientation_refactor import map_data as map_data


@pytest.fixture(scope='module')
def app():
    return QApplication.instance() or QApplication([])


def flush_deletions(app):
    # processEvents() alone does not deliver DeferredDelete. A controller's
    # destruction can also schedule its widget for deletion on the next pass.
    for _ in range(2):
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
    gc.collect()


@pytest.fixture
def window(app):
    QSettings().clear()
    window = MainWindow()
    window.confirm_application_close = False
    yield window
    MessagesWidget.STDOUT_CALL_STACK[:] = [sys.__stdout__]
    MessagesWidget.STDERR_CALL_STACK[:] = [sys.__stderr__]
    sys.stdout, sys.stderr = sys.__stdout__, sys.__stderr__
    window.ui.deleteLater()
    window.deleteLater()
    flush_deletions(app)


def test_restarting_indexing_releases_previous_workflow(window, app, map_data):
    initial_stdout = len(MessagesWidget.STDOUT_CALL_STACK)
    initial_stderr = len(MessagesWidget.STDERR_CALL_STACK)
    window.on_action_run_indexing_triggered()

    for _ in range(3):
        runner = window._indexing_runner
        runner.ome_maps = copy.deepcopy(map_data[0])
        runner.qfib = np.ones((4, 32))
        runner.view_ome_maps()
        viewer = runner.ome_maps_viewer_dialog
        arrays = [
            weakref.ref(runner.ome_maps.dataStore),
            weakref.ref(runner.qfib),
            weakref.ref(viewer.raw_data.dataStore),
            weakref.ref(viewer.data.dataStore),
        ]
        viewer_ref = weakref.ref(viewer)
        del viewer

        # The old viewer's deferred show may still be queued when replaced.
        window.on_action_run_indexing_triggered()
        flush_deletions(app)

        assert not isValid(runner)
        assert viewer_ref() is None
        assert all(ref() is None for ref in arrays)
        assert len(window.ui.findChildren(indexing_run.IndexingRunner)) == 1
        assert len(MessagesWidget.STDOUT_CALL_STACK) == initial_stdout
        assert len(MessagesWidget.STDERR_CALL_STACK) == initial_stderr


def test_replacing_viewer_keeps_current_maps_for_backtracking(window, app, map_data):
    window.on_action_run_indexing_triggered()
    runner = window._indexing_runner
    runner.ome_maps = map_data[0]
    runner.view_ome_maps()
    previous_data = weakref.ref(runner.ome_maps_viewer_dialog.raw_data.dataStore)

    runner.view_ome_maps()
    flush_deletions(app)

    assert previous_data() is None
    assert runner.ome_maps is map_data[0]
    assert len(runner.findChildren(OmeMapsViewerDialog)) == 1
    np.testing.assert_array_equal(
        runner.ome_maps_viewer_dialog.raw_data.dataStore, map_data[0].dataStore
    )


def test_restarting_fit_grains_releases_spot_data(window, app):
    window.on_action_run_fit_grains_triggered()
    previous = window._grain_fitting_runner
    previous.spots_data = {'panel': np.ones((16, 16))}
    spots = weakref.ref(previous.spots_data['panel'])

    window.on_action_run_fit_grains_triggered()
    flush_deletions(app)

    assert not isValid(previous)
    assert spots() is None
    assert len(window.ui.findChildren(indexing_run.FitGrainsRunner)) == 1


def test_disposing_fit_grains_results_releases_table_data(window, app):
    runner = indexing_run.FitGrainsRunner(parent=window.ui)
    runner.result_grains_table = np.zeros((3, 21))
    runner.result_grains_table[:, 9:12] = 1
    result = weakref.ref(runner.result_grains_table)
    runner.view_fit_grains_results()

    # Keep the custom table view's Python wrapper alive, just as QUiLoader can.
    view = runner.fit_grains_results_dialog.ui.table_view
    runner.dispose()
    flush_deletions(app)

    assert not isValid(view)
    assert view.data_model is None
    assert result() is None


def use_active_capture(monkeypatch):
    # pytest swaps sys.stdout/stderr between fixture setup and the test body.
    # Exercise the application's capture stack with its active writer on top.
    monkeypatch.setattr(sys, 'stdout', MessagesWidget.STDOUT_CALL_STACK[-1])
    monkeypatch.setattr(sys, 'stderr', MessagesWidget.STDERR_CALL_STACK[-1])


def test_releasing_older_output_capture_preserves_newer_capture(
    window, app, monkeypatch
):
    use_active_capture(monkeypatch)
    previous_stdout, previous_stderr = sys.stdout, sys.stderr
    older = MessagesWidget(window.ui)
    newer = MessagesWidget(window.ui)
    try:
        older.release_output()
        assert sys.stdout is newer.stdout_writer
        assert sys.stderr is newer.stderr_writer

        newer.release_output()
        assert sys.stdout is previous_stdout
        assert sys.stderr is previous_stderr
    finally:
        for widget in (older, newer):
            widget.release_output()
            widget.ui.deleteLater()
            widget.deleteLater()
        flush_deletions(app)


@pytest.mark.parametrize('close', ['accept', 'reject', 'hide'])
def test_progress_dialog_captures_output_only_while_visible(
    window, app, close, monkeypatch
):
    use_active_capture(monkeypatch)
    previous_stdout, previous_stderr = sys.stdout, sys.stderr
    dialog = ProgressDialog(window.ui)
    assert sys.stdout is previous_stdout
    assert sys.stderr is previous_stderr
    try:
        # Also cover callers that show the underlying widget directly.
        for _ in range(2):
            dialog.ui.show()
            assert sys.stdout is dialog.messages_widget.stdout_writer
            assert sys.stderr is dialog.messages_widget.stderr_writer
            getattr(dialog, close)()
            assert sys.stdout is previous_stdout
            assert sys.stderr is previous_stderr
    finally:
        dialog.ui.deleteLater()
        dialog.deleteLater()
        flush_deletions(app)


@pytest.mark.parametrize('fail', [False, True])
def test_fit_grains_connects_signals_before_starting(window, monkeypatch, fail):
    runner = indexing_run.FitGrainsRunner(parent=window.ui)
    calls = []

    def fit():
        if fail:
            raise RuntimeError('immediate failure')

    class ImmediatePool:
        def start(self, worker):
            # Force completion before start() returns to expose a late connect.
            worker.run()

    monkeypatch.setattr(
        indexing_run.Runner, 'thread_pool', property(lambda self: ImmediatePool())
    )
    monkeypatch.setattr(runner, 'run_fit_grains', fit)
    monkeypatch.setattr(runner, 'fit_grains_finished', lambda: calls.append('result'))
    monkeypatch.setattr(runner, 'on_async_error', lambda error: calls.append('error'))
    monkeypatch.setattr(runner, 'accept_progress', lambda: calls.append('finished'))
    monkeypatch.setattr(runner.progress_dialog, 'exec', lambda: calls.append('exec'))

    runner.fit_grains_options_accepted()

    assert calls == ['error' if fail else 'result', 'finished', 'exec']
    runner.dispose()


def test_map_viewer_is_constructed_after_progress_closes(window, app, monkeypatch):
    window.on_action_run_indexing_triggered()
    runner = window._indexing_runner
    runner.ome_maps_select_dialog.method_name = 'generate'
    runner.ome_maps_select_dialog.update_config()
    observed = []
    monkeypatch.setattr(indexing_run, 'create_indexing_config', lambda: None)
    monkeypatch.setattr(runner, 'run_eta_ome_maps', lambda config: None)
    monkeypatch.setattr(
        runner,
        'view_ome_maps',
        lambda: observed.append(runner.progress_dialog.ui.isVisible()),
    )

    runner.ome_maps_selected()
    app.processEvents()

    assert observed == [False]
