"""Register the portable Japanese font for this interpreter and its PDFium calls."""

import ctypes
from pathlib import Path
import sys

FONT = Path(sys.executable).parent / "fonts" / "NotoSansCJKjp-Regular.otf"
add_font = ctypes.WinDLL("gdi32", use_last_error=True).AddFontResourceExW
add_font.argtypes = (ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_void_p)
add_font.restype = ctypes.c_int
# FR_PRIVATE keeps registration scoped to the current process.
japanese_font_loaded = bool(add_font(str(FONT), 0x10, None))
if not japanese_font_loaded:
    print(f"Cannot load packaged Japanese font: {FONT}", file=sys.stderr)
