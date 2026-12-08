"""Choose a calendar version or check its dated notes before publication."""
import argparse
from datetime import date, datetime, timezone
from pathlib import Path
import re


def next_version(day, hour, earlier_notes):
    """Choose the shortest version for this UTC date and hour."""
    previous = max(
        (tuple(map(int, number.split('.')))
         for number in re.findall(r'^## \[([0-9]+(?:\.[0-9]+)+)\]', earlier_notes, re.MULTILINE)),
        default=(),
    )
    parts = (day.year % 100, day.month, day.day)
    if parts < previous[:3]:
        raise ValueError('Release date precedes the latest recorded version.')
    if parts == previous[:3]:
        previous_hour = previous[3] if len(previous) > 3 else 0
        if hour < previous_hour:
            raise ValueError('Release hour precedes the latest recorded version.')
        parts += (hour,)
        if hour == previous_hour:
            sequence = previous[4] if len(previous) > 4 else 0
            parts += (sequence + 1,)
    return '.'.join(map(str, parts))


def release_notes(changelog, version, *, for_publication=False):
    headings = list(re.finditer(r'^## \[([^\]]+)\](.*)$', changelog, re.MULTILINE))
    matches = [(index, heading) for index, heading in enumerate(headings) if heading[1] == version]
    if len(matches) != 1:
        raise ValueError(f'Expected one changelog entry for {version}.')
    index, heading = matches[0]
    dated = re.fullmatch(r'\s*—\s*(\d{4}-\d{2}-\d{2})\s*', heading[2])
    if not dated:
        raise ValueError(f'Changelog entry for {version} must have a release date.')
    day = date.fromisoformat(dated[1])
    end = headings[index + 1].start() if index + 1 < len(headings) else len(changelog)
    if for_publication:
        parts = version.split('.')
        hour = int(parts[3]) if len(parts) > 3 else 0
        if not 0 <= hour <= 23:
            raise ValueError('Release hour must be a UTC hour from 0 to 23.')
        expected = next_version(day, hour, changelog[:heading.start()] + changelog[end:])
        if version != expected:
            raise ValueError(f'Expected version {expected} for the release dated {day}.')
    notes = changelog[heading.end():end].strip()
    if not notes:
        raise ValueError(f'Changelog entry for {version} is empty.')
    return notes + '\n'


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--next-version', action='store_true')
    action.add_argument('--publish', metavar='VERSION', help='check the version and print its release notes')
    action.add_argument('version', nargs='?', help='print notes from the changelog')
    args = parser.parse_args()
    changelog = Path('CHANGELOG.md').read_text()
    if args.next_version:
        now = datetime.now(timezone.utc)
        print(next_version(now.date(), now.hour, changelog))
    else:
        print(release_notes(changelog, args.publish or args.version, for_publication=bool(args.publish)), end='')
