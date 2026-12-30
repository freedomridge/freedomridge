"""Lock the columnar binary scatter payload format (Part 2 of the embeddings
sample-priority work) — what _embeddings_binary_response packs MUST match what the
frontend's parseEmbeddingsBinary reads, especially the 4-byte alignment of the
columns (Int32Array/Float32Array views require a multiple-of-4 byteOffset).

Pure function, no DB / no async — runs anywhere.
"""

import json
import struct

import numpy as np

from backend.routers.embeddings import _embeddings_binary_response


def _parse(buf: bytes):
    """Mirror frontend parseEmbeddingsBinary."""
    header_len = struct.unpack_from("<I", buf, 0)[0]
    assert (4 + header_len) % 4 == 0, "columns must start on a 4-byte boundary"
    header = json.loads(buf[4 : 4 + header_len])
    n = header["count"]
    off = 4 + header_len
    ids = np.frombuffer(buf, "<i4", n, off)
    off += n * 4
    xs = np.frombuffer(buf, "<f4", n, off)
    off += n * 4
    ys = np.frombuffer(buf, "<f4", n, off)
    return header, ids, xs, ys


def test_binary_round_trip_values_and_alignment():
    rows = [{"sample_id": i, "x": i * 0.5, "y": -i * 0.25} for i in range(5)]
    header, ids, xs, ys = _parse(bytes(_embeddings_binary_response(rows, total=10).body))
    assert header == {
        "count": 5,
        "total": 10,
        "sampled": True,
        "rank_stale": False,
        "map_state": None,
        "layout_id": None,
        "layout3_id": None,
        "flat": False,
        "fields": ["sample_id", "x", "y"],
    }
    assert list(ids) == [0, 1, 2, 3, 4]
    assert np.allclose(xs, [0, 0.5, 1.0, 1.5, 2.0])
    assert np.allclose(ys, [0, -0.25, -0.5, -0.75, -1.0])


def test_binary_not_sampled_when_count_equals_total():
    rows = [{"sample_id": 1, "x": 1.0, "y": 2.0}]
    header, *_ = _parse(bytes(_embeddings_binary_response(rows, total=1).body))
    assert header["count"] == 1 and header["sampled"] is False


def test_binary_empty():
    header, ids, xs, ys = _parse(bytes(_embeddings_binary_response([], total=0).body))
    assert header["count"] == 0 and len(ids) == 0 == len(xs) == len(ys)


def test_alignment_holds_across_header_lengths():
    # Header length varies with the integers in it; the space-padding must keep the
    # column start 4-byte aligned regardless. Probe a range of counts/totals.
    for n in range(0, 40):
        rows = [{"sample_id": k, "x": 0.0, "y": 0.0} for k in range(n)]
        buf = bytes(_embeddings_binary_response(rows, total=n * 7 + 1).body)
        header_len = struct.unpack_from("<I", buf, 0)[0]
        assert (4 + header_len) % 4 == 0, f"misaligned at n={n}"
        _parse(buf)  # must not raise


def _values(buf: bytes):
    """Mirror the frontend: after ids, x and y comes one uint32 per point, an index into the header's value list."""
    header, _ids, _xs, _ys = _parse(buf)
    n = header["count"]
    codes = np.frombuffer(buf, "<u4", n, 4 + struct.unpack_from("<I", buf, 0)[0] + n * 12)
    return header, [header["value"]["values"][code] for code in codes]


def test_binary_value_column_gives_back_each_points_value():
    listed = ["weed", "grass"]
    rows = [
        {"sample_id": 1, "x": 0.0, "y": 0.0, "crop": "corn"},
        {"sample_id": 2, "x": 1.0, "y": 0.0, "crop": None},
        {"sample_id": 3, "x": 2.0, "y": 0.0, "crop": "soy"},
        {"sample_id": 4, "x": 3.0, "y": 0.0, "crop": "corn"},
        {"sample_id": 5, "x": 4.0, "y": 0.0, "crop": listed},
        {"sample_id": 6, "x": 5.0, "y": 0.0, "crop": list(listed)},
        {"sample_id": 7, "x": 6.0, "y": 0.0},  # the JSON answer leaves the key out: no value
        {"sample_id": 8, "x": 7.0, "y": 0.0, "crop": 1},
        {"sample_id": 9, "x": 8.0, "y": 0.0, "crop": True},  # equal to 1 in Python, another value to a reader
        {"sample_id": 10, "x": 9.0, "y": 0.0, "crop": "1"},
    ]
    header, values = _values(bytes(_embeddings_binary_response(rows, total=10, value_key="crop").body))
    assert header["fields"] == ["sample_id", "x", "y", "value"]
    assert header["value"]["key"] == "crop"
    # Each different value once, in the order first met.
    assert header["value"]["values"] == ["corn", None, "soy", listed, 1, True, "1"]
    assert [type(v) for v in header["value"]["values"][4:]] == [int, bool, str]
    assert values == ["corn", None, "soy", "corn", listed, listed, None, 1, True, "1"]


