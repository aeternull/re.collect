from datetime import UTC, datetime
import unittest
from zoneinfo import ZoneInfo
from re_collect.dates import resolve


class DateTests(unittest.TestCase):
    def date(self, tags=None, name="unknown", video=False, now=None):
        return resolve(tags or {}, video, name, ZoneInfo("Europe/Kyiv"), 1900,
                       now or datetime(2027, 1, 1, tzinfo=UTC))

    def test_names(self):
        for name, ms in [('2026-11-21-21-42-34-565.jpg',565),
                         ('Screenshot_20261121-214234.png',0),
                         ('IMG_20261121_214234.jpg',0), ('VID_20261121_214234.mp4',0),
                         ('2026-11-21_21-42-34',0), ('2026-11-21_21-42-34_1001.jpg',0)]:
            with self.subTest(name=name):
                result = self.date(name=name)
                self.assertEqual(result.source, 'filename')
                self.assertEqual(result.instant.replace(tzinfo=None),
                                 datetime(2026,11,21,21,42,34,ms*1000))

    def test_invalid(self):
        for name in ['IMG_20260229_000000', 'foo20260101_000000', 'IMG_20260101_000000_extra',
                     '1899-12-31_23-59-59', '2028-01-01_00-00-00', '2026-01-01_24-00-00']:
            self.assertIsNone(self.date(name=name).instant)
        self.assertIsNone(self.date({'CreateDate':'2020:01:01 00:00:00'}).instant)

    def test_strict_clock_ranges(self):
        for clock in ("24:00:00", "25:00:00", "23:60:00", "23:59:60"):
            with self.subTest(clock=clock):
                name = "IMG_20260101_" + clock.replace(":", "")
                self.assertIsNone(self.date(name=name).instant)
                tags = {"ExifIFD:DateTimeOriginal": "2026:01:01 " + clock}
                self.assertIsNone(self.date(tags).instant)
                video = {"Keys:CreationDate": "2026-01-01T" + clock + ".000Z"}
                self.assertIsNone(self.date(video, video=True).instant)
                fallback = self.date(tags, "IMG_20260101_235959.jpg")
                self.assertEqual(fallback.source, "filename")
                self.assertEqual(fallback.instant.isoformat(), "2026-01-01T23:59:59+02:00")

    def test_photo_priority(self):
        tags = {'ExifIFD:DateTimeOriginal':'2020:01:01 01:00:00',
                'ExifIFD:OffsetTimeOriginal':'+05:00',
                'ExifIFD:CreateDate':'2021-01-01T10:00:00',
                'ExifIFD:OffsetTimeDigitized':'-01:30'}
        result = self.date(tags, 'IMG_20220101_000000')
        self.assertEqual(result.instant.isoformat(), '2019-12-31T22:00:00+02:00')
        self.assertEqual(result.conflicts, ('ExifIFD:CreateDate','filename'))
        tags['ExifIFD:OffsetTimeOriginal'] = '+01:60'
        self.assertEqual(self.date(tags).instant.hour, 13)

    def test_video(self):
        tags = {'Keys:CreationDate':'2020:01:01 11:00:00-03:00',
                'QuickTime:CreateDate':'2020:01:01 22:00:00',
                'Track10:MediaCreateDate':'2020:01:01 03:00:00',
                'Track2:MediaCreateDate':'2020:01:01 04:00:00',
                'Track1:TrackCreateDate':'2020:01:01 05:00:00'}
        self.assertEqual(self.date(tags,video=True).instant.hour,16)
        tags['Keys:CreationDate'] = '2020:01:01 11:00:00'
        self.assertEqual(self.date(tags,video=True).instant.day,2)
        tags['QuickTime:CreateDate'] = '0000:00:00 00:00:00'
        self.assertEqual(self.date(tags,video=True).instant.hour,6)
        del tags['Track2:MediaCreateDate'], tags['Track10:MediaCreateDate']
        self.assertEqual(self.date(tags,video=True).instant.hour,7)

    def test_dst(self):
        result = self.date({'ExifIFD:DateTimeOriginal':'2024:03:31 03:30:00'},
                           'IMG_20241027_033000.jpg')
        self.assertEqual(result.source, 'filename')
        self.assertEqual(result.instant.fold, 0)
        self.assertEqual(result.instant.utcoffset().total_seconds(), 10800)

    def test_future_fraction(self):
        now = datetime(2025,1,1,tzinfo=UTC)
        self.assertIsNone(self.date({'QuickTime:CreateDate':'2025:01:01 00:00:00.001'},
                                    video=True,now=now).instant)
        self.assertEqual(self.date({'QuickTime:CreateDate':'2025:01:01 00:00:00Z'},
                                   video=True,now=now).instant,now)

    def test_pxl_utc_crosses_local_day_boundary(self):
        name = "PXL_20260101_230000000.jpg"
        self.assertEqual(self.date(name=name).instant.isoformat(), "2026-01-02T01:00:00+02:00")
        tags = {"ExifIFD:DateTimeOriginal": "2026:01:01 22:00:00Z"}
        self.assertEqual(self.date(tags, name).instant.isoformat(), "2026-01-02T00:00:00+02:00")
        self.assertEqual(self.date(name="PXL_20260701_214234123.jpg").instant.isoformat(),
                         "2026-07-02T00:42:34.123000+03:00")
        self.assertEqual(self.date(name="IMG_20260701_214234.jpg").instant.hour, 21)
