"""Generate simple app icons for the PWA."""

import struct
import zlib


def create_png(width, height, color_func):
    """Create a minimal PNG file."""
    def make_chunk(chunk_type, data):
        chunk = chunk_type + data
        return struct.pack('>I', len(data)) + chunk + struct.pack('>I', zlib.crc32(chunk) & 0xffffffff)

    # PNG signature
    sig = b'\x89PNG\r\n\x1a\n'

    # IHDR
    ihdr_data = struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)
    ihdr = make_chunk(b'IHDR', ihdr_data)

    # IDAT - raw pixel data
    raw_data = b''
    for y in range(height):
        raw_data += b'\x00'  # filter byte
        for x in range(width):
            r, g, b = color_func(x, y, width, height)
            raw_data += bytes([r, g, b])

    idat = make_chunk(b'IDAT', zlib.compress(raw_data))

    # IEND
    iend = make_chunk(b'IEND', b'')

    return sig + ihdr + idat + iend


def jarvis_icon(x, y, w, h):
    """Dark background with purple accent circle."""
    cx, cy = w // 2, h // 2
    r = w // 3

    # Distance from center
    dx = x - cx
    dy = y - cy
    dist = (dx * dx + dy * dy) ** 0.5

    if dist < r * 0.3:
        # Inner glow
        return (108, 99, 255)
    elif dist < r:
        # Gradient ring
        t = (dist - r * 0.3) / (r * 0.7)
        rr = int(108 * (1 - t) + 20 * t)
        gg = int(99 * (1 - t) + 20 * t)
        bb = int(255 * (1 - t) + 31 * t)
        return (rr, gg, bb)
    else:
        return (10, 10, 15)


# Generate icons
for size in [192, 512]:
    png_data = create_png(size, size, jarvis_icon)
    with open(f'static/icon-{size}.png', 'wb') as f:
        f.write(png_data)
    print(f"Generated icon-{size}.png")
