"""Promote an index version only if the top result survives and unrelated pages fall away."""

import pytest

from evals.v3 import image_retrieval as evaluation
from wechat_agent.v3.media import image_index as index
from wechat_agent.v3.media import library as media

from .test_media import picture


@pytest.mark.parametrize("variant", ["compressed", "margin"])
@pytest.mark.parametrize("kind", ["form", "chart"])
def test_filter_lookalike_documents_without_losing_resized_or_recompressed_pages(kind, variant):
    pytest.importorskip("PIL.Image")
    before = evaluation.measure(kind, variant, evaluation.original, evaluation.baseline)
    after = evaluation.measure(kind, variant, evaluation.current, index.distance)
    assert after["first"] == before["first"] == 24
    assert after["false_hits"] < before["false_hits"] // 4


def test_flat_colour_and_unknown_descriptor_versions_do_not_crash_or_match_by_accident():
    red = media.inspect_bytes(picture(), vector=True)[1]
    near = media.inspect_bytes(picture("#f40000"), vector=True)[1]
    blue = media.inspect_bytes(picture("blue"), vector=True)[1]
    assert index.distance(red, red) == 0 and index.distance(red, near) > 0
    assert index.distance(red, blue) is None
    assert index.distance(red, red[:-1]) is None
    assert index.distance(b"", b"") is None


@pytest.mark.parametrize("kind", ["calendar", "chat"])
def test_independent_layouts_and_absent_source_queries(kind):
    pytest.importorskip("PIL.Image")
    assert evaluation.measure(kind, "margin", evaluation.current, index.distance)["first"] >= 23
    absent = evaluation.measure(kind, "compressed", evaluation.current, index.distance, absent=True)
    assert absent["false_hits"] <= 3


def test_invisible_rgb_and_exif_orientation_match_the_frame_used_for_vision():
    from io import BytesIO

    from wechat_agent.v3.media.vision import normalized_png

    Image = pytest.importorskip("PIL.Image")
    raw = BytesIO()
    with Image.new("RGBA", (128, 64), (0, 0, 0, 0)) as im:
        im.paste((245, 32, 15, 255), (5, 0, 32, 62))
        meta = im.getexif()
        meta[274] = 6
        im.save(raw, "PNG", exif=meta)
    encoded = raw.getvalue()
    assert evaluation.current(encoded) == evaluation.current(normalized_png(encoded))
