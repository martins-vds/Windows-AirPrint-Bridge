"""Resident printer resources served independently of external websites."""

from functools import lru_cache
from io import BytesIO

from PIL import Image, ImageDraw


@lru_cache(maxsize=1)
def printer_icon() -> bytes:
    with Image.new("RGBA", (128, 128), (0, 0, 0, 0)) as image, BytesIO() as output:
        draw = ImageDraw.Draw(image)
        draw.rectangle((30, 8, 98, 56), fill="white", outline="#334155", width=4)
        draw.rounded_rectangle((12, 38, 116, 100), radius=12, fill="#475569")
        draw.rectangle((30, 72, 98, 120), fill="white", outline="#334155", width=4)
        draw.rectangle((40, 88, 88, 92), fill="#64748b")
        draw.rectangle((40, 102, 80, 106), fill="#64748b")
        draw.ellipse((96, 50, 104, 58), fill="#86efac")
        image.save(output, format="PNG")
        return output.getvalue()
