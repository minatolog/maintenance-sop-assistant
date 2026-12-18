"""Import the four source PDFs explicitly. Never recurse through Downloads."""

import argparse
from pathlib import Path
from ragkit.store import Library, PUBLIC
from .config import DATABASE, CATALOG


def main():
    parser = argparse.ArgumentParser(description="设备手册索引")
    parser.add_argument("folder", type=Path)
    parser.add_argument("--dense", action="store_true")
    args = parser.parse_args()
    import_manuals(Library(DATABASE), args.folder, args.dense)


def import_manuals(lib, folder, dense):
    for entry in CATALOG["sources"]:
        name = entry["file"]
        key = lib.put(
            PUBLIC,
            name,
            (folder / name).read_bytes(),
            title=entry["title"],
            kind=entry["kind"],
            scopes=entry["codes"],
            dense=dense,
        )
        doc = lib.read(PUBLIC, key)
        print(
            key,
            name,
            doc["pages"],
            "页",
            len(doc["parts"]),
            "段",
            flush=True,
        )


if __name__ == "__main__":
    main()
