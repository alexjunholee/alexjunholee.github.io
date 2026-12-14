import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from update_schedule import build_availability, build_schedule

NOW = datetime(2026, 9, 25, 12, tzinfo=timezone.utc)

def calendar(*events):
    return 'BEGIN:VCALENDAR\n' + ''.join('BEGIN:VEVENT\n' + e + '\nEND:VEVENT\n' for e in events) + 'END:VCALENDAR\n'

class AvailabilityTests(unittest.TestCase):
    def test_public_holidays_are_busy_without_publishing_names(self):
        holiday = 'DTSTART;VALUE=DATE:20260925\nDTEND;VALUE=DATE:20260926\nSUMMARY:추석\nDESCRIPTION:공휴일\nTRANSP:TRANSPARENT'
        substitute = 'DTSTART;VALUE=DATE:20261005\nDTEND;VALUE=DATE:20261006\nSUMMARY:대체공휴일\nTRANSP:TRANSPARENT'
        data = build_schedule(calendar(), calendar(holiday, substitute), NOW)
        self.assertEqual(data['busy'], [
            {'start': day + 'T09:00:00+09:00', 'end': day + 'T21:00:00+09:00', 'allDay': False}
            for day in ('2026-09-25', '2026-10-05')
        ])
        self.assertNotIn('추석', json.dumps(data, ensure_ascii=False))
        self.assertEqual(set(data['busy'][0]), {'start', 'end', 'allDay'})

    def test_holiday_and_existing_all_day_event_remain_separate(self):
        event = 'DTSTART;VALUE=DATE:20260925\nDTEND;VALUE=DATE:20260926'
        data = build_schedule(calendar(event), calendar(event+'\nTRANSP:TRANSPARENT'), NOW)
        self.assertEqual(len(data['busy']), 2)
        self.assertEqual([e['allDay'] for e in data['busy']], [True, False])

    def test_multi_day_holiday_uses_one_public_window_per_day(self):
        holiday = 'DTSTART;VALUE=DATE:20260924\nDTEND;VALUE=DATE:20260927\nTRANSP:TRANSPARENT'
        data = build_schedule(calendar(), calendar(holiday), NOW)
        self.assertEqual([(e['start'], e['end']) for e in data['busy']], [
            (day + 'T09:00:00+09:00', day + 'T21:00:00+09:00')
            for day in ('2026-09-24', '2026-09-25', '2026-09-26')
        ])

    def test_timed_holiday_feed_is_rejected(self):
        with self.assertRaisesRegex(ValueError, 'all-day public holidays'):
            build_schedule(calendar(), calendar('DTSTART:20260925T010000Z\nDTEND:20260925T020000Z'), NOW)

    def test_only_times_are_published_and_equal_times_are_merged(self):
        event = 'DTSTART:20260925T040000Z\nDTEND:20260925T080000Z\nSUMMARY:Private meeting\nDESCRIPTION:Confidential\nLOCATION:Private address\nATTENDEE:mailto:guest@example.com\nUID:secret'
        data = build_availability(calendar(event, event), NOW)
        self.assertEqual(len(data['busy']), 1)
        self.assertEqual(set(data['busy'][0]), {'start', 'end', 'allDay'})
        for private in ('Private', 'Confidential', 'guest', 'secret'):
            self.assertNotIn(private, json.dumps(data))

    def test_round_outward_and_merge_without_filling_free_half_hours(self):
        data = build_availability(calendar(
            'DTSTART:20260925T011000Z\nDTEND:20260925T013001Z',
            'DTSTART:20260925T094500\nDTEND:20260925T095000',
            'DTSTART:20260925T101500\nDTEND:20260925T102500',
            'DTSTART:20260925T113000\nDTEND:20260925T120000',
        ), NOW)
        self.assertEqual([(e['start'], e['end']) for e in data['busy']], [
            ('2026-09-25T09:30:00+09:00', '2026-09-25T11:00:00+09:00'),
            ('2026-09-25T11:30:00+09:00', '2026-09-25T12:00:00+09:00'),
        ])

    def test_clip_per_korean_day_and_omit_nights(self):
        data = build_availability(calendar(
            'DTSTART:20260923T070000\nDTEND:20260923T090000',
            'DTSTART:20260923T210000\nDTEND:20260924T090000',
            'DTSTART:20260924T114500Z\nDTEND:20260926T000100Z',
        ), NOW)
        self.assertEqual([(e['start'], e['end']) for e in data['busy']], [
            ('2026-09-24T20:30:00+09:00', '2026-09-24T21:00:00+09:00'),
            ('2026-09-25T09:00:00+09:00', '2026-09-25T21:00:00+09:00'),
            ('2026-09-26T09:00:00+09:00', '2026-09-26T09:30:00+09:00'),
        ])

    def test_all_day_and_local_time(self):
        data = build_availability(calendar('DTSTART;VALUE=DATE:20260925\nDTEND;VALUE=DATE:20260928', 'DTSTART;TZID=Asia/Seoul:20260930T133000\nDTEND;TZID=Asia/Seoul:20260930T163000'), NOW)
        self.assertTrue(data['busy'][0]['allDay'])
        self.assertEqual(data['busy'][0]['end'], '2026-09-28T00:00:00+09:00')
        self.assertEqual(data['busy'][1]['start'], '2026-09-30T13:30:00+09:00')

    def test_cancelled_transparent_and_old_events_omitted(self):
        base = 'DTSTART:20260925T040000Z\nDTEND:20260925T080000Z'
        data = build_availability(calendar(base+'\nSTATUS:CANCELLED', base+'\nTRANSP:TRANSPARENT', 'DTSTART:20250925T040000Z\nDTEND:20250925T080000Z'), NOW)
        self.assertEqual(data['busy'], [])

    def test_invalid_responses_do_not_publish_empty_availability(self):
        for raw in ('<html>Error</html>', calendar('DTSTART:20260925T040000Z'), calendar('DTSTART:20260925T040000Z\nDTEND:20260925T080000Z\nRRULE:FREQ=WEEKLY')):
            with self.assertRaises(ValueError):
                build_availability(raw, NOW)

    def test_failed_cli_refresh_preserves_previous_snapshot_byte_for_byte(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            output = root / 'schedule.json'
            previous = b'{"generatedAt":"2026-09-25T12:00:00Z","busy":[]}\n'
            output.write_bytes(previous)
            raw = root / 'calendar.ics'
            holidays = root / 'holidays.ics'
            raw.write_text('<html>upstream error</html>')
            holidays.write_text(calendar())
            result = subprocess.run([sys.executable, str(Path(__file__).with_name('update_schedule.py')),
                                     '--input', str(raw), '--holidays-input', str(holidays),
                                     '--output', str(output)], capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(output.read_bytes(), previous)
            self.assertFalse(output.with_name('schedule.json.tmp').exists())

if __name__ == '__main__':
    unittest.main()
