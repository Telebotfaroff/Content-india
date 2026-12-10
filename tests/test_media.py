from types import SimpleNamespace

from PIL import Image

from media.processor import _save_telegram_thumbnail


def test_thumbnail_is_jpeg_with_telegram_dimensions_and_size(tmp_path):
    settings = SimpleNamespace(thumbnail_width=640, thumbnail_quality=85)
    source = Image.new("RGB", (1920, 1080), (35, 90, 150))
    target = tmp_path / "poster.jpg"

    result = _save_telegram_thumbnail(source, target, settings)

    assert result == target
    assert target.exists()
    assert target.stat().st_size < 200 * 1024
    with Image.open(target) as output:
        assert output.format == "JPEG"
        assert max(output.size) <= 320
        assert output.width > output.height


def test_thumbnail_preserves_portrait_aspect_ratio(tmp_path):
    settings = SimpleNamespace(thumbnail_width=320, thumbnail_quality=85)
    source = Image.new("RGB", (600, 1200), (90, 35, 150))
    target = tmp_path / "portrait.jpg"

    result = _save_telegram_thumbnail(source, target, settings)

    assert result == target
    with Image.open(target) as output:
        assert output.height == 320
        assert output.width == 160
