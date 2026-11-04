#!/usr/bin/env python3
"""
Crop whitespace (and near-white margins) from images with optional aspect ratio fitting
and interactive visual preview/confirmation dialog or automated batch execution.
"""

import argparse
import io
import os
import sys
from pathlib import Path
from typing import List, Optional, Tuple

from PIL import Image, ImageChops

SUPPORTED_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".bmp",
    ".tiff",
    ".tif",
}


def parse_ratio(ratio_str: Optional[str]) -> Optional[float]:
    """Parse aspect ratio string like '1:1', '16:9', '4:3', '1.5' into float (width / height)."""
    if not ratio_str:
        return None
    cleaned = ratio_str.strip()
    if ":" in cleaned:
        parts = cleaned.split(":")
        if len(parts) != 2:
            raise ValueError(f"Invalid aspect ratio '{ratio_str}'. Expected format like '1:1' or '16:9'.")
        w, h = float(parts[0]), float(parts[1])
        if w <= 0 or h <= 0:
            raise ValueError(f"Ratio components must be positive numbers, got '{ratio_str}'.")
        return w / h
    elif "/" in cleaned:
        parts = cleaned.split("/")
        if len(parts) != 2:
            raise ValueError(f"Invalid aspect ratio '{ratio_str}'. Expected format like '1/1' or '16/9'.")
        w, h = float(parts[0]), float(parts[1])
        if w <= 0 or h <= 0:
            raise ValueError(f"Ratio components must be positive numbers, got '{ratio_str}'.")
        return w / h
    else:
        val = float(cleaned)
        if val <= 0:
            raise ValueError(f"Aspect ratio must be > 0, got '{ratio_str}'.")
        return val


def find_whitespace_bbox(img: Image.Image, threshold: int = 250, margin: int = 0) -> Optional[Tuple[int, int, int, int]]:
    """
    Find bounding box containing non-whitespace content.
    `threshold` determines what is considered 'white' (255 = only pure white, 250 = near white).
    `margin` adds extra padding in pixels around the detected content.
    Returns (left, top, right, bottom) or None if image is entirely whitespace.
    """
    # Convert image to RGB (or RGBA) to evaluate colors
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        # Has alpha channel
        rgba = img.convert("RGBA")
        r, g, b, a = rgba.split()
        
        # Consider transparent pixels as background
        # Also consider pixels where RGB are all >= threshold as whitespace
        # Create mask of content: (a > 10) AND NOT (r >= thresh and g >= thresh and b >= thresh)
        def is_white_channel(c):
            return c.point(lambda p: 255 if p >= threshold else 0)

        r_white = is_white_channel(r)
        g_white = is_white_channel(g)
        b_white = is_white_channel(b)

        # Intersect white channels -> pixel is white if r & g & b are all >= threshold
        rgb_white = ImageChops.darker(ImageChops.darker(r_white, g_white), b_white)
        # Content is where rgb is NOT white -> invert rgb_white
        rgb_content = ImageChops.invert(rgb_white)

        # Alpha content: alpha > 10
        alpha_content = a.point(lambda p: 255 if p > 10 else 0)
        
        # Combined content mask
        content_mask = ImageChops.darker(rgb_content, alpha_content)
        bbox = content_mask.getbbox()
    else:
        # Standard RGB / L / etc.
        rgb = img.convert("RGB")
        # Invert such that near-white becomes near-black (< 255 - threshold)
        inv = ImageChops.invert(rgb)
        diff_threshold = 255 - threshold
        # Pixels with inverted value > diff_threshold are considered content
        mask = inv.convert("L").point(lambda p: 255 if p > diff_threshold else 0)
        bbox = mask.getbbox()

    if not bbox:
        return None

    left, top, right, bottom = bbox
    width, height = img.size

    # Apply extra margin/padding if requested
    if margin > 0:
        left = max(0, left - margin)
        top = max(0, top - margin)
        right = min(width, right + margin)
        bottom = min(height, bottom + margin)

    return (left, top, right, bottom)


