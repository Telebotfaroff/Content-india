from extractor.html_scraper import _extract_embedded_sources


def test_detects_html5_and_lazy_video_sources():
    page = """
    <video poster="/thumb.jpg">
      <source src="/media/movie-1080.mp4" type="video/mp4">
    </video>
    <div data-hls="https://cdn.test/live/index.m3u8"></div>
    """
    media, frames = _extract_embedded_sources(page, "https://site.test/watch/1")
    urls = {url for url, _ in media}
    assert "https://site.test/media/movie-1080.mp4" in urls
    assert "https://cdn.test/live/index.m3u8" in urls
    assert frames == []


def test_detects_iframes_and_nested_player_urls():
    page = """
    <iframe src="//player.test/embed/abc"></iframe>
    <script>var player = {"file": "https://cdn.test/video/stream.mpd"};</script>
    """
    media, frames = _extract_embedded_sources(page, "https://site.test/watch/1")
    assert "https://player.test/embed/abc" in frames
    assert any(url.endswith(".mpd") for url, _ in media)


def test_detects_escaped_javascript_media_urls():
    page = r'<script>var p = {"file":"https:\\/\\/cdn.test\\/media\\/clip.m3u8?token=abc\\u0026x=1"};</script>'
    media, _ = _extract_embedded_sources(page, "https://site.test/")
    assert any("cdn.test/media/clip.m3u8" in url for url, _ in media)


def test_deduplicates_same_media_url():
    page = """
    <video src="https://cdn.test/movie.mp4"></video>
    <source src="https://cdn.test/movie.mp4">
    <script>const file = "https://cdn.test/movie.mp4";</script>
    """
    media, _ = _extract_embedded_sources(page, "https://site.test/")
    assert len([url for url, _ in media if url == "https://cdn.test/movie.mp4"]) == 1



def test_detects_direct_media_iframe_and_php_player_endpoint():
    page = """
    <iframe src="https://cdn.test/movie.mp4"></iframe>
    <video data-file="https://player.test/stream.php?token=abc"></video>
    """
    media, frames = _extract_embedded_sources(page, "https://site.test/")
    assert "https://cdn.test/movie.mp4" in {url for url, _ in media}
    assert "https://player.test/stream.php?token=abc" in {url for url, _ in media}
    assert frames == []
