"""evallab/report/stats.py: the Wilson interval."""

import pytest

from evallab.report.stats import wilson


@pytest.mark.parametrize("k,n,low,high", [
    (0, 30, 0.0, 0.1135), (30, 30, 0.8865, 1.0), (15, 30, 0.3315, 0.6685), (0, 3, 0.0, 0.5615), (3, 3, 0.4385, 1.0),
])
def test_wilson_matches_known_values(k, n, low, high):
    got_low, got_high = wilson(k, n)
    assert (round(got_low, 4), round(got_high, 4)) == (low, high)


def test_wilson_with_no_data_says_nothing():
    assert wilson(0, 0) == (0.0, 1.0)


@pytest.mark.parametrize("n", [1, 5, 30, 100])
def test_wilson_stays_inside_zero_and_one_and_contains_the_estimate(n):
    for k in range(n + 1):
        low, high = wilson(k, n)
        assert 0.0 <= low <= k / n <= high <= 1.0


def test_a_larger_sample_gives_a_narrower_interval():
    widths = [wilson(n // 2, n)[1] - wilson(n // 2, n)[0] for n in (10, 30, 100)]
    assert widths == sorted(widths, reverse=True)
