# ruff: noqa: INP001
import argparse
import logging
import sqlite3
from contextlib import closing
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from time import sleep


def refresh_snapshot(profile: Path, destination: Path) -> None:
    source = (profile / 'cookies.sqlite').resolve(strict=True)
    if source.parent == destination.resolve():
        raise ValueError('Snapshot destination must differ from the Firefox profile')
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    destination.chmod(0o700)
    with TemporaryDirectory(dir=destination, prefix='.stage-') as stage:
        staged_source = Path(stage) / 'source.sqlite'
        snapshot = Path(stage) / 'cookies.sqlite'
        # Firefox can hold an exclusive lock; replay a private WAL copy instead.
        wal = source.with_name('cookies.sqlite-wal')
        if wal.exists():
            copyfile(wal, staged_source.with_name('source.sqlite-wal'))
        copyfile(source, staged_source)
        with (
            closing(sqlite3.connect(staged_source)) as original,
            closing(sqlite3.connect(snapshot)) as backup,
        ):
            if original.execute('PRAGMA quick_check').fetchone() != ('ok',):
                raise sqlite3.DatabaseError('Cookie snapshot failed integrity check')
            original.backup(backup)
        snapshot.chmod(0o600)
        snapshot.replace(destination / 'cookies.sqlite')


def main() -> None:
    parser = argparse.ArgumentParser(
        description='Refresh a private Firefox cookie snapshot every 20 seconds'
    )
    parser.add_argument('profile', type=Path)
    parser.add_argument('destination', type=Path)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    while True:
        try:
            refresh_snapshot(args.profile, args.destination)
        except (OSError, sqlite3.Error):
            logging.exception('Cookie snapshot failed; keeping the previous snapshot')
        else:
            logging.info('Cookie snapshot refreshed')
        sleep(20)


if __name__ == '__main__':
    main()
