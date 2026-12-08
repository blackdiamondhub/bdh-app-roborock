"""Room shapes from a Roborock V1 map, for tapping rooms on the page.

The map is an aid: the room list is always the main way to choose rooms, and
nothing here decides what gets cleaned. Anything this module can't read safely
returns ``None`` (or a bounding-box-only view) and the page shows the room
list without a map.

What is reused from upstream and what is ours:

* decompression is the library's own ``Utils.decompress`` path, wrapped by
  :func:`install_decompress_limit` so a gzip bomb stops at
  :data:`MAX_DECOMPRESSED` before any parsing;
* block framing is ``roborock.map.dynamic_blocks.iter_blocks`` (python-roborock);
* only the room-pixel layer of block 2 is decoded here, in the same order as
  the pinned ``vacuum_map_parser_roborock`` image parser: removed submap pixels
  are outside, then ``0x00`` outside, ``0x01`` wall, ``0xFF`` inside, ``0x07``
  scan, and only then the low bits (``&7 == 7`` room ``>> 3``, ``&7 == 0`` grey
  wall, ``&7 == 1`` wall). Image rows are stored bottom-up and drawn Y-flipped,
  exactly like upstream.

Every size is bounded (:data:`LIMITS`) because the bytes come from a cloud
relay and are untrusted.
"""

import re
import struct
import zlib
from dataclasses import dataclass, field

MAX_DECOMPRESSED = 8 * 1024 * 1024

LIMITS = {
    "blocks": 64,
    "side": 2048,
    "pixels": 1_500_000,
    "rooms": 64,
    "rects": 20_000,
    "svg": 1_500_000,
    "path_points": 100_000,
}

# A run's cleaning path is kept at most this many points (first and last always kept).
PATH_KEEP = 400

# (major, minor) header versions whose image layer is checked by tests or the
# live 10R check. Anything else is "map unsupported" (room list only).
TESTED_VERSIONS = frozenset({(1, 0), (1, 1)})

# (model, header version) pairs whose room pixels were checked against the
# robot's own room list. Only these get tappable room shapes; any other robot
# draws the map and chooses rooms from the list.
TESTED_LAYOUTS = frozenset({("roborock.vacuum.a144", (1, 0))})

MM_PER_PIXEL = 50
IMAGE_BLOCK = 2
CHARGER_BLOCK = 1
ROBOT_BLOCK = 8
PATH_BLOCK = 3
PATH_HEADER = 20
SUBMAP_BLOCK = 17
_REMOVED_BITS = 8 | 16

# Pixel classes after translation.
OUTSIDE = 0
WALL = 32
GREY = 33
FLOOR = 34


class Unsupported(Exception):
    """The map can't be used for room shapes (malformed, unknown or too big)."""


def _class_table():
    table = bytearray(256)
    for value in range(256):
        if value == 0x00:
            cls = OUTSIDE
        elif value == 0x01:
            cls = WALL
        elif value in (0xFF, 0x07):
            cls = FLOOR
        elif value & 7 == 7:
            cls = value >> 3  # 1..31 (0x07 and 0xFF handled above)
        elif value & 7 == 0:
            cls = GREY
        elif value & 7 == 1:
            cls = WALL
        else:
            cls = FLOOR
        table[value] = cls
    return bytes(table)


CLASS_TABLE = _class_table()
# Submap byte -> AND mask byte: removed pixels become outside.
REMOVED_TABLE = bytes(0x00 if value & _REMOVED_BITS else 0xFF for value in range(256))
_RUN = re.compile(rb"([^\x00])\1*", re.S)


def bounded_gunzip(data, limit=MAX_DECOMPRESSED):
    """``gzip.decompress`` that refuses to produce more than ``limit`` bytes."""
    inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = inflater.decompress(data, limit + 1)
    if len(out) > limit or inflater.unconsumed_tail:
        raise Unsupported("map is larger than the decompression limit")
    if not inflater.eof:
        raise Unsupported("map data is truncated")
    if inflater.unused_data.strip(b"\0"):
        raise Unsupported("unexpected data after the map")
    return out


