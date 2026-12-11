import numpy as np

from hexrdgui.indexing.indexing_results_dialog import find_unindexed_spots


def test_find_unindexed_spots() -> None:
    # (eta, omega) in degrees
    predicted = np.array([[179.5, 10.0], [0.0, -179.8]])
    labeled = np.array(
        [
            [-179.7, 10.5],  # within tolerance across the eta branch cut
            [0.5, 179.5],  # within tolerance across the omega branch cut
            [179.5, 12.0],  # omega is outside of the tolerance
            [90.0, 0.0],  # nowhere near a predicted spot
        ]
    )
    tolerances = (1.0, 1.0)

    unindexed = find_unindexed_spots(labeled, predicted, tolerances)
    assert unindexed.tolist() == [False, False, True, True]

    # Nothing is indexed if no spots were predicted
    assert find_unindexed_spots(labeled, np.empty((0, 2)), tolerances).all()
