"""Check whether a file exists."""

# Import future modules
from __future__ import annotations

# Import built-in modules
import os

# Import third-party modules
from meshy_dcc_core.skill import skill_entry, skill_error, skill_success

from meshy_dcc_maya._long_path import openable


def file_exists(path: str) -> dict:
    if not path:
        return skill_error("Missing path", "path is required")
    exists = os.path.exists(openable(path))
    return skill_success("File exists" if exists else "File does not exist", path=path, exists=exists)


@skill_entry
def main(**kwargs) -> dict:
    return file_exists(**kwargs)


if __name__ == "__main__":
    from meshy_dcc_core.skill import run_main

    run_main(main)