def apply_aspect_ratio(
    bbox: Tuple[int, int, int, int],
    orig_size: Tuple[int, int],
    target_ratio: Optional[float],
) -> Tuple[int, int, int, int]:
    """
    Adjust the bounding box to match target_ratio (target_width / target_height)
    while keeping the content inside the box and staying within original image bounds.
    """
    if target_ratio is None:
        return bbox

    left, top, right, bottom = bbox
    orig_w, orig_h = orig_size
    box_w = right - left
    box_h = bottom - top

    if box_w <= 0 or box_h <= 0:
        return bbox

    current_ratio = box_w / box_h

    if current_ratio < target_ratio:
        # Box is too tall / narrow -> expand width
        new_w = round(box_h * target_ratio)
        if new_w > orig_w:
            # Cannot expand width enough without exceeding original bounds, so constrain by orig_w and adjust height
            new_w = orig_w
            new_h = round(new_w / target_ratio)
        else:
            new_h = box_h
    else:
        # Box is too wide / short -> expand height
        new_h = round(box_w / target_ratio)
        if new_h > orig_h:
            # Cannot expand height enough without exceeding original bounds, constrain by orig_h and adjust width
            new_h = orig_h
            new_w = round(new_h * target_ratio)
        else:
            new_w = box_w

    # Center the new box around the original bounding box center
    center_x = (left + right) / 2.0
    center_y = (top + bottom) / 2.0

    new_left = round(center_x - new_w / 2.0)
    new_top = round(center_y - new_h / 2.0)
    new_right = new_left + new_w
    new_bottom = new_top + new_h

    # Shift box if it falls outside boundaries [0, orig_w] and [0, orig_h]
    if new_left < 0:
        new_right += -new_left
        new_left = 0
    if new_right > orig_w:
        new_left -= (new_right - orig_w)
        new_right = orig_w
        if new_left < 0:
            new_left = 0

    if new_top < 0:
        new_bottom += -new_top
        new_top = 0
    if new_bottom > orig_h:
        new_top -= (new_bottom - orig_h)
        new_bottom = orig_h
        if new_top < 0:
            new_top = 0

    return (max(0, new_left), max(0, new_top), min(orig_w, new_right), min(orig_h, new_bottom))