def install_decompress_limit():
    """Route python-roborock's map decompression through :func:`bounded_gunzip`."""
    from roborock.protocol import Utils

    if getattr(Utils.decompress, "_bdh_bounded", False):
        return

    def decompress(compressed_data):
        try:
            return bounded_gunzip(compressed_data)
        except Unsupported as err:
            from roborock.exceptions import RoborockException

            raise RoborockException(str(err)) from err

    decompress._bdh_bounded = True
    Utils.decompress = staticmethod(decompress)


@dataclass
class Room:
    seg: int
    rects: list = field(default_factory=list)  # (x, y, w, h) in view pixels
    pixels: int = 0
    box: tuple = (0, 0, 0, 0)  # x0, y0, x1, y1 (exclusive)

    def label_point(self):
        # The fattest rectangle (largest short side), then the biggest: a long
        # thin strip along a wall wins on area but puts the label on the wall.
        x, y, w, h = max(self.rects, key=lambda r: (min(r[2], r[3]), r[2] * r[3]))
        return (x + w / 2, y + h / 2)


@dataclass
class MapView:
    """What the page draws: room shapes, walls, dock and robot, portrait."""

    width: int
    height: int
    map_index: int
    version: tuple
    rooms: dict  # seg -> Room
    walls: list = field(default_factory=list)
    grey: list = field(default_factory=list)
    floor: list = field(default_factory=list)
    dock: tuple | None = None
    robot: tuple | None = None
    path: list | None = None   # [(x, y)] view points, only when parsed with path=True
    rotated: bool = False
    boxes_only: bool = False

    def room_at(self, x, y):
        """The segment drawn at view point (x, y), or ``None``."""
        for room in self.rooms.values():
            x0, y0, x1, y1 = room.box
            if not (x0 <= x < x1 and y0 <= y < y1):
                continue
            for rx, ry, rw, rh in room.rects:
                if rx <= x < rx + rw and ry <= y < ry + rh:
                    return room.seg
        return None

    def as_json(self, commandable=None):
        """JSON for the page. Only ``commandable`` segments get hit targets."""
        rooms = []
        for seg in sorted(self.rooms):
            room = self.rooms[seg]
            lx, ly = room.label_point()
            rooms.append({
                "seg": seg,
                "d": _path(room.rects),
                "lx": round(lx, 1),
                "ly": round(ly, 1),
                "box": list(room.box),
                "tap": commandable is None or seg in commandable,
            })
        out = {
            "w": self.width,
            "h": self.height,
            "rooms": rooms,
            "walls": _path(self.walls),
            "grey": _path(self.grey),
            "floor": _path(self.floor),
            "dock": [round(v, 1) for v in self.dock] if self.dock else None,
            "robot": [round(v, 1) for v in self.robot] if self.robot else None,
            "boxes": self.boxes_only,
        }
        if self.path is not None:
            out["path"] = [[round(x, 1), round(y, 1)] for x, y in self.path]
        size = sum(len(r["d"]) for r in rooms) + len(out["walls"]) + len(out["grey"]) + len(out["floor"])
        if size > LIMITS["svg"]:
            raise Unsupported("map drawing is too large")
        return out


def _path(rects):
    return "".join(f"M{x} {y}h{w}v{h}h-{w}z" for x, y, w, h in rects)


def read_header(raw):
    if not isinstance(raw, (bytes, bytearray)) or raw[:2] != b"rr" or len(raw) < 0x14:
        raise Unsupported("not a V1 map file")
    header_len, = struct.unpack_from("<H", raw, 2)
    if header_len < 0x14 or header_len > len(raw):
        raise Unsupported("bad map header length")
    major, minor, map_index = struct.unpack_from("<HHI", raw, 0x08)
    return header_len, (major, minor), map_index


def _blocks(raw, header_len):
    from roborock.exceptions import RoborockException
    from roborock.map.dynamic_blocks import iter_blocks

    found = {}
    paths = []
    count = 0
    try:
        for block in iter_blocks(raw, header_len):
            count += 1
            if count > LIMITS["blocks"]:
                raise Unsupported("too many map blocks")
            if block.block_type == PATH_BLOCK:
                paths.append(block)
            elif block.block_type in (IMAGE_BLOCK, SUBMAP_BLOCK, CHARGER_BLOCK, ROBOT_BLOCK):
                if block.block_type in found:
                    raise Unsupported(f"duplicate map block {block.block_type}")
                found[block.block_type] = block
    except RoborockException as err:
        raise Unsupported(f"bad map framing: {err}") from err
    found["paths"] = paths
    return found


