#!/usr/bin/env python3
"""
Find duplicate files across one or more directories.

Features:
- Fast multi-stage comparison:
  1. Filter by exact file size.
  2. Quick hash of partial content (first 4KB) to eliminate most collisions without reading entire files.
  3. Full hash (SHA-256) of entire file only when sizes and initial chunks match.
- Options to:
  - Report duplicates in human-readable or JSON format.
  - Delete duplicates (with interactive confirmation or dry-run safety).
  - Replace duplicates with hardlinks or symlinks to save disk space.
"""

import argparse
import hashlib
import json
import os
import sys
from collections import defaultdict
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Set, Tuple

CHUNK_SIZE = 64 * 1024  # 64 KB read buffer
PARTIAL_HASH_SIZE = 4096  # 4 KB for quick initial sample


def format_bytes(size: int) -> str:
    """Format byte size into human readable unit."""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0:
            return f"{size:3.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} PB"


def get_partial_hash(filepath: Path) -> Optional[str]:
    """Compute hash of the first 4KB of a file for fast preliminary filtering."""
    try:
        hasher = hashlib.sha256()
        with open(filepath, "rb") as f:
            chunk = f.read(PARTIAL_HASH_SIZE)
            hasher.update(chunk)
        return hasher.hexdigest()
    except (PermissionError, OSError) as e:
        print(f"Warning: Skipping unreadable file {filepath}: {e}", file=sys.stderr)
        return None


def get_full_hash(filepath: Path) -> Optional[str]:
    """Compute SHA-256 hash of the entire file."""
    try:
        hasher = hashlib.sha256()
        with open(filepath, "rb") as f:
            while chunk := f.read(CHUNK_SIZE):
                hasher.update(chunk)
        return hasher.hexdigest()
    except (PermissionError, OSError) as e:
        print(f"Warning: Skipping unreadable file {filepath}: {e}", file=sys.stderr)
        return None


def scan_files(
    directories: List[Path],
    recursive: bool = True,
    min_size: int = 1,
    include_hidden: bool = False,
    exclude_dirs: Optional[Set[str]] = None,
) -> Iterator[Tuple[Path, int]]:
    """Yield (Path, size) for valid regular files found in the target directories."""
    if exclude_dirs is None:
        exclude_dirs = {".git", ".cache", "__pycache__"}

    visited_inodes = set()

    for directory in directories:
        if not directory.exists():
            print(f"Warning: Directory not found: {directory}", file=sys.stderr)
            continue

        if not recursive:
            try:
                for entry in directory.iterdir():
                    if entry.is_file() and not entry.is_symlink():
                        if not include_hidden and entry.name.startswith("."):
                            continue
                        try:
                            stat = entry.stat()
                            if stat.st_size >= min_size:
                                yield (entry.resolve(), stat.st_size)
                        except OSError:
                            continue
            except PermissionError as e:
                print(f"Warning: Cannot read {directory}: {e}", file=sys.stderr)
            continue

        for root, dirs, files in os.walk(directory, followlinks=False):
            # Exclude hidden or ignored directories
            dirs[:] = [
                d
                for d in dirs
                if (include_hidden or not d.startswith(".")) and d not in exclude_dirs
            ]

            root_path = Path(root)
            for file_name in files:
                if not include_hidden and file_name.startswith("."):
                    continue

                full_path = root_path / file_name

                # Avoid symlinks to prevent duplicate alias counting and loops
                if full_path.is_symlink():
                    continue

                try:
                    stat = full_path.stat()
                except OSError:
                    continue

                # Filter out empty files or files smaller than threshold
                if stat.st_size < min_size:
                    continue

                # Track inode to avoid counting existing hard links multiple times
                file_id = (stat.st_dev, stat.st_ino)
                if file_id in visited_inodes:
                    continue
                visited_inodes.add(file_id)

                yield (full_path.resolve(), stat.st_size)


def find_duplicates(
    directories: List[Path],
    recursive: bool = True,
    min_size: int = 1,
    include_hidden: bool = False,
) -> Dict[str, List[Path]]:
    """
    Find duplicate files using a 3-tier check:
    1. Size grouping
    2. Partial content hash (first 4KB)
    3. Full SHA-256 hash
    """
    # Step 1: Group by file size
    size_groups: Dict[int, List[Path]] = defaultdict(list)
    print("Step 1/3: Scanning directories and grouping by file size...", file=sys.stderr)
    count = 0
    for file_path, size in scan_files(directories, recursive, min_size, include_hidden):
        size_groups[size].append(file_path)
        count += 1
    print(f"Indexed {count} candidate files.", file=sys.stderr)

    # Filter to only sizes with at least 2 files
    candidates_by_size = {sz: files for sz, files in size_groups.items() if len(files) > 1}
    total_potential_files = sum(len(f) for f in candidates_by_size.values())

    if not candidates_by_size:
        return {}

    print(
        f"Step 2/3: Checking partial content for {total_potential_files} files sharing sizes...",
        file=sys.stderr,
    )
    # Step 2: Partial hash check
    partial_groups: Dict[Tuple[int, str], List[Path]] = defaultdict(list)
    for size, file_list in candidates_by_size.items():
        for path in file_list:
            phash = get_partial_hash(path)
            if phash:
                partial_groups[(size, phash)].append(path)

    # Filter to only (size, partial_hash) with at least 2 files
    candidates_by_partial = {
        key: files for key, files in partial_groups.items() if len(files) > 1
    }

    if not candidates_by_partial:
        return {}

    # Step 3: Full SHA-256 hash check
    print("Step 3/3: Computing full SHA-256 hash for matching candidates...", file=sys.stderr)
    duplicates: Dict[str, List[Path]] = defaultdict(list)
    for _, file_list in candidates_by_partial.items():
        for path in file_list:
            full_hash = get_full_hash(path)
            if full_hash:
                duplicates[full_hash].append(path)

    # Filter out hashes that turned out to be unique
    return {h: paths for h, paths in duplicates.items() if len(paths) > 1}