class VisualConfirmationGUI:
    """Tkinter-based preview & visual confirmation dialog for image crop."""

    def __init__(self, target_ratio_str: Optional[str] = None):
        import tkinter as tk
        from tkinter import ttk

        self.tk = tk
        self.ttk = ttk
        self.root = tk.Tk()
        self.root.title("Image Whitespace Crop Confirmation")
        self.root.geometry("1020x760")
        self.root.minsize(800, 600)

        self.user_choice: Optional[str] = None  # 'save', 'skip', 'auto_all', 'abort'
        self.target_ratio_str = target_ratio_str
        self._current_orig_img: Optional[Image.Image] = None
        self._current_cropped_img: Optional[Image.Image] = None
        self._orig_tk_img = None
        self._crop_tk_img = None

        self._build_ui()

    def _build_ui(self):
        # Header info frame
        top_frame = self.ttk.Frame(self.root, padding="10 8 10 4")
        top_frame.pack(fill=self.tk.X)

        self.title_label = self.ttk.Label(
            top_frame,
            text="",
            font=("TkDefaultFont", 11, "bold"),
            anchor="w",
        )
        self.title_label.pack(fill=self.tk.X)

        self.meta_label = self.ttk.Label(
            top_frame,
            text="",
            font=("TkDefaultFont", 9),
            foreground="#555555",
            anchor="w",
        )
        self.meta_label.pack(fill=self.tk.X, pady=(2, 0))

        # Preview comparison area
        preview_frame = self.ttk.Frame(self.root, padding="10 5 10 5")
        preview_frame.pack(fill=self.tk.BOTH, expand=True)

        # Left: Original Image
        left_sub = self.ttk.LabelFrame(preview_frame, text=" Original (with crop box in red) ", padding="6")
        left_sub.pack(side=self.tk.LEFT, fill=self.tk.BOTH, expand=True, padx=(0, 5))

        self.orig_canvas = self.tk.Canvas(left_sub, bg="#202020", highlightthickness=0)
        self.orig_canvas.pack(fill=self.tk.BOTH, expand=True)

        # Right: Cropped Preview
        right_sub = self.ttk.LabelFrame(preview_frame, text=" Cropped Preview ", padding="6")
        right_sub.pack(side=self.tk.RIGHT, fill=self.tk.BOTH, expand=True, padx=(5, 0))

        self.crop_canvas = self.tk.Canvas(right_sub, bg="#202020", highlightthickness=0)
        self.crop_canvas.pack(fill=self.tk.BOTH, expand=True)

        # Action bar at bottom
        btn_frame = self.ttk.Frame(self.root, padding="10 10 10 10")
        btn_frame.pack(fill=self.tk.X)

        # Left side helper / keyboard shortcut text
        keys_hint = self.ttk.Label(
            btn_frame,
            text="Shortcuts: [Enter/Space] Crop & Save  |  [S] Skip  |  [A] Auto All  |  [Esc] Quit",
            font=("TkDefaultFont", 9),
            foreground="#666666",
        )
        keys_hint.pack(side=self.tk.LEFT)

        # Right side action buttons
        btn_box = self.ttk.Frame(btn_frame)
        btn_box.pack(side=self.tk.RIGHT)

        self.btn_quit = self.ttk.Button(btn_box, text="Abort / Exit", command=self._on_abort)
        self.btn_quit.pack(side=self.tk.LEFT, padx=4)

        self.btn_skip = self.ttk.Button(btn_box, text="Skip Image", command=self._on_skip)
        self.btn_skip.pack(side=self.tk.LEFT, padx=4)

        self.btn_auto = self.ttk.Button(btn_box, text="Auto All Remaining", command=self._on_auto_all)
        self.btn_auto.pack(side=self.tk.LEFT, padx=4)

        self.btn_save = self.ttk.Button(btn_box, text="Crop & Save", command=self._on_save, default="active")
        self.btn_save.pack(side=self.tk.LEFT, padx=4)

        # Key bindings
        self.root.bind("<Return>", lambda e: self._on_save())
        self.root.bind("<space>", lambda e: self._on_save())
        self.root.bind("<s>", lambda e: self._on_skip())
        self.root.bind("<a>", lambda e: self._on_auto_all())
        self.root.bind("<Escape>", lambda e: self._on_abort())
        self.root.protocol("WM_DELETE_WINDOW", self._on_abort)

    def _on_save(self):
        self.user_choice = "save"
        self.root.quit()

    def _on_skip(self):
        self.user_choice = "skip"
        self.root.quit()

    def _on_auto_all(self):
        self.user_choice = "auto_all"
        self.root.quit()

    def _on_abort(self):
        self.user_choice = "abort"
        self.root.quit()

    def _render_image_on_canvas(
        self,
        canvas,
        img: Image.Image,
        overlay_bbox: Optional[Tuple[int, int, int, int]] = None,
    ):
        canvas.delete("all")
        c_width = canvas.winfo_width()
        c_height = canvas.winfo_height()

        if c_width <= 1 or c_height <= 1:
            # Canvas not yet rendered, force an update
            self.root.update_idletasks()
            c_width = max(canvas.winfo_width(), 350)
            c_height = max(canvas.winfo_height(), 350)

        img_w, img_h = img.size
        # Fit image in canvas preserving aspect ratio
        scale = min(c_width / img_w, c_height / img_h, 1.0)
        disp_w = max(1, int(img_w * scale))
        disp_h = max(1, int(img_h * scale))

        resized = img.resize((disp_w, disp_h), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        resized.save(buf, format="PNG")
        tk_img = self.tk.PhotoImage(data=buf.getvalue())

        offset_x = (c_width - disp_w) // 2
        offset_y = (c_height - disp_h) // 2

        canvas.create_image(offset_x, offset_y, anchor=self.tk.NW, image=tk_img)

        # Draw overlay box if requested
        if overlay_bbox:
            l, t, r, b = overlay_bbox
            box_l = offset_x + int(l * scale)
            box_t = offset_y + int(t * scale)
            box_r = offset_x + int(r * scale)
            box_b = offset_y + int(b * scale)
            canvas.create_rectangle(box_l, box_t, box_r, box_b, outline="#ff2222", width=2)

        return tk_img

    def confirm_crop(
        self,
        img_path: Path,
        orig_img: Image.Image,
        cropped_img: Image.Image,
        crop_bbox: Tuple[int, int, int, int],
        current_index: int,
        total_count: int,
    ) -> str:
        """Display visual dialog for user confirmation. Returns choice: save, skip, auto_all, abort."""
        self.user_choice = None
        orig_w, orig_h = orig_img.size
        crop_w, crop_h = cropped_img.size

        ratio_info = f", Ratio constraint: {self.target_ratio_str}" if self.target_ratio_str else ""
        self.title_label.config(
            text=f"[{current_index}/{total_count}] {img_path.name}"
        )
        self.meta_label.config(
            text=(
                f"Path: {img_path}  |  Original: {orig_w}x{orig_h}  ->  "
                f"Cropped: {crop_w}x{crop_h} (Saved {((1 - (crop_w * crop_h) / (orig_w * orig_h)) * 100):.1f}% area){ratio_info}"
            )
        )

        self.root.update_idletasks()
        self._orig_tk_img = self._render_image_on_canvas(self.orig_canvas, orig_img, overlay_bbox=crop_bbox)
        self._crop_tk_img = self._render_image_on_canvas(self.crop_canvas, cropped_img)

        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()
        self.root.mainloop()

        return self.user_choice or "abort"

    def close(self):
        try:
            self.root.destroy()
        except Exception:
            pass


def collect_images(paths: List[Path], recursive: bool = False) -> List[Path]:
    """Gather all valid image files from given paths."""
    found: List[Path] = []
    for p in paths:
        if p.is_file():
            if p.suffix.lower() in SUPPORTED_EXTENSIONS:
                found.append(p)
        elif p.is_dir():
            pattern = "**/*" if recursive else "*"
            for item in p.glob(pattern):
                if item.is_file() and item.suffix.lower() in SUPPORTED_EXTENSIONS:
                    found.append(item)
    return sorted(list(set(found)))


def save_cropped_image(
    cropped_img: Image.Image,
    src_path: Path,
    output_dir: Optional[Path] = None,
    overwrite: bool = False,
    suffix: str = "",
) -> Path:
    """Save cropped image safely preserving format and ICC profile if present."""
    if output_dir:
        output_dir.mkdir(parents=True, exist_ok=True)
        dest_path = output_dir / f"{src_path.stem}{suffix}{src_path.suffix}"
    elif overwrite:
        dest_path = src_path
    else:
        # Default when neither overwrite nor output_dir is given: add suffix or _cropped
        actual_suffix = suffix if suffix else "_cropped"
        dest_path = src_path.parent / f"{src_path.stem}{actual_suffix}{src_path.suffix}"

    # Preserve parameters like icc_profile if available
    save_params = {}
    if "icc_profile" in cropped_img.info:
        save_params["icc_profile"] = cropped_img.info["icc_profile"]

    # JPEG does not support RGBA
    ext = dest_path.suffix.lower()
    if ext in (".jpg", ".jpeg") and cropped_img.mode in ("RGBA", "P", "LA"):
        to_save = cropped_img.convert("RGB")
    else:
        to_save = cropped_img

    to_save.save(dest_path, **save_params)
    return dest_path


def main():
    parser = argparse.ArgumentParser(
        description="Crop whitespace from images with interactive visual preview or automated batch processing.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Interactively confirm crops for all images in a folder
  python3 crop_whitespace.py /path/to/images

  # Automatically crop without confirmation prompts
  python3 crop_whitespace.py /path/to/images --auto

  # Crop with a specific aspect ratio (e.g. 1:1 square, 16:9 widescreen, 4:3)
  python3 crop_whitespace.py /path/to/images --ratio 1:1 --auto

  # Save results to a separate directory
  python3 crop_whitespace.py ./images --output ./cropped --auto

  # Adjust whitespace sensitivity (default: 250) and margin padding (default: 0px)
  python3 crop_whitespace.py image.png --threshold 245 --margin 10
        """,
    )

    parser.add_argument(
        "paths",
        nargs="+",
        type=Path,
        help="One or more image files or directories to process.",
    )
    parser.add_argument(
        "-a",
        "--auto",
        action="store_true",
        help="Run automatically without showing visual confirmation dialog.",
    )
    parser.add_argument(
        "-r",
        "--ratio",
        type=str,
        default=None,
        help="Enforce specific aspect ratio (e.g., '1:1', '16:9', '4:3', '3:2', or float '1.5').",
    )
    parser.add_argument(
        "-t",
        "--threshold",
        type=int,
        default=250,
        help="Brightness threshold (0-255) for whitespace detection. Default: 250 (near-white).",
    )
    parser.add_argument(
        "-m",
        "--margin",
        type=int,
        default=0,
        help="Additional margin/padding in pixels to preserve around the content. Default: 0.",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Output directory to save cropped images. If omitted, files are saved with a suffix or in-place.",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite original images in-place (use with caution).",
    )
    parser.add_argument(
        "--suffix",
        type=str,
        default="",
        help="Suffix to append to output filename (e.g. '_cropped'). Default: '_cropped' when not overwriting.",
    )
    parser.add_argument(
        "--recursive",
        action="store_true",
        help="Scan directories recursively.",
    )

    args = parser.parse_args()

    # Validate threshold
    if not (0 <= args.threshold <= 255):
        print(f"Error: --threshold must be between 0 and 255 (got {args.threshold})", file=sys.stderr)
        sys.exit(1)

    # Validate aspect ratio
    target_ratio: Optional[float] = None
    if args.ratio:
        try:
            target_ratio = parse_ratio(args.ratio)
        except ValueError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)

    # Collect images
    image_files = collect_images(args.paths, recursive=args.recursive)
    if not image_files:
        print("No matching image files found.")
        sys.exit(0)

    print(f"Found {len(image_files)} image(s) to process.")
    if target_ratio:
        print(f"Target aspect ratio: {args.ratio} ({target_ratio:.3f})")
    print(f"Threshold: {args.threshold}, Margin: {args.margin}px, Mode: {'Automatic' if args.auto else 'Interactive confirmation'}")

    gui: Optional[VisualConfirmationGUI] = None
    auto_mode = args.auto

    if not auto_mode:
        # Check if display is available for GUI
        if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            print("Warning: No graphical display detected. Falling back to automatic mode.")
            auto_mode = True
        else:
            try:
                gui = VisualConfirmationGUI(target_ratio_str=args.ratio)
            except Exception as e:
                print(f"Warning: Failed to initialize visual confirmation GUI ({e}). Falling back to automatic mode.")
                auto_mode = True

    cropped_count = 0
    skipped_count = 0

    try:
        for idx, img_path in enumerate(image_files, 1):
            try:
                with Image.open(img_path) as orig_img:
                    # Load fully into memory
                    orig_img.load()
                    w, h = orig_img.size

                    bbox = find_whitespace_bbox(orig_img, threshold=args.threshold, margin=args.margin)
                    if not bbox:
                        print(f"[{idx}/{len(image_files)}] {img_path.name}: Entirely whitespace or blank. Skipping.")
                        skipped_count += 1
                        continue

                    # Adjust for target ratio
                    crop_bbox = apply_aspect_ratio(bbox, (w, h), target_ratio)

                    # Check if any crop is actually needed
                    if crop_bbox == (0, 0, w, h):
                        print(f"[{idx}/{len(image_files)}] {img_path.name}: No whitespace to crop. Skipping.")
                        skipped_count += 1
                        continue

                    cropped_img = orig_img.crop(crop_bbox)

                    if not auto_mode and gui is not None:
                        choice = gui.confirm_crop(
                            img_path=img_path,
                            orig_img=orig_img,
                            cropped_img=cropped_img,
                            crop_bbox=crop_bbox,
                            current_index=idx,
                            total_count=len(image_files),
                        )

                        if choice == "abort":
                            print("\nOperation aborted by user.")
                            break
                        elif choice == "skip":
                            print(f"[{idx}/{len(image_files)}] {img_path.name}: Skipped by user.")
                            skipped_count += 1
                            continue
                        elif choice == "auto_all":
                            print("\nSwitching to automatic mode for remaining images...")
                            auto_mode = True
                            gui.close()
                            gui = None

                    # Save
                    dest = save_cropped_image(
                        cropped_img=cropped_img,
                        src_path=img_path,
                        output_dir=args.output,
                        overwrite=args.overwrite,
                        suffix=args.suffix,
                    )
                    cropped_count += 1
                    crop_w, crop_h = cropped_img.size
                    print(f"[{idx}/{len(image_files)}] Saved {dest} ({w}x{h} -> {crop_w}x{crop_h})")

            except Exception as e:
                print(f"[{idx}/{len(image_files)}] Error processing {img_path}: {e}", file=sys.stderr)
                skipped_count += 1

    finally:
        if gui:
            gui.close()

    print("\nSummary:")
    print(f"  Total processed: {len(image_files)}")
    print(f"  Successfully cropped: {cropped_count}")
    print(f"  Skipped / unchanged: {skipped_count}")


if __name__ == "__main__":
    main()
