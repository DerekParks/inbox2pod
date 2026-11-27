"""Email artwork extraction and its feed/API lifecycle."""

from email.message import EmailMessage
from io import BytesIO
from unittest.mock import patch
from xml.etree import ElementTree

import pytest
from PIL import Image

from inbox2pod.artwork import _download, artwork_path, store_artwork
from inbox2pod.config import Config
from inbox2pod.feed import gen_feed
from inbox2pod.ingest.base import parse_email
from inbox2pod.pipeline import process_incoming, re_extract


def image_bytes(size=(1200, 800)):
    output = BytesIO()
    Image.new("RGBA", size, (200, 50, 30, 100)).save(output, "PNG")
    return output.getvalue()


def email_with_images():
    message = EmailMessage()
    message["From"] = "Newsletter <news@example.com>"
    message["To"] = "pod@example.com"
    message["Subject"] = "Illustrated newsletter"
    message["Message-ID"] = "<artwork@example.com>"
    message.set_content("An interesting article about things. " * 30)
    message.add_alternative(
        '<img src="cid:pixel"><img src="cid:hero"><p>' + "Interesting news. " * 50 + "</p>", subtype="html"
    )
    html = message.get_payload()[1]
    html.add_related(image_bytes((1, 1)), maintype="image", subtype="png", cid="<pixel>")
    html.add_related(image_bytes(), maintype="image", subtype="png", cid="<hero>")
    return message.as_bytes()


def test_compress_embedded_image_and_skip_pixel(tmp_storage):
    assert store_artwork(email_with_images(), "ep")
    path = artwork_path("ep")
    with Image.open(path) as image:
        assert image.size == (600, 600)
        assert image.format == "JPEG"
        assert image.mode == "RGB"
    assert path.stat().st_size < 30_000


def test_attachment_and_missing_or_broken_images(tmp_storage):
    message = EmailMessage()
    message.set_content("No picture")
    assert not store_artwork(message.as_bytes(), "empty")
    message.add_attachment(b"broken", maintype="image", subtype="png")
    message.add_attachment(image_bytes(), maintype="image", subtype="png")
    assert store_artwork(message.as_bytes(), "attachment")


def test_linked_image_skips_declared_pixel_and_survives_failed_download(tmp_storage):
    message = EmailMessage()
    message.set_content(
        '<img width="1" src="https://images.example/pixel"><img src="https://images.example/broken"><img src="https://images.example/hero">',
        subtype="html",
    )
    with patch("inbox2pod.artwork._download", side_effect=[ValueError("broken"), image_bytes()]) as download:
        assert store_artwork(message.as_bytes(), "linked")
    assert download.call_count == 2
    assert download.call_args.args == ("https://images.example/hero",)


@pytest.mark.parametrize("url", ["file:///etc/passwd", "http://localhost/a", "http://127.0.0.1/a"])
def test_download_rejects_private_or_non_http_urls(url):
    with pytest.raises(ValueError):
        _download(url)


def test_download_checks_redirect_and_limits_size(requests_mock):
    with patch("inbox2pod.artwork.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("8.8.8.8", 443))]):
        requests_mock.get("https://images.example/hero", content=image_bytes())
        assert _download("https://images.example/hero") == image_bytes()
        requests_mock.get("https://images.example/big", content=b"x" * 100)
        with patch("inbox2pod.artwork.MAX_IMAGE_BYTES", 50), pytest.raises(ValueError):
            _download("https://images.example/big")
    requests_mock.get(
        "https://images.example/redirect", status_code=302, headers={"Location": "http://127.0.0.1/private"}
    )

    def resolve(host, port):
        return [(2, 1, 6, "", ("127.0.0.1" if host == "127.0.0.1" else "8.8.8.8", port))]

    with patch("inbox2pod.artwork.socket.getaddrinfo", side_effect=resolve), pytest.raises(ValueError):
        _download("https://images.example/redirect")


def test_ingest_feed_ui_token_serving_reextract_and_delete(tmp_storage, app_client, monkeypatch):
    from inbox2pod.episodes import EpisodeOps

    raw = email_with_images()
    episode = process_incoming(parse_email(raw))
    assert episode.artwork == f"{episode.id}.jpg"
    ops = EpisodeOps()
    ops.mark_tts_submitted(episode.id, "job")
    ops.mark_tts_completed("job", "job.mp3")
    episode = ops.get_episode(episode.id)
    monkeypatch.setattr(Config, "FEED_TOKEN", "secret")
    feed = ElementTree.fromstring(gen_feed([episode], "https://pod.example/"))
    image = feed.find("channel/item/{http://www.itunes.com/dtds/podcast-1.0.dtd}image")
    assert image.attrib["href"] == f"https://pod.example/secret/artwork/{episode.artwork}"
    assert app_client.get(f"/artwork/{episode.artwork}").status_code == 401
    response = app_client.get(f"/secret/artwork/{episode.artwork}")
    assert response.status_code == 200
    assert response.mimetype == "image/jpeg"
    assert episode.artwork.encode() in app_client.get("/?token=secret").data
    assert episode.artwork.encode() in app_client.get(f"/episode/{episode.id}?token=secret").data
    artwork_path(episode.id).unlink()
    assert re_extract(episode.id) is not None
    assert artwork_path(episode.id).is_file()
    assert app_client.delete(f"/episodes/{episode.id}?token=secret").status_code == 200
    assert not artwork_path(episode.id).exists()


def test_data_image(tmp_storage):
    import base64

    message = EmailMessage()
    payload = base64.b64encode(image_bytes()).decode()
    message.set_content(f'<img src="data:image/png;base64,{payload}">', subtype="html")
    assert store_artwork(message.as_bytes(), "data")


def test_retention_removes_artwork(tmp_storage):
    from datetime import datetime, timedelta

    from inbox2pod.pipeline import age_off_episodes

    episode = process_incoming(parse_email(email_with_images()))
    assert artwork_path(episode.id).is_file()
    age_off_episodes(datetime.now() + timedelta(days=1))
    assert not artwork_path(episode.id).exists()


def test_pinned_adapter_connects_to_the_vetted_address_but_keeps_the_hostname():
    from requests import PreparedRequest
    from requests.adapters import HTTPAdapter

    from inbox2pod.artwork import PinnedAddressAdapter

    sent = {}

    def capture(self, request, **kwargs):
        sent["url"], sent["host"] = request.url, request.headers["Host"]

    with patch.object(HTTPAdapter, "send", capture):
        for address, url, expected_url, expected_host in [
            ("93.184.215.14", "https://images.example/a.png?x=1", "https://93.184.215.14/a.png?x=1", "images.example"),
            ("2606:2800::1", "http://images.example:8080/a", "http://[2606:2800::1]:8080/a", "images.example:8080"),
        ]:
            request = PreparedRequest()
            request.prepare(method="GET", url=url)
            PinnedAddressAdapter("images.example", address, tls=url.startswith("https")).send(request)
            assert (sent["url"], sent["host"]) == (expected_url, expected_host)

    tls = PinnedAddressAdapter("images.example", "93.184.215.14", tls=True)
    assert tls.poolmanager.connection_pool_kw["server_hostname"] == "images.example"
    assert tls.poolmanager.connection_pool_kw["assert_hostname"] == "images.example"
    assert "server_hostname" not in PinnedAddressAdapter("x", "1.1.1.1", tls=False).poolmanager.connection_pool_kw
