#!/usr/bin/env python3
"""
Organize files in a directory by moving them into subfolders.
Default structure: <category>/<extension>/<file> (e.g. music/mp3/song.mp3)
"""

import argparse
import shutil
from collections import Counter
from pathlib import Path

CATEGORY_EXTENSIONS: dict[str, set[str]] = {
    "images": {
        "jpg", "jpeg", "png", "gif", "bmp", "webp", "tiff", "svg", "raw", "ico"
    },
    "music": {
        "mp3", "wav", "flac", "aac", "ogg", "m4a", "wma", "alac", "opus"
    },
    "video": {
        "mp4", "mkv", "avi", "mov", "wmv", "flv", "webm", "m4v", "mpeg", "mpg"
    },
    "text": {
        "txt", "md", "csv", "json", "xml", "yaml", "yml", "log", "pdf", "docx", "rtf"
    },
}

# Reverse mapping for fast category lookup
EXT_TO_CATEGORY: dict[str, str] = {
    ext: cat for cat, exts in CATEGORY_EXTENSIONS.items() for ext in exts
}


def get_destination_subpath(
    ext: str,
    structure_mode: str,
    uncategorized_folder: str = "other",
    no_ext_folder: str = "no_extension",
) -> Path:
    """
    Computes relative subfolder path based on structure mode.
    Modes:
      - 'category_and_ext': category/ext/ (e.g. music/mp3/)
      - 'category': category/ (e.g. music/)
      - 'ext_only': ext/ (e.g. mp3/)
    """
    category = EXT_TO_CATEGORY.get(ext) if ext else None
    ext_dir = ext if ext else no_ext_folder
    cat_dir = category if category else uncategorized_folder

    if structure_mode == "category_and_ext":
        return Path(cat_dir) / ext_dir
    elif structure_mode == "category":
        return Path(cat_dir)
    elif structure_mode == "ext_only":
        return Path(ext_dir)
    else:
        raise ValueError(f"Unknown structure mode: {structure_mode}")