def _position(block, left, top, height):
    """Upstream ``_parse_object_position``: mm -> image pixel, Y-flipped."""
    if block is None or len(block.payload) < 8:
        return None
    x_mm, y_mm = struct.unpack_from("<II", block.payload, 0)
    px = x_mm / MM_PER_PIXEL - left
    py = height - (y_mm / MM_PER_PIXEL - top)
    return (px, py)


def path_points(block, left, top, height, keep=PATH_KEEP):
    """A path block (type 3) as at most ``keep`` image points, or ``None`` when it isn't sound.

    The header is exactly 20 bytes: point count (u32 at +8), point size (u32 at
    +12, always 4: two u16 millimetre coordinates) and the angle. The payload
    must be exactly count x 4 bytes. Points are taken at a fixed stride while
    reading, so a long path is never held whole; the first and last points are
    always kept. Each point goes through the robot marker's own transform.
    """
    extra = block.extra_header
    if len(extra) != PATH_HEADER - 8:
        return None
    count, size = struct.unpack_from("<II", extra, 0)
    if size != 4 or count > LIMITS["path_points"] or len(block.payload) != count * 4:
        return None
    if count == 0:
        return []
    stride = max(1, -(-(count - 1) // (keep - 1)))
    picks = list(range(0, count, stride))
    if picks[-1] != count - 1:
        if len(picks) >= keep:
            picks[-1] = count - 1
        else:
            picks.append(count - 1)
    out = []
    for i in picks:
        x_mm, y_mm = struct.unpack_from("<HH", block.payload, i * 4)
        out.append((x_mm / MM_PER_PIXEL - left, height - (y_mm / MM_PER_PIXEL - top)))
    return out


def parse(raw, *, versions=TESTED_VERSIONS, path=False):
    """Decode room shapes from decompressed map bytes. Raises :class:`Unsupported`.

    With ``path`` the run's cleaning path is read too (``view.path``); a path
    block that isn't sound, or more than one, leaves ``path`` empty rather
    than failing the map.
    """
    header_len, version, map_index = read_header(raw)
    if versions is not None and version not in versions:
        raise Unsupported(f"untested map version {version}")
    blocks = _blocks(raw, header_len)
    image = blocks.get(IMAGE_BLOCK)
    if image is None:
        raise Unsupported("map has no image block")
    extra = image.extra_header
    if len(extra) < 16:
        raise Unsupported("image header too short")
    top, left, height, width = struct.unpack_from("<IIII", extra, len(extra) - 16)
    if not (0 < width <= LIMITS["side"] and 0 < height <= LIMITS["side"]):
        raise Unsupported("image size out of range")
    if width * height > LIMITS["pixels"]:
        raise Unsupported("image has too many pixels")
    if top > 65535 or left > 65535:
        raise Unsupported("image offset out of range")
    data = image.payload
    if len(data) != width * height:
        raise Unsupported("image payload does not match its size")

    cls = data.translate(CLASS_TABLE)
    submap = blocks.get(SUBMAP_BLOCK)
    if submap is not None:
        if len(submap.payload) != width * height:
            raise Unsupported("submap does not match the image")
        mask = submap.payload.translate(REMOVED_TABLE)
        cls = (int.from_bytes(cls, "big") & int.from_bytes(mask, "big")).to_bytes(len(cls), "big")
        del mask

    # Crop to drawn pixels. Raw row r is view row height-1-r (Y flip).
    rows = []
    x0, x1 = width, 0
    for view_y in range(height):
        r = height - 1 - view_y
        row = cls[r * width:(r + 1) * width]
        stripped = row.lstrip(b"\0")
        if not stripped:
            rows.append(None)
            continue
        x0 = min(x0, width - len(stripped))
        x1 = max(x1, len(row.rstrip(b"\0")))
        rows.append(row)
    used = [i for i, row in enumerate(rows) if row is not None]
    if not used:
        raise Unsupported("map is empty")
    y0, y1 = used[0], used[-1] + 1
    crop_w, crop_h = x1 - x0, y1 - y0

    rooms = {}
    layers = {WALL: [], GREY: [], FLOOR: []}
    open_runs = {}
    rect_count = 0
    boxes_only = False

    def close(key, start_y, end_y):
        nonlocal rect_count
        rx0, rx1, value = key
        rect = (rx0, start_y, rx1 - rx0, end_y - start_y)
        rect_count += 1
        if value < WALL:
            room = rooms.get(value)
            if room is None:
                if len(rooms) >= LIMITS["rooms"]:
                    raise Unsupported("too many rooms")
                room = rooms[value] = Room(seg=value, box=(rect[0], rect[1], rect[0] + rect[2], rect[1] + rect[3]))
            room.rects.append(rect)
            room.pixels += rect[2] * rect[3]
            bx0, by0, bx1, by1 = room.box
            room.box = (min(bx0, rect[0]), min(by0, rect[1]),
                        max(bx1, rect[0] + rect[2]), max(by1, rect[1] + rect[3]))
        else:
            layers[value].append(rect)

    for y in range(crop_h):
        row = rows[y0 + y]
        runs = set()
        if row is not None:
            segment = row[x0:x1]
            for match in _RUN.finditer(segment):
                runs.add((match.start(), match.end(), segment[match.start()]))
        for key in list(open_runs):
            if key not in runs:
                close(key, open_runs.pop(key), y)
        for key in runs:
            open_runs.setdefault(key, y)
        if rect_count + len(open_runs) > LIMITS["rects"]:
            boxes_only = True
            break
    if not boxes_only:
        for key, start_y in open_runs.items():
            close(key, start_y, crop_h)
    else:
        rooms, layers = _boxes(rows, y0, y1, x0, x1)

    if not rooms:
        raise Unsupported("map has no rooms")

    def shift(point):
        if point is None:
            return None
        return (point[0] - x0, point[1] - y0)

    route = None
    if path:
        found = blocks["paths"]
        route = path_points(found[0], left, top, height) if len(found) == 1 else None
        route = [shift(p) for p in route] if route else []

    view = MapView(
        width=crop_w, height=crop_h, map_index=map_index, version=version, rooms=rooms,
        walls=layers[WALL], grey=layers[GREY], floor=layers[FLOOR],
        dock=shift(_position(blocks.get(CHARGER_BLOCK), left, top, height)),
        robot=shift(_position(blocks.get(ROBOT_BLOCK), left, top, height)),
        path=route,
        boxes_only=boxes_only,
    )
    if crop_w > crop_h:
        _rotate(view)
    return view


def _boxes(rows, y0, y1, x0, x1):
    """Fallback for maps with too many runs: one box per room, no walls."""
    boxes = {}
    for y in range(y0, y1):
        row = rows[y]
        if row is None:
            continue
        segment = row[x0:x1]
        for seg in set(segment):
            if 0 < seg < WALL:
                first = segment.index(seg)
                last = segment.rindex(seg) + 1
                b = boxes.get(seg)
                yy = y - y0
                boxes[seg] = (first, yy, last, yy + 1) if b is None else (
                    min(b[0], first), b[1], max(b[2], last), yy + 1)
        if len(boxes) > LIMITS["rooms"]:
            raise Unsupported("too many rooms")
    rooms = {seg: Room(seg=seg, rects=[(b[0], b[1], b[2] - b[0], b[3] - b[1])],
                       pixels=(b[2] - b[0]) * (b[3] - b[1]), box=b)
             for seg, b in boxes.items()}
    return rooms, {WALL: [], GREY: [], FLOOR: []}


def _rotate(view):
    """Turn a landscape map 90° clockwise so it fits a portrait card."""
    h = view.height

    def rect(r):
        x, y, w, hh = r
        return (h - y - hh, x, hh, w)

    def point(p):
        return None if p is None else (h - p[1], p[0])

    for room in view.rooms.values():
        room.rects = [rect(r) for r in room.rects]
        x0, y0, x1, y1 = room.box
        room.box = (h - y1, x0, h - y0, x1)
    view.walls = [rect(r) for r in view.walls]
    view.grey = [rect(r) for r in view.grey]
    view.floor = [rect(r) for r in view.floor]
    view.dock = point(view.dock)
    view.robot = point(view.robot)
    if view.path is not None:
        view.path = [point(p) for p in view.path]
    view.width, view.height = view.height, view.width
    view.rotated = True
