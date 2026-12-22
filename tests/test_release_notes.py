"""Publication requires the requested version's finished release notes."""
from datetime import date
from pathlib import Path
import re
from unittest import TestCase

from scripts.release_notes import next_version, release_notes


class ReleaseNotesTests(TestCase):
    def test_calendar_release_notes_use_full_links_to_the_guides(self):
        changelog = (Path(__file__).resolve().parents[1] / 'CHANGELOG.md').read_text()
        for version in re.findall(r'^## \[(\d{2}\.[\d.]+)\]', changelog, re.MULTILINE):
            with self.subTest(version=version):
                self.assertNotRegex(release_notes(changelog, version), r'\]\((?:\./)?docs/')

    def test_extracts_only_the_requested_version_and_keeps_subheadings(self):
        text = '# Changelog\n\n## [5.1.0] — 2026-11-16\n\n### Fixed\n\n- A failure.\n\n## [5.0.0] — 2026-11-13\nOld notes.\n'
        self.assertEqual(release_notes(text, '5.1.0'), '### Fixed\n\n- A failure.\n')

    def test_refuses_unreleased_missing_empty_duplicate_and_invalid_dates(self):
        for text in (
            '## [5.1.0] — Unreleased\n- Pending.\n',
            '## [5.0.0] — 2026-11-13\n- Older.\n',
            '## [5.1.0] — 2026-11-16\n\n## [5.0.0] — 2026-11-13\n- Older.\n',
            '## [5.1.0] — 2026-11-16\n- First.\n## [5.1.0] — 2026-11-16\n- Second.\n',
            '## [5.1.0] — 2026-02-30\n- Invalid date.\n',
        ):
            with self.subTest(text=text), self.assertRaises(ValueError):
                release_notes(text, '5.1.0')

    def test_calendar_versions_increase_across_a_day_and_year(self):
        notes = '## [6.1.2] — 2026-12-08\nEarlier release.\n'
        for day, hour, expected in (
            (date(2026, 12, 8), 0, '26.12.8'),
            (date(2026, 12, 8), 0, '26.12.8.0.1'),
            (date(2026, 12, 8), 0, '26.12.8.0.2'),
            (date(2026, 12, 8), 14, '26.12.8.14'),
            (date(2026, 12, 8), 14, '26.12.8.14.1'),
            (date(2026, 12, 8), 23, '26.12.8.23'),
            (date(2026, 12, 9), 1, '26.12.9'),
            (date(2027, 1, 1), 17, '27.1.1'),
        ):
            with self.subTest(expected=expected):
                self.assertEqual(next_version(day, hour, notes), expected)
                notes = f'## [{expected}] — {day}\nThis release.\n' + notes
                self.assertEqual(release_notes(notes, expected, for_publication=True), 'This release.\n')

    def test_publication_refuses_wrong_date_hour_or_sequence(self):
        earlier = '## [26.12.8.14] — 2026-12-08\nPrevious release.\n'
        for version in ('6.1.3', '26.12.9', '26.12.08.15', '26.12.8.13',
                        '26.12.8.14.0', '26.12.8.14.2', '26.12.8.15.1',
                        '26.12.8.24', '26.12.8.15.0.0'):
            with self.subTest(version=version), self.assertRaises(ValueError):
                release_notes(f'## [{version}] — 2026-12-08\nThis release.\n' + earlier, version, for_publication=True)
        with self.assertRaises(ValueError):
            next_version(date(2026, 12, 7), 15, earlier)

    def test_sequence_increases_after_nine_releases_in_one_hour(self):
        notes = '## [26.12.8.14.9] — 2026-12-08\nPrevious release.\n'
        self.assertEqual(next_version(date(2026, 12, 8), 14, notes), '26.12.8.14.10')
