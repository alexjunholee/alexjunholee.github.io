"""Build a public availability file containing start/end times only."""
import argparse
import json
import math
import re
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

PUBLIC_FEED = 'https://calendar.google.com/calendar/ical/alexjunholee%40gmail.com/public/basic.ics'
HOLIDAY_FEED = 'https://calendar.google.com/calendar/ical/ko.south_korea.official%23holiday%40group.v.calendar.google.com/public/basic.ics'
KST = ZoneInfo('Asia/Seoul')
SLOT = timedelta(minutes=30)


def public_blocks(intervals):
    """Cover every occupied half hour in each day's 09:00–21:00 KST window."""
    blocks = []
    for begin, finish in intervals:
        day = datetime.combine(begin.date(), time(), KST)
        while day < finish:
            opening = day + timedelta(hours=9)
            closing = day + timedelta(hours=21)
            a, b = max(begin, opening), min(finish, closing)
            if a < b:
                # Round outward. An end exactly on a boundary stays there.
                first = math.floor((a - opening) / SLOT)
                last = math.ceil((b - opening) / SLOT)
                blocks.append((opening + first * SLOT, opening + last * SLOT))
            day += timedelta(days=1)

    merged = []
    for a, b in sorted(blocks):
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(b, merged[-1][1]))
        else:
            merged.append((a, b))
    return merged


def parse_date(line):
    name, value = line.split(':', 1)
    if 'VALUE=DATE' in name:
        return datetime.strptime(value, '%Y%m%d').replace(tzinfo=KST), True
    zone = re.search(r'TZID=([^;:]+)', name)
    if value.endswith('Z'):
        return datetime.strptime(value, '%Y%m%dT%H%M%SZ').replace(tzinfo=timezone.utc), False
    return datetime.strptime(value, '%Y%m%dT%H%M%S').replace(tzinfo=ZoneInfo(zone.group(1)) if zone else KST), False


def build_availability(ical, now, *, public_holidays=False):
    unfolded = re.sub(r'\r?\n[ \t]', '', ical)
    if not unfolded.startswith('BEGIN:VCALENDAR') or 'END:VCALENDAR' not in unfolded:
        raise ValueError('Invalid calendar response')
    today = now.astimezone(KST).date()
    start = datetime.combine(today - timedelta(days=today.weekday()), time(), KST)
    end = start + timedelta(days=35)
    busy = []
    timed = []
    for block in re.findall(r'BEGIN:VEVENT\r?\n(.*?)END:VEVENT', unfolded, re.S):
        lines = block.splitlines()
        if 'STATUS:CANCELLED' in lines or ('TRANSP:TRANSPARENT' in lines and not public_holidays):
            continue
        if any(line.startswith('RRULE:') for line in lines):
            raise ValueError('Expected expanded public busy intervals')
        begin = next((x for x in lines if re.match(r'DTSTART[;:]', x)), None)
        finish = next((x for x in lines if re.match(r'DTEND[;:]', x)), None)
        if not begin or not finish:
            raise ValueError('Busy interval missing start or end')
        a, all_day = parse_date(begin)
        b, end_is_date = parse_date(finish)
        if b <= a:
            raise ValueError('Invalid busy interval')
        if b <= start or a >= end:
            continue
        if public_holidays and not (all_day and end_is_date):
            raise ValueError('Expected all-day public holidays')
        # Holidays cover the entire public window. Use explicit hours so even
        # older clients distinguish them from personal 09:00–18:00 all-day events.
        if all_day and not public_holidays:
            busy.append({'start': a.isoformat(), 'end': b.isoformat(), 'allDay': True})
        else:
            timed.append((max(a.astimezone(KST), start), min(b.astimezone(KST), end)))
    for a, b in public_blocks(timed):
        busy.append({'start': a.isoformat(), 'end': b.isoformat(), 'allDay': False})
    return {'generatedAt': now.isoformat(), 'windowStart': start.isoformat(), 'windowEnd': end.isoformat(),
            'busy': sorted(busy, key=lambda event: event['start'])}


def build_schedule(ical, holidays, now):
    data = build_availability(ical, now)
    holiday_data = build_availability(holidays, now, public_holidays=True)
    data['busy'] = sorted(data['busy'] + holiday_data['busy'], key=lambda event: event['start'])
    return data


def read_feed(url):
    request = Request(url, headers={'User-Agent': 'Schedule availability updater'})
    with urlopen(request, timeout=30) as response:
        return response.read().decode('utf-8-sig')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--input', type=Path)
    parser.add_argument('--holidays-input', type=Path)
    parser.add_argument('--output', type=Path, default=Path('schedule.json'))
    args = parser.parse_args()
    raw = args.input.read_text() if args.input else read_feed(PUBLIC_FEED)
    holidays = args.holidays_input.read_text() if args.holidays_input else read_feed(HOLIDAY_FEED)
    data = build_schedule(raw, holidays, datetime.now(timezone.utc))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    # Replace the last successful snapshot only after the complete file is written.
    temporary = args.output.with_name(args.output.name + '.tmp')
    temporary.write_text(json.dumps(data, ensure_ascii=False, separators=(',', ':')) + '\n')
    temporary.replace(args.output)
    print('Updated public availability: %d intervals' % len(data['busy']))