def organize_directory(
    target_dir: Path,
    recursive: bool = False,
    dry_run: bool = False,
    extensions: set[str] | None = None,
    structure_mode: str = "category_and_ext",
    no_ext_folder: str = "no_extension",
    uncategorized_folder: str = "other",
    quiet: bool = False,
    stats_only: bool = False,
    include_hidden: bool = False,
) -> Counter:
    """
    Sorts files in target_dir into subdirectories based on their category/extension.

    :param target_dir: Directory containing files to organize.
    :param recursive: If True, searches subdirectories (excluding generated target folders).
    :param dry_run: If True, simulates moves without modifying the filesystem.
    :param extensions: Optional set of lowercase extensions to filter by (without leading dot).
    :param structure_mode: 'category_and_ext', 'category', or 'ext_only'.
    :param no_ext_folder: Subfolder name for files lacking an extension.
    :param uncategorized_folder: Category folder name for extensions without a known category.
    :param quiet: If True, suppresses per-file output.
    :param stats_only: If True, only print summary statistics at the end.
    :param include_hidden: If True, processes hidden files (files/dirs starting with '.'). Defaults to False.
    :return: Counter mapping extension (or 'no_extension') to number of files moved.
    """
    target_dir = target_dir.resolve()
    if not target_dir.is_dir():
        raise NotADirectoryError(f"Directory not found: {target_dir}")

    # Normalize allowed extensions if provided
    allowed_exts = {ext.lstrip(".").lower() for ext in extensions} if extensions else None

    # Track target folders we create/use so recursive scans don't move them into themselves
    created_target_folders: set[Path] = set()

    # Track counts by extension
    stats: Counter = Counter()

    # Collect files (either top-level only or recursively)
    file_iterator = list(target_dir.rglob("*") if recursive else target_dir.iterdir())

    for item in file_iterator:
        # Skip directories
        if not item.is_file():
            continue

        # Skip hidden files or files inside hidden directories by default
        if not include_hidden:
            rel_parts = item.relative_to(target_dir).parts
            if any(part.startswith(".") for part in rel_parts):
                continue

        # Prevent moving files already located inside target folders
        if any(parent in created_target_folders for parent in item.parents):
            continue

        # Determine extension (lowercase, strip leading '.')
        ext = item.suffix.lstrip(".").lower()

        # If a filter is specified, skip files whose extension does not match
        if allowed_exts is not None and ext not in allowed_exts:
            continue

        subpath = get_destination_subpath(
            ext,
            structure_mode=structure_mode,
            uncategorized_folder=uncategorized_folder,
            no_ext_folder=no_ext_folder,
        )

        dest_dir = target_dir / subpath
        created_target_folders.add(dest_dir)

        # Handle destination file path and collisions
        dest_file = dest_dir / item.name
        if dest_file.exists() and dest_file.resolve() != item.resolve():
            stem = item.stem
            suffix = item.suffix
            counter = 1
            while dest_file.exists():
                dest_file = dest_dir / f"{stem}_{counter}{suffix}"
                counter += 1

        action_msg = f"{item.relative_to(target_dir)} -> {dest_file.relative_to(target_dir)}"
        if dry_run:
            if not quiet and not stats_only:
                print(f"[DRY-RUN] Would move: {action_msg}")
        else:
            dest_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(item), str(dest_file))
            if not quiet and not stats_only:
                print(f"Moved: {action_msg}")

        stats[ext if ext else no_ext_folder] += 1

    # Print summary stats if requested
    if stats_only or not quiet:
        verb = "would be moved" if dry_run else "moved"
        if not stats:
            print("No files were moved.")
        else:
            if stats_only:
                # Direct concise statistics
                for ext_name, count in sorted(stats.items()):
                    print(f"{count} {ext_name} files {verb}")
            else:
                # Footer summary when normal per-file output is enabled
                total = sum(stats.values())
                summary_breakdown = ", ".join(f"{cnt} {e}" for e, cnt in sorted(stats.items()))
                print(f"\nDone: {total} files {verb} ({summary_breakdown})")

    return stats


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Organize files in a directory by moving them into category/extension subfolders."
    )
    parser.add_argument(
        "directory",
        nargs="?",
        default=".",
        type=Path,
        help="Path to the directory to organize (default: current directory).",
    )
    parser.add_argument(
        "-e",
        "--ext",
        "--extension",
        dest="extensions",
        action="append",
        help="Specify one or more extensions to organize (e.g. -e mp3 -e flac, or --ext .jpg). Can be used multiple times.",
    )
    parser.add_argument(
        "-r",
        "--recursive",
        "--traverse-subdirs",
        action="store_true",
        dest="recursive",
        help="Recursively organize files in subdirectories.",
    )
    parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="Preview what would happen without actually moving any files.",
    )

    # Structure options
    structure_group = parser.add_argument_group("folder structure options")
    structure_group.add_argument(
        "--by-category",
        dest="structure_mode",
        action="store_const",
        const="category",
        help="Organize into category folders only (e.g. music/song.mp3).",
    )
    parser.add_argument(
        "--by-extension-only",
        dest="structure_mode",
        action="store_const",
        const="ext_only",
        help="Organize into extension folders only (e.g. mp3/song.mp3).",
    )
    parser.set_defaults(structure_mode="category_and_ext")

    # Shorthand category filters
    category_group = parser.add_argument_group("category shorthands")
    category_group.add_argument(
        "--images",
        action="store_true",
        help=f"Filter image files ({', '.join(sorted(CATEGORY_EXTENSIONS['images']))}).",
    )
    category_group.add_argument(
        "--music",
        action="store_true",
        help=f"Filter music files ({', '.join(sorted(CATEGORY_EXTENSIONS['music']))}).",
    )
    category_group.add_argument(
        "--video",
        "--videos",
        action="store_true",
        dest="video",
        help=f"Filter video files ({', '.join(sorted(CATEGORY_EXTENSIONS['video']))}).",
    )
    category_group.add_argument(
        "--text",
        action="store_true",
        help=f"Filter text and document files ({', '.join(sorted(CATEGORY_EXTENSIONS['text']))}).",
    )

    # Output / Verbosity options
    output_group = parser.add_argument_group("verbosity options")
    verbosity_mux = output_group.add_mutually_exclusive_group()
    verbosity_mux.add_argument(
        "-s",
        "--stats",
        "--stats-only",
        dest="stats_only",
        action="store_true",
        help="Only display summary statistics (e.g. '45 mp3 files moved') without listing every file.",
    )
    verbosity_mux.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        help="Suppress all output.",
    )

    # Filtering options
    parser.add_argument(
        "--include-hidden",
        "--all",
        action="store_true",
        dest="include_hidden",
        help="Include hidden files and files in hidden directories (starting with '.') which are skipped by default.",
    )

    args = parser.parse_args()

    # Aggregate extensions from -e/--ext and category flags
    selected_exts: set[str] = set(args.extensions) if args.extensions else set()
    for cat_name, extensions_set in CATEGORY_EXTENSIONS.items():
        if getattr(args, cat_name, False):
            selected_exts.update(extensions_set)

    organize_directory(
        args.directory,
        recursive=args.recursive,
        dry_run=args.dry_run,
        extensions=selected_exts if selected_exts else None,
        structure_mode=args.structure_mode,
        quiet=args.quiet,
        stats_only=args.stats_only,
        include_hidden=args.include_hidden,
    )

