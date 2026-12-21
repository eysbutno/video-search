"""Add captions to files and folders, and rebuild the search index with them.

Fuzzy captions are free text that nudges search results; hard captions are exact tags.
Both can be set on a file or a folder, and a folder's captions cover everything under it.

Paths are MEGA paths (starting with /) or local ones for files added with ingest.py --file.
A path that no ingested file matches is refused, in case it's a typo; use --folder to
caption a folder before ingesting it.

Usage:
  python scripts/caption.py fuzzy /Videos/Japan "trip to Japan with family, spring 2024"
  python scripts/caption.py unfuzzy /Videos/Japan
  python scripts/caption.py tag /Videos/Japan/a.mp4 dog beach
  python scripts/caption.py untag /Videos/Japan/a.mp4 beach
  python scripts/caption.py list
  python scripts/caption.py reindex    # needed for fuzzy caption changes to affect search
"""

import argparse
import sys
from pathlib import Path
from sqlite3 import Connection

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))  # so vsearch imports when run as a script

from vsearch import db  # noqa: E402

# vsearch.embed and vsearch.search are imported where they're used: they load torch and
# FAISS, which tagging doesn't need.

REINDEX_HINT = "Run `python scripts/caption.py reindex` to apply this to search."


def _embed_model() -> str:
    with open(ROOT / "config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)["models"]["embed_model"]


def _resolve(conn: Connection, path: str, is_folder: bool) -> list[dict[str, str]]:
    """Return the db keyword arguments for each file or folder at path.

    There can be several, since MEGA allows files with the same name in one folder.
    """
    if not path.startswith("/"):
        path = str(Path(path).resolve())
    path = db.normalize_folder(path)
    if is_folder:
        return [{"folder": path}]
    files = db.file_paths(conn)
    if handles := [h for h, p in files.items() if db.normalize_folder(p) == path]:
        return [{"handle": h} for h in handles]
    if any(path in db.parent_folders(p) for p in files.values()):
        return [{"folder": path}]
    raise ValueError(f"no known file or folder at {path} (use --folder if it's a new folder)")


def set_fuzzy(conn: Connection, targets: list[dict[str, str]], caption: str) -> None:
    from vsearch.embed import embed_text

    caption = caption.strip()
    if not caption:
        raise ValueError("the caption is empty (use unfuzzy to remove one)")
    vec = embed_text(caption)
    for target in targets:
        db.set_fuzzy_caption(conn, caption, _embed_model(), vec, **target)


def print_all(conn: Connection) -> None:
    paths = db.file_paths(conn)
    lines = [
        (r["folder"] or paths[r["mega_handle"]], f'fuzzy: {r["caption"]}')
        for r in db.list_fuzzy_captions(conn)
    ] + [
        (r["folder"] or paths[r["mega_handle"]], f'tag: {r["tag"]}') for r in db.list_tags(conn)
    ]
    for path, text in sorted(lines):
        print(f"{path}  {text}")


def reindex(conn: Connection) -> None:
    """Rebuild the index, first embedding again any caption made with another model."""
    from vsearch.search import build_index

    model = _embed_model()
    for row in db.list_fuzzy_captions(conn):
        if row["model"] != model:
            set_fuzzy(conn, [{"handle": row["mega_handle"]} if row["folder"] is None
                             else {"folder": row["folder"]}], row["caption"])
    build_index(conn)


def main() -> None:
    parser = argparse.ArgumentParser(description="Caption files and folders.")
    commands = parser.add_subparsers(dest="command", required=True)
    target = argparse.ArgumentParser(add_help=False)
    target.add_argument("path", help="MEGA or local path of a file or folder")
    target.add_argument("--folder", action="store_true", help="path is a folder, even if unknown")

    fuzzy = commands.add_parser("fuzzy", parents=[target], help="set the fuzzy caption")
    fuzzy.add_argument("caption")
    commands.add_parser("unfuzzy", parents=[target], help="remove the fuzzy caption")
    tag = commands.add_parser("tag", parents=[target], help="add tags")
    tag.add_argument("tags", nargs="+")
    untag = commands.add_parser("untag", parents=[target], help="remove tags")
    untag.add_argument("tags", nargs="+")
    commands.add_parser("list", help="show all captions and tags")
    commands.add_parser("reindex", help="rebuild the search index with the current captions")
    args = parser.parse_args()

    conn = db.connect()
    try:
        if args.command == "list":
            print_all(conn)
            return
        if args.command == "reindex":
            reindex(conn)
            print("Index rebuilt")
            return

        targets = _resolve(conn, args.path, args.folder)
        if args.command == "fuzzy":
            set_fuzzy(conn, targets, args.caption)
            print(f"Caption set. {REINDEX_HINT}")
        elif args.command == "unfuzzy":
            removed = [db.remove_fuzzy_caption(conn, **t) for t in targets]
            print(f"Caption removed. {REINDEX_HINT}" if any(removed) else "It has no fuzzy caption")
        elif args.command == "tag":
            for t in targets:
                db.add_tags(conn, args.tags, **t)
            print("Tags added")
        else:
            print(f"Removed {sum(db.remove_tags(conn, args.tags, **t) for t in targets)} tags")
    except ValueError as e:
        parser.error(str(e))
    finally:
        conn.close()


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="replace")  # file names may not fit the console encoding
    main()