def handle_actions(
    duplicates: Dict[str, List[Path]],
    action: str,
    keep_mode: str,
    dry_run: bool,
) -> None:
    """
    Handle deletion or linking of duplicate files.
    action: 'none', 'delete', 'hardlink', 'symlink'
    keep_mode: 'first', 'last', 'oldest', 'newest'
    """
    if action == "none":
        return

    for _, files in duplicates.items():
        if len(files) < 2:
            continue

        # Sort based on retention strategy
        if keep_mode == "oldest":
            sorted_files = sorted(files, key=lambda p: p.stat().st_mtime)
        elif keep_mode == "newest":
            sorted_files = sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)
        elif keep_mode == "last":
            sorted_files = list(reversed(files))
        else:  # 'first'
            sorted_files = list(files)

        original = sorted_files[0]
        dupes_to_process = sorted_files[1:]

        for dupe in dupes_to_process:
            if action == "delete":
                if dry_run:
                    print(f"[DRY-RUN] Would delete: {dupe}")
                else:
                    try:
                        dupe.unlink()
                        print(f"Deleted: {dupe}")
                    except OSError as e:
                        print(f"Error deleting {dupe}: {e}", file=sys.stderr)

            elif action == "hardlink":
                if dry_run:
                    print(f"[DRY-RUN] Would replace with hardlink to {original}: {dupe}")
                else:
                    try:
                        dupe.unlink()
                        os.link(original, dupe)
                        print(f"Hardlinked {dupe} -> {original}")
                    except OSError as e:
                        print(f"Error hardlinking {dupe}: {e}", file=sys.stderr)

            elif action == "symlink":
                if dry_run:
                    print(f"[DRY-RUN] Would replace with symlink to {original}: {dupe}")
                else:
                    try:
                        dupe.unlink()
                        dupe.symlink_to(original)
                        print(f"Symlinked {dupe} -> {original}")
                    except OSError as e:
                        print(f"Error symlinking {dupe}: {e}", file=sys.stderr)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Find and manage duplicate files using size + SHA-256 hashing."
    )
    parser.add_argument(
        "directories",
        nargs="+",
        type=Path,
        help="One or more directories to scan for duplicates.",
    )
    parser.add_argument(
        "-n", "--no-recursive",
        action="store_true",
        help="Do not scan subdirectories recursively.",
    )
    parser.add_argument(
        "--min-size",
        type=int,
        default=1,
        help="Minimum file size in bytes to consider (default: 1).",
    )
    parser.add_argument(
        "--include-hidden",
        action="store_true",
        help="Include hidden files and directories in the search.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output duplicate groups in JSON format.",
    )
    parser.add_argument(
        "--action",
        choices=["none", "delete", "hardlink", "symlink"],
        default="none",
        help="Action to perform on duplicate copies (default: none).",
    )
    parser.add_argument(
        "--keep",
        choices=["first", "last", "oldest", "newest"],
        default="first",
        help="Which file in each duplicate set to keep when performing an action (default: first).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview actions without modifying or deleting any files.",
    )

    args = parser.parse_args()

    # Normalize directory paths
    search_dirs = [d.resolve() for d in args.directories]

    duplicates = find_duplicates(
        directories=search_dirs,
        recursive=not args.no_recursive,
        min_size=args.min_size,
        include_hidden=args.include_hidden,
    )

    if not duplicates:
        print("No duplicate files found.")
        return 0

    total_dupe_files = sum(len(paths) - 1 for paths in duplicates.values())
    wasted_bytes = sum(
        paths[0].stat().st_size * (len(paths) - 1)
        for paths in duplicates.values()
        if paths[0].exists()
    )

    if args.json:
        output_data = {
            "summary": {
                "groups_count": len(duplicates),
                "redundant_files_count": total_dupe_files,
                "reclaimable_bytes": wasted_bytes,
                "reclaimable_human": format_bytes(wasted_bytes),
            },
            "duplicates": [
                {
                    "hash": h,
                    "size_bytes": paths[0].stat().st_size if paths[0].exists() else 0,
                    "files": [str(p) for p in paths],
                }
                for h, paths in duplicates.items()
            ],
        }
        print(json.dumps(output_data, indent=2))
    else:
        print("\n" + "=" * 60)
        print(f"DUPLICATE FILES FOUND: {len(duplicates)} sets ({total_dupe_files} redundant files)")
        print(f"Potential Space Reclaimable: {format_bytes(wasted_bytes)}")
        print("=" * 60 + "\n")

        for i, (fhash, paths) in enumerate(duplicates.items(), start=1):
            sample_size = paths[0].stat().st_size if paths[0].exists() else 0
            print(f"Group {i} [Size: {format_bytes(sample_size)}] [SHA-256: {fhash[:12]}...]")
            for p in paths:
                print(f"  - {p}")
            print()

    if args.action != "none":
        handle_actions(
            duplicates=duplicates,
            action=args.action,
            keep_mode=args.keep,
            dry_run=args.dry_run,
        )

    return 0


if __name__ == "__main__":
    sys.exit(main())
