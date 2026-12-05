"""The app is installable as a PWA: the page links a manifest that meets Chrome's criteria."""

import re
import struct

from web_helpers import tr


def png_size(data: bytes) -> tuple[int, int]:
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    return struct.unpack(">II", data[16:24])


def test_pages_link_the_manifest_with_credentials(env):
    page = env.client.get("/").text
    link = re.search(r'<link rel="manifest" href="([^"]+)"([^>]*)>', page)
    assert link, "no manifest link"
    # Authelia redirects a request without its cookie; manifests are fetched without one by default.
    assert 'crossorigin="use-credentials"' in link.group(2)
    r = env.client.get(link.group(1))
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/manifest+json")


def test_manifest_meets_install_criteria(env):
    manifest = env.client.get("/static/manifest.webmanifest").json()
    assert manifest["name"] == tr("app.name") and manifest["short_name"]
    assert manifest["start_url"] == "/" and manifest["display"] == "standalone"
    sizes = set()
    for icon in manifest["icons"]:
        r = env.client.get(icon["src"])
        assert r.status_code == 200 and r.headers["content-type"] == "image/png"
        width, height = png_size(r.content)
        assert icon["sizes"] == f"{width}x{height}"
        sizes.add(width)
    assert {192, 512} <= sizes
    assert any(icon.get("purpose") == "maskable" for icon in manifest["icons"])


def test_apple_touch_icon_is_served(env):
    page = env.client.get("/").text
    href = re.search(r'<link rel="apple-touch-icon" href="([^"]+)"', page).group(1)
    assert png_size(env.client.get(href).content) == (180, 180)
