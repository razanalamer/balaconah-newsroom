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
