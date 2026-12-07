"""Room shapes from V1 maps: upstream fixtures, 10R-shaped synthetic maps, hostile input."""

import gzip
import io
import struct
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase

from bdh_roborock import masks

from . import fakes

FIXTURES = Path(__file__).parent / "fixtures"


def upstream_rooms(raw):
    """Room boxes from the pinned vacuum_map_parser_roborock image parser."""
    from vacuum_map_parser_base.config.color import ColorsPalette
    from vacuum_map_parser_base.config.image_config import ImageConfig
    from vacuum_map_parser_roborock.image_parser import RoborockImageParser
    from vacuum_map_parser_roborock.map_data_parser import RoborockMapDataParser

    from roborock.map.dynamic_blocks import iter_blocks

    header_len = struct.unpack_from("<H", raw, 2)[0]
    image = submap = None
    for b in iter_blocks(raw, header_len):
        if b.block_type == 2:
            image = b
        elif b.block_type == 17:
            submap = b
    top, left, height, width = struct.unpack_from("<IIII", image.extra_header, len(image.extra_header) - 16)
    removed = RoborockMapDataParser._parse_submap(submap.payload)[1] if submap else None
    _, rooms = RoborockImageParser(ColorsPalette(), ImageConfig()).parse(image.payload, width, height, None, removed)
    return rooms


class FixtureTests(SimpleTestCase):
    def test_upstream_fixtures_match_the_upstream_image_parser(self):
        files = sorted(FIXTURES.glob("*.bin"))
        self.assertGreaterEqual(len(files), 3)
        for path in files:
            with self.subTest(path.name):
                raw = path.read_bytes()
                expected = upstream_rooms(raw)
                if not expected:
                    # No segments (an old firmware): the page falls back to the room list.
                    with self.assertRaises(masks.Unsupported):
                        masks.parse(raw)
                    continue
                view = masks.parse(raw)
                self.assertEqual(set(view.rooms), set(expected))
                for seg, (x0, y0, x1, y1) in expected.items():
                    w, h = x1 - x0 + 1, y1 - y0 + 1
                    bx0, by0, bx1, by1 = view.rooms[seg].box
                    got = (bx1 - bx0, by1 - by0)
                    self.assertEqual(got, (h, w) if view.rotated else (w, h), seg)
                self.assertLessEqual(view.width, view.height, "drawn portrait")
                js = view.as_json()
                self.assertEqual(len(js["rooms"]), len(expected))

    def test_room_with_segments_fixture_has_dock_and_robot(self):
        view = masks.parse((FIXTURES / "s5_fw2008_with_segments.bin").read_bytes())
        self.assertIsNotNone(view.dock)
        self.assertIsNotNone(view.robot)


class SyntheticTests(SimpleTestCase):
    def test_ten_r_shape_rotates_and_hit_tests(self):
        raw = fakes.ten_r_like()
        view = masks.parse(raw)
        self.assertTrue(view.rotated)
        self.assertEqual((view.width, view.height), (60, 120))
        self.assertEqual(set(view.rooms), {16, 17, 18, 19, 20})
        # Unrotated view pixel (x, y) is drawn at (H-1-y, x) after a 90° turn.
        for (x, y), seg in {(10, 5): 16, (100, 5): 17, (10, 50): 18, (100, 50): 19, (30, 30): 20}.items():
            self.assertEqual(view.room_at(60 - 1 - y + 0.5, x + 0.5), seg, (x, y))
        self.assertIsNone(view.room_at(60 - 1 - 10 + 0.5, 60 + 0.5), "the wall between 16 and 17")

    def test_y_flip(self):
        # Without rotation (a portrait plan), room 16 is at the top: rows are stored bottom-up.
        width, height = 40, 80
        px = bytearray(b"\x01" * width * height)
        for y in range(1, 20):
            px[y * width + 1:y * width + 39] = bytes([fakes.room_byte(16)]) * 38
        for y in range(60, 79):
            px[y * width + 1:y * width + 39] = bytes([fakes.room_byte(17)]) * 38
        view = masks.parse(fakes.map_file([fakes.image_block(bytes(px), width, height)]))
        self.assertFalse(view.rotated)
        self.assertLess(view.rooms[16].box[1], view.rooms[17].box[1])
        self.assertEqual(view.room_at(5.5, 5.5), 16)
        self.assertEqual(view.room_at(5.5, 70.5), 17)

    def test_pixel_precedence(self):
        view = masks.parse(fakes.ten_r_like())
        # 0xFF is inside (not room 31), 0x07 is scan (not room 0), 0x08 is a grey wall.
        self.assertNotIn(31, view.rooms)
        self.assertNotIn(0, view.rooms)
        self.assertTrue(view.floor)
        self.assertTrue(view.grey)
        self.assertEqual(masks.CLASS_TABLE[0xFF], masks.FLOOR)
        self.assertEqual(masks.CLASS_TABLE[0x07], masks.FLOOR)
        self.assertEqual(masks.CLASS_TABLE[0x01], masks.WALL)
        self.assertEqual(masks.CLASS_TABLE[0x08], masks.GREY)
        self.assertEqual(masks.CLASS_TABLE[0x09], masks.WALL)
        self.assertEqual(masks.CLASS_TABLE[fakes.room_byte(21)], 21)

    def test_removed_pixels_are_outside(self):
        cut_raw = fakes.ten_r_like(removed=[(61, 32, 119, 59), (1, 32, 30, 59)])
        full = masks.parse(fakes.ten_r_like())
        # Remove all of room 19 and part of room 18.
        cut = masks.parse(cut_raw)
        self.assertNotIn(19, cut.rooms)
        self.assertLess(cut.rooms[18].pixels, full.rooms[18].pixels)
        self.assertEqual(cut.rooms[16].pixels, full.rooms[16].pixels)
        self.assertEqual(set(upstream_rooms(cut_raw)), set(cut.rooms))

    def test_only_commandable_rooms_get_hit_targets(self):
        js = masks.parse(fakes.ten_r_like()).as_json(commandable={16, 17})
        taps = {r["seg"]: r["tap"] for r in js["rooms"]}
        self.assertEqual(taps, {16: True, 17: True, 18: False, 19: False, 20: False})

    def test_too_many_runs_falls_back_to_boxes(self):
        with patch.dict(masks.LIMITS, {"rects": 3}):
            view = masks.parse(fakes.ten_r_like())
        self.assertTrue(view.boxes_only)
        self.assertEqual(set(view.rooms), {16, 17, 18, 19, 20})
        self.assertTrue(all(len(r.rects) == 1 for r in view.rooms.values()))
        self.assertTrue(view.as_json()["boxes"])


