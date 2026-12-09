"""Find the application checkout for page modules loaded from an overlay.

The publisher copies these modules outside the git tree. Their ``__file__``
then points at ``foundation-page-overlay``, so logs, metadata, and git follow
the checkout pointer written next to that overlay. A module that already lives
in the checkout keeps the directory above its package. A pointer that leaves
the checkout, or a checkout without ``.app-init.json``, is ignored.
"""
from pathlib import Path

_OVERLAY = "foundation-page-overlay"
_POINTER = "checkout-root"
_MAX_POINTER = 4096


def root(module_file: str) -> Path:
    """Return the checkout that owns this module's logs, metadata, and git objects."""
    here = Path(module_file).resolve()
    packaged = here.parents[1]
    if packaged.name != _OVERLAY:
        return packaged
    pointer = packaged / _POINTER
    if pointer.is_symlink() or not pointer.is_file():
        return packaged
    try:
        if pointer.stat().st_size > _MAX_POINTER:
            return packaged
        text = pointer.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return packaged
    if not text.startswith("/") or any(ch.isspace() for ch in text):
        return packaged
    candidate = Path(text)
    meta = candidate / ".app-init.json"
    if (candidate.is_symlink() or not candidate.is_dir()
            or meta.is_symlink() or not meta.is_file()):
        return packaged
    try:
        packaged.resolve().relative_to(candidate.resolve())
    except ValueError:
        return packaged
    return candidate.resolve()
