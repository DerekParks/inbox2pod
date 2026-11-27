"""Extract email images into small, local episode covers."""

import base64
import ipaddress
import socket
import warnings
from email import policy
from email.parser import BytesParser
from io import BytesIO
from pathlib import Path
from urllib.parse import unquote_to_bytes, urljoin, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup
from PIL import Image, ImageOps
from requests.adapters import HTTPAdapter

from inbox2pod.config import Config
from inbox2pod.storage import durable_write

MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_IMAGE_PIXELS = 20_000_000
MAX_CANDIDATES = 5


def artwork_path(episode_id: str) -> Path:
    return Path(Config.RAW_STORAGE_PATH) / "artwork" / f"{episode_id}.jpg"


def delete_artwork(episode_id: str) -> None:
    artwork_path(episode_id).unlink(missing_ok=True)


class PinnedAddressAdapter(HTTPAdapter):
    """Connect to one already-vetted IP address while keeping the URL's hostname for Host, SNI and TLS checks.

    Without pinning, the address checked by _download and the address connected to come from two separate
    DNS lookups, and a hostile DNS server can answer the second with a private address (DNS rebinding).
    """

    def __init__(self, hostname: str, address: str, tls: bool):
        self.hostname = hostname
        self.address = address
        self.tls = tls
        super().__init__()

    def init_poolmanager(self, *args, **kwargs):
        if self.tls:
            kwargs["server_hostname"] = self.hostname
            kwargs["assert_hostname"] = self.hostname
        super().init_poolmanager(*args, **kwargs)

    def send(self, request, **kwargs):
        parts = urlsplit(request.url)
        host = f"[{self.address}]" if ":" in self.address else self.address
        request.headers["Host"] = parts.netloc.rsplit("@", 1)[-1]
        request.url = urlunsplit(parts._replace(netloc=host + (f":{parts.port}" if parts.port else "")))
        return super().send(request, **kwargs)


def _download(url: str) -> bytes:
    """Bound downloads and reject private destinations, including redirects."""
    for _ in range(4):
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("Unsupported image URL")
        addresses = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
        if not addresses or any(not ipaddress.ip_address(address[4][0]).is_global for address in addresses):
            raise ValueError("Image URL must use a public address")
        session = requests.Session()
        session.mount(
            f"{parsed.scheme}://",
            PinnedAddressAdapter(parsed.hostname, addresses[0][4][0], tls=parsed.scheme == "https"),
        )
        with session, session.get(url, stream=True, timeout=(3, 5), allow_redirects=False) as response:
            if response.is_redirect:
                url = urljoin(url, response.headers["Location"])
                continue
            response.raise_for_status()
            data = bytearray()
            for chunk in response.iter_content(64 * 1024):
                data.extend(chunk)
                if len(data) > MAX_IMAGE_BYTES:
                    raise ValueError("Image too large")
            return bytes(data)
    raise ValueError("Too many image redirects")


def _jpeg(data: bytes) -> bytes:
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("Image too large")
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(BytesIO(data)) as source:
            width, height = source.size
            if min(width, height) < 64 or width * height > MAX_IMAGE_PIXELS:
                raise ValueError("Tracking pixel, icon, or oversized image")
            image = ImageOps.exif_transpose(source).convert("RGBA")
            background = Image.new("RGBA", image.size, "white")
            background.alpha_composite(image)
            image = ImageOps.pad(background.convert("RGB"), (600, 600), color="white", method=Image.Resampling.LANCZOS)
            output = BytesIO()
            image.save(output, "JPEG", quality=75, optimize=True)
            return output.getvalue()


def _candidates(raw: bytes):
    message = BytesParser(policy=policy.default).parsebytes(raw)
    parts = list(message.walk())
    inline = {part.get("Content-ID", "").strip("<>"): part for part in parts if part.get_content_maintype() == "image"}
    used = set()
    for part in parts:
        if part.get_content_type() != "text/html":
            continue
        for img in BeautifulSoup(part.get_content(), "html.parser").find_all("img"):
            if any(
                str(img.get(dimension, "")).strip().removesuffix("px").isdigit()
                and int(str(img[dimension]).strip().removesuffix("px")) < 64
                for dimension in ("width", "height")
            ):
                continue
            src = img.get("src", "")
            if not src or src in used:
                continue
            used.add(src)
            if src.startswith("cid:"):
                image = inline.get(src[4:])
                if image is not None:
                    used.add(id(image))
                    yield lambda image=image: image.get_payload(decode=True)
            elif src.startswith("data:image/"):

                def decode(src=src):
                    header, payload = src.split(",", 1)
                    if len(payload) > MAX_IMAGE_BYTES * 2:
                        raise ValueError("Image too large")
                    return base64.b64decode(payload) if ";base64" in header else unquote_to_bytes(payload)

                yield decode
            elif urlsplit(src).scheme in ("http", "https"):
                yield lambda src=src: _download(src)
    for part in parts:
        if part.get_content_maintype() == "image" and id(part) not in used:
            yield lambda part=part: part.get_payload(decode=True)


def store_artwork(raw: bytes, episode_id: str) -> bool:
    """Artwork is optional: broken images must never prevent email ingestion."""
    path = artwork_path(episode_id)
    if path.is_file():
        return True
    try:
        for index, load in enumerate(_candidates(raw)):
            if index >= MAX_CANDIDATES:
                break
            try:
                data = _jpeg(load())
            except Exception:
                continue
            durable_write(path, data)
            return True
    except Exception as exc:
        print(f"Could not extract artwork for {episode_id}: {exc}")
    return False