def test_binary_value_column_keeps_alignment_and_the_plain_answer_is_unchanged():
    for n in range(0, 40):
        rows = [{"sample_id": k, "x": 0.0, "y": 0.0, "crop": "c" * (k % 5)} for k in range(n)]
        buf = bytes(_embeddings_binary_response(rows, total=n, value_key="crop").body)
        assert (4 + struct.unpack_from("<I", buf, 0)[0]) % 4 == 0, f"misaligned at n={n}"
        header, values = _values(buf)
        assert values == [row["crop"] for row in rows]
        assert len(buf) == 4 + struct.unpack_from("<I", buf, 0)[0] + n * 16
    # No value asked for: the answer the 3.2.0 frontend reads, with no value column and no "value" in its header.
    plain = bytes(_embeddings_binary_response(rows, total=len(rows)).body)
    header, *_ = _parse(plain)
    assert header["fields"] == ["sample_id", "x", "y"] and "value" not in header
    assert len(plain) == 4 + struct.unpack_from("<I", plain, 0)[0] + len(rows) * 12


def _numbers(buf: bytes):
    """Mirror the frontend: after ids, x and y comes one float64 per point, NaN where the point has no number."""
    header, _ids, _xs, _ys = _parse(buf)
    n = header["count"]
    return header, np.frombuffer(buf, "<f8", n, 4 + struct.unpack_from("<I", buf, 0)[0] + n * 12)


def _rows(values):
    return [{"sample_id": at, "x": 0.0, "y": 0.0, "lux": value} for at, value in enumerate(values)]


def test_binary_number_column_when_every_value_reads_as_a_plain_number():
    # As the scatter's query gives a metadata number (its text) and a plain column (a number), with no value, a
    # value of another kind the panel takes for no number (true), and a text too large to be a finite number.
    rows = _rows(["0.5", "12", "-3.25e2", None, 7, 2.5, True, "+5", ".5", "1E3", "1e999"])
    header, numbers = _numbers(
        bytes(_embeddings_binary_response(rows, total=11, value_key="lux", value_numbers=True).body),
    )
    assert header["fields"] == ["sample_id", "x", "y", "value"]
    assert header["value"] == {"key": "lux", "numbers": True}
    expected = [0.5, 12.0, -325.0, None, 7.0, 2.5, None, 5.0, 0.5, 1000.0, None]
    assert [None if np.isnan(n) else n for n in numbers] == expected
    assert len(numbers) == 11


def test_binary_number_column_gives_way_to_the_value_list_for_a_text_it_cannot_be_sure_of():
    # JavaScript and Python read these differently, or the panel's own rule decides them (a blank, a padded number,
    # a word): the values go as they are, each once, and the panel applies its rule as it does to the JSON answer.
    # The last four are digits of other scripts (Arabic-Indic, fullwidth): Python's float() reads them as numbers,
    # JavaScript's Number() does not.
    odd_digits = ["\u0663", "\uff11\uff12", "\u0661.\u0665", "1e\u0663"]
    for stubborn in ["N/A", " 12", "0x10", "", "Infinity", "1_000", "12abc", *odd_digits]:
        rows = _rows(["0.5", stubborn, None, "0.5"])
        response = _embeddings_binary_response(rows, total=4, value_key="lux", value_numbers=True)
        header, values = _values(bytes(response.body))
        assert "numbers" not in header["value"], stubborn
        assert header["value"]["values"] == ["0.5", stubborn, None]
        assert values == ["0.5", stubborn, None, "0.5"]
