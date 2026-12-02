"""Brain's packaged brand assets and public URLs."""

from pathlib import Path

BRAND_DIR = Path(__file__).with_name("brand_assets")
BRAND_MARK = "/brain-mark.png"
BRAND_FILES = {
    "/favicon.ico": ("favicon.ico", "image/vnd.microsoft.icon"),
    "/favicon-32.png": ("favicon-32.png", "image/png"),
    "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
    BRAND_MARK: ("icon-192.png", "image/png"),
}
FAVICON_LINKS = """<link rel="icon" href="/favicon.ico?v=pixel-1" sizes="any">
<link rel="icon" href="/favicon-32.png?v=pixel-1" type="image/png" sizes="32x32">
<link rel="apple-touch-icon" href="/apple-touch-icon.png?v=pixel-1" sizes="180x180">"""
