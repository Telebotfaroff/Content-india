import pytest

from uploader.wzgram import WzgramUploader


class FakeClient:
    def __init__(self):
        self.kwargs = None

    async def send_video(self, **kwargs):
        self.kwargs = kwargs
        return "sent"


@pytest.mark.asyncio
async def test_upload_uses_telegram_video_mode_and_metadata(tmp_path):
    video = tmp_path / "sample.mp4"
    video.write_bytes(b"video")
    thumb = tmp_path / "sample.jpg"
    thumb.write_bytes(b"jpeg")
    client = FakeClient()
    uploader = WzgramUploader(client)

    result = await uploader.upload(
        12345, video, "🎬 Sample", thumb,
        {"duration": 125, "width": 1920, "height": 1080},
    )

    assert result == "sent"
    assert client.kwargs["video"] == str(video)
    assert client.kwargs["thumb"] == str(thumb)
    assert client.kwargs["supports_streaming"] is True
    assert client.kwargs["duration"] == 125
    assert client.kwargs["width"] == 1920
    assert client.kwargs["height"] == 1080
