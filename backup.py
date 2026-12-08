"""Create a PostgreSQL custom-format backup from the local Compose service."""

import argparse
from datetime import datetime, timezone
from pathlib import Path
import subprocess
import tempfile


def backup(directory):
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / datetime.now(timezone.utc).strftime(
        "labaccess-%Y%m%dT%H%M%S%fZ.dump"
    )
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as out:
        pending = Path(out.name)
        try:
            subprocess.run(
                [
                    "docker",
                    "compose",
                    "exec",
                    "-T",
                    "db",
                    "pg_dump",
                    "-U",
                    "lab",
                    "-Fc",
                    "labaccess",
                ],
                stdout=out,
                check=True,
            )
        except BaseException:
            out.close()
            pending.unlink(missing_ok=True)
            raise
    pending.replace(target)
    print(target)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    backup(parser.parse_args().directory)
