import pytest

from tg_mpv.server import RangeNotSatisfiable, parse_range_header

SIZE = 1_000_000  # 1,000,000 bytes


def test_range_open_ended():
    start, end = parse_range_header("bytes=0-", SIZE)
    assert (start, end) == (0, SIZE)


def test_range_bounded():
    start, end = parse_range_header("bytes=100-200", SIZE)
    # inclusive 100..200 -> half-open [100, 201)
    assert (start, end) == (100, 201)


def test_range_suffix():
    start, end = parse_range_header("bytes=-500", SIZE)
    assert (start, end) == (SIZE - 500, SIZE)


def test_range_suffix_larger_than_file():
    start, end = parse_range_header("bytes=-5000000", SIZE)
    assert (start, end) == (0, SIZE)


def test_range_mid_file_to_end():
    start, end = parse_range_header("bytes=500000-", SIZE)
    assert (start, end) == (500000, SIZE)


def test_range_end_clamped_to_size():
    start, end = parse_range_header(f"bytes=0-{SIZE + 1000}", SIZE)
    assert (start, end) == (0, SIZE)


@pytest.mark.parametrize(
    "header",
    [
        "bytes=",
        "bytes=abc-100",
        "bytes=100-abc",
        "notbytes=0-100",
        "",
        "bytes=-",
    ],
)
def test_invalid_ranges_raise_value_error(header):
    with pytest.raises(ValueError):
        parse_range_header(header, SIZE)


def test_out_of_bounds_start_raises_range_not_satisfiable():
    with pytest.raises(RangeNotSatisfiable):
        parse_range_header(f"bytes={SIZE + 100}-", SIZE)


def test_start_after_end_raises_range_not_satisfiable():
    with pytest.raises(RangeNotSatisfiable):
        parse_range_header("bytes=500-100", SIZE)


def test_empty_resource_raises_range_not_satisfiable():
    with pytest.raises(RangeNotSatisfiable):
        parse_range_header("bytes=0-100", 0)


def test_negative_start_raises_value_error_or_not_satisfiable():
    # "-100-200" is not a valid header per RFC syntax; int() succeeds on
    # "-100" only via the suffix form (start_s == ""), so a literal
    # negative start like this is malformed.
    with pytest.raises((ValueError, RangeNotSatisfiable)):
        parse_range_header("bytes=--100", SIZE)
