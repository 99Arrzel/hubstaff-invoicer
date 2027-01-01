"""Locate a TrueType font for PDF output.

fpdf2's built-in fonts use WinAnsi (cp1252) encoding, which cannot draw
characters like INR ``\u20b9``, TRY ``\u20ba`` or PLN ``\u0142``. Rendering an
invoice for a client billed in one of those currencies would abort mid-render.

Resolution order:
1. ``assets/fonts/`` in the repo -- a user-supplied font always wins, and makes
   the look of the invoice reproducible on any machine.
2. Well-known system font paths (Linux, macOS, Windows).
3. Nothing found: fall back to the core font and force ASCII-safe currency
   formatting. Degraded, never broken.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from .config import REPO_ROOT

ASSET_FONT_DIR = REPO_ROOT / "assets" / "fonts"

FAMILY = "Body"

# Regular/bold pairs, tried in order.
_CANDIDATE_PAIRS: tuple[tuple[Path, Path], ...] = (
    (
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    ),
    (
        Path("/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"),
        Path("/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"),
    ),
    (
        Path("/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf"),
        Path("/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf"),
    ),
    (
        Path("/usr/share/fonts/truetype/lato/Lato-Regular.ttf"),
        Path("/usr/share/fonts/truetype/lato/Lato-Bold.ttf"),
    ),
    (
        Path("/Library/Fonts/Arial.ttf"),
        Path("/Library/Fonts/Arial Bold.ttf"),
    ),
    (
        Path("/System/Library/Fonts/Supplemental/Arial.ttf"),
        Path("/System/Library/Fonts/Supplemental/Arial Bold.ttf"),
    ),
    (
        Path("C:/Windows/Fonts/segoeui.ttf"),
        Path("C:/Windows/Fonts/segoeuib.ttf"),
    ),
    (
        Path("C:/Windows/Fonts/arial.ttf"),
        Path("C:/Windows/Fonts/arialbd.ttf"),
    ),
)


@dataclass(frozen=True, slots=True)
class FontSet:
    """A usable font choice for the renderer."""

    family: str
    unicode: bool
    regular: Path | None = None
    bold: Path | None = None

    @property
    def cache_tag(self) -> str:
        return f"{self.family}:{self.regular}"


CORE_FALLBACK = FontSet(family="helvetica", unicode=False)


@lru_cache(maxsize=1)
def resolve() -> FontSet:
    """Pick a font. Cached: this touches the filesystem."""
    asset = _from_assets()
    if asset is not None:
        return asset

    for regular, bold in _CANDIDATE_PAIRS:
        if regular.is_file() and bold.is_file():
            return FontSet(family=FAMILY, unicode=True, regular=regular, bold=bold)

    return CORE_FALLBACK


def _from_assets() -> FontSet | None:
    """Prefer an explicitly supplied font in assets/fonts/."""
    if not ASSET_FONT_DIR.is_dir():
        return None

    regular = _first_match(("regular", "book", "roman", "normal"))
    if regular is None:
        return None

    bold = _first_match(("bold", "semibold", "black", "heavy")) or regular
    return FontSet(family=FAMILY, unicode=True, regular=regular, bold=bold)


def _first_match(stems: tuple[str, ...]) -> Path | None:
    files = sorted(ASSET_FONT_DIR.glob("*.ttf")) + sorted(ASSET_FONT_DIR.glob("*.otf"))
    for stem in stems:
        for path in files:
            if stem in path.stem.lower():
                return path
    return None
