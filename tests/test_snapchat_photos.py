def test_giant_png_is_refused_before_decoding() -> None:
    """21 Dec 2026: a giant PNG on an OpenAI page ran the 512 MB service out of memory."""
    import io

    import pytest
    from PIL import Image

    from newsroom.snapchat import photos

    buf = io.BytesIO()
    Image.new("RGB", (5000, 3400), "white").save(buf, "PNG")  # 17 MP, can't be decoded at a reduced size
    with pytest.raises(photos.PhotoError):
        photos.prepare_photo(buf.getvalue(), max_upscale=2.0)


def test_a_white_line_at_the_edge_is_trimmed_and_a_light_picture_is_not() -> None:
    from PIL import Image

    from newsroom.snapchat.photos import light_line_edges

    dark = Image.new("RGB", (1400, 1200), (20, 30, 60))
    dark.paste((245, 250, 250), (0, 0, 1400, 6))
    assert light_line_edges(dark) == (0, 8, 0, 0)
    sky = Image.new("RGB", (1400, 1200), (245, 250, 250))
    sky.paste((20, 30, 60), (0, 500, 1400, 1200))
    assert light_line_edges(sky) == (0, 0, 0, 0)
