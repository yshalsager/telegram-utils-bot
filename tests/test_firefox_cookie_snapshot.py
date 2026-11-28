import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from scripts.firefox_cookie_snapshot import refresh_snapshot


class FirefoxCookieSnapshotTest(TestCase):
    def test_snapshot_includes_wal_updates_and_is_private(self) -> None:
        with TemporaryDirectory() as directory:
            profile = Path(directory) / 'profile'
            profile.mkdir()
            destination = Path(directory) / 'snapshot'
            with closing(sqlite3.connect(profile / 'cookies.sqlite')) as source:
                source.execute('PRAGMA locking_mode=EXCLUSIVE')
                source.execute('PRAGMA journal_mode=WAL')
                source.execute('CREATE TABLE cookies (value TEXT)')
                source.execute("INSERT INTO cookies VALUES ('first')")
                source.commit()
                refresh_snapshot(profile, destination)
                source.execute("UPDATE cookies SET value = 'rotated'")
                source.commit()
                assert (profile / 'cookies.sqlite-wal').stat().st_size > 0
                refresh_snapshot(profile, destination)
                with closing(sqlite3.connect(destination / 'cookies.sqlite')) as snapshot:
                    assert snapshot.execute('SELECT value FROM cookies').fetchone() == ('rotated',)
            assert destination.stat().st_mode & 0o777 == 0o700
            assert (destination / 'cookies.sqlite').stat().st_mode & 0o777 == 0o600

    def test_failed_refresh_keeps_previous_snapshot(self) -> None:
        with TemporaryDirectory() as directory:
            destination = Path(directory) / 'snapshot'
            destination.mkdir()
            snapshot = destination / 'cookies.sqlite'
            snapshot.write_bytes(b'previous snapshot')
            with self.assertRaises(FileNotFoundError):  # noqa: PT027
                refresh_snapshot(Path(directory) / 'missing', destination)
            assert snapshot.read_bytes() == b'previous snapshot'
            profile = Path(directory) / 'profile'
            profile.mkdir()
            (profile / 'cookies.sqlite').write_bytes(b'corrupt database')
            with self.assertRaises(sqlite3.DatabaseError):  # noqa: PT027
                refresh_snapshot(profile, destination)
            assert snapshot.read_bytes() == b'previous snapshot'

    def test_rejects_overwriting_live_profile(self) -> None:
        with TemporaryDirectory() as directory:
            profile = Path(directory)
            (profile / 'cookies.sqlite').touch()
            with self.assertRaises(ValueError):  # noqa: PT027
                refresh_snapshot(profile, profile)