class HostileInputTests(SimpleTestCase):
    def bad(self, raw, why=None):
        with self.assertRaises(masks.Unsupported, msg=why):
            masks.parse(raw)

    def test_malformed_maps_are_unsupported(self):
        good = fakes.ten_r_like()
        self.bad(b"", "empty")
        self.bad(b"xx" + good[2:], "magic")
        self.bad(good[:2] + struct.pack("<H", 4) + good[4:], "short header")
        self.bad(good[:2] + struct.pack("<H", 0xFFFF) + good[4:], "header past end")
        self.bad(good[:-5], "truncated block")
        self.bad(fakes.ten_r_like(version=(2, 0)), "untested version")
        self.bad(fakes.map_file([fakes.block(1, b"\0" * 12)]), "no image block")
        img = fakes.image_block(b"\x01" * 100, 10, 10)
        self.bad(fakes.map_file([img, img]), "duplicate image")
        self.bad(fakes.map_file([fakes.image_block(b"\0" * 100, 10, 10)]), "empty map")
        self.bad(fakes.map_file([fakes.image_block(b"\x01" * 100, 10, 10)]), "no rooms")
        self.bad(fakes.map_file([fakes.block(2, b"\0" * 10, b"\0" * 4 + struct.pack("<IIII", 0, 0, 10, 10))]),
                 "payload size mismatch")
        self.bad(fakes.map_file([fakes.block(2, b"", b"\0" * 4 + struct.pack("<IIII", 0, 0, 5000, 5000))]),
                 "too large")
        self.bad(fakes.map_file([fakes.block(2, b"", b"\0" * 8)]), "short image header")
        many = [fakes.block(99, b"") for _ in range(masks.LIMITS["blocks"] + 1)]
        self.bad(fakes.map_file(many + [fakes.image_block(b"\x01" * 100, 10, 10)]), "too many blocks")

    def test_garbage_never_raises_anything_else(self):
        import random

        rng = random.Random(7)
        good = fakes.ten_r_like()
        for _ in range(300):
            data = bytearray(good)
            for _ in range(rng.randint(1, 8)):
                data[rng.randrange(len(data))] = rng.randrange(256)
            try:
                masks.parse(bytes(data))
            except masks.Unsupported:
                pass

    def test_gzip_bomb_stops_at_the_limit(self):
        buf = io.BytesIO()
        with gzip.GzipFile(fileobj=buf, mode="wb") as gz:
            chunk = b"\0" * (1024 * 1024)
            for _ in range(masks.MAX_DECOMPRESSED // len(chunk) + 4):
                gz.write(chunk)
        bomb = buf.getvalue()
        self.assertLess(len(bomb), 100_000)
        with self.assertRaises(masks.Unsupported):
            masks.bounded_gunzip(bomb)
        self.assertEqual(masks.bounded_gunzip(gzip.compress(b"rr-small")), b"rr-small")
        with self.assertRaises(masks.Unsupported):
            masks.bounded_gunzip(gzip.compress(b"x" * 1000)[:-10])

    def test_library_decompression_is_bounded(self):
        from roborock.exceptions import RoborockException
        from roborock.protocol import Utils

        masks.install_decompress_limit()
        bomb = gzip.compress(b"\0" * (masks.MAX_DECOMPRESSED + 1024))
        with self.assertRaises(RoborockException):
            Utils.decompress(bomb)
        self.assertEqual(Utils.decompress(gzip.compress(b"rr")), b"rr")
