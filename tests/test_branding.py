from __future__ import annotations

import struct
from pathlib import Path

from homeassistant.components.brands import _read_brand_file
from homeassistant.loader import async_get_custom_components

REQUIRED_ICONS = ("icon.png", "icon@2x.png", "dark_icon.png", "dark_icon@2x.png")


async def test_brand_assets_loaded_by_ha(hass) -> None:
    custom = await async_get_custom_components(hass)
    integration = custom["apertonodo"]
    assert integration.has_branding is True

    brand_dir = Path(integration.file_path) / "brand"
    for image_name in REQUIRED_ICONS:
        data = _read_brand_file(brand_dir, image_name)
        assert data is not None, f"missing {image_name}"
        assert data[:8] == b"\x89PNG\r\n\x1a\n"
        width, height = struct.unpack(">II", data[16:24])
        expected = 512 if "@2x" in image_name else 256
        assert (width, height) == (expected, expected)
