import json
import os
import re
import shutil
import struct
import sys
from pathlib import Path

import yaml


def load_config(path="config.yaml"):
    if not Path(path).exists():
        return {}
    with open(path) as f:
        return yaml.safe_load(f) or {}


def get_image_dimensions(filepath):
    try:
        with open(filepath, "rb") as f:
            header = f.read(32)
    except Exception:
        return 0, 0

    path_lower = str(filepath).lower()

    if path_lower.endswith(".png"):
        if header[:8] == b"\x89PNG\r\n\x1a\n":
            w = struct.unpack(">I", header[16:20])[0]
            h = struct.unpack(">I", header[20:24])[0]
            return w, h

    if path_lower.endswith((".jpg", ".jpeg")):
        try:
            with open(filepath, "rb") as f:
                f.seek(0)
                data = f.read()
                idx = 2
                while idx < len(data) - 1:
                    if data[idx] != 0xFF:
                        break
                    marker = data[idx + 1]
                    if marker in (0xC0, 0xC1, 0xC2):
                        h = struct.unpack(">H", data[idx + 5:idx + 7])[0]
                        w = struct.unpack(">H", data[idx + 7:idx + 9])[0]
                        return w, h
                    if marker == 0xD9:
                        break
                    if marker in (0xD0, 0xD1, 0xD2, 0xD3, 0xD4, 0xD5, 0xD6, 0xD7, 0xD8, 0x01):
                        idx += 2
                        continue
                    seg_len = struct.unpack(">H", data[idx + 2:idx + 4])[0]
                    idx += 2 + seg_len
        except Exception:
            pass

    if path_lower.endswith(".webp"):
        try:
            with open(filepath, "rb") as f:
                data = f.read(30)
            if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
                chunk = data[12:16]
                if chunk == b"VP8 ":
                    w = struct.unpack("<H", data[26:28])[0] & 0x3FFF
                    h = struct.unpack("<H", data[28:30])[0] & 0x3FFF
                    return w, h
                if chunk == b"VP8L":
                    bits = struct.unpack("<I", data[21:25])[0]
                    w = (bits & 0x3FFF) + 1
                    h = ((bits >> 14) & 0x3FFF) + 1
                    return w, h
                if chunk == b"VP8X":
                    w = struct.unpack("<I", data[24:27] + b"\x00")[0] + 1
                    h = struct.unpack("<I", data[27:30] + b"\x00")[0] + 1
                    return w, h
        except Exception:
            pass

    return 0, 0


def score_image(asset, article_dir, total_height, config):
    selection_cfg = config.get("hero_image_selection", {})
    skip_patterns = selection_cfg.get("skip_patterns", [])
    prefer_fmts = set(selection_cfg.get("prefer_formats", ["jpeg", "webp"]))
    top_pct = selection_cfg.get("prefer_top_n_percent", 30)
    min_bytes = selection_cfg.get("min_bytes", 50000)

    score = 0.0
    reasons = []

    filename = asset.get("filename", "").lower()
    for pat in skip_patterns:
        if pat in filename:
            return -1.0, ["SKIP: filename matches noise pattern '" + pat + "'"]

    size = asset.get("bytes", 0)
    if size < min_bytes:
        return -1.0, [f"SKIP: too small ({size} < {min_bytes} bytes)"]

    size_score = min(size / 500000.0, 1.0) * 30
    score += size_score
    reasons.append(f"size={size} -> +{size_score:.1f}")

    filepath = article_dir / asset.get("path", "")
    if filepath.exists():
        w, h = get_image_dimensions(filepath)
        if w > 0 and h > 0:
            area = w * h
            dim_score = min(area / (1600 * 1200), 1.0) * 25
            score += dim_score
            reasons.append(f"dimensions={w}x{h} -> +{dim_score:.1f}")

            aspect = w / h if h > 0 else 1.0
            if 1.2 < aspect < 2.5:
                score += 10
                reasons.append(f"landscape aspect={aspect:.2f} -> +10")
    else:
        url = asset.get("original_url", "")
        width_match = re.search(r"(\d{3,4})w", url)
        if width_match:
            est_w = int(width_match.group(1))
            if est_w >= 1000:
                score += 15
                reasons.append(f"URL-estimated width={est_w} -> +15")

    y = asset.get("y", 0)
    if total_height > 0:
        y_ratio = y / total_height
        if y_ratio < (top_pct / 100.0):
            position_score = (1.0 - y_ratio) * 20
            score += position_score
            reasons.append(f"top position y={y} ({y_ratio:.1%}) -> +{position_score:.1f}")
        else:
            penalty = min(y_ratio * 5, 10)
            score -= penalty
            reasons.append(f"lower position y={y} ({y_ratio:.1%}) -> -{penalty:.1f}")

    fmt = asset.get("format", "")
    if fmt in prefer_fmts:
        score += 5
        reasons.append(f"preferred format={fmt} -> +5")

    nearest = asset.get("nearest_text_preview", "")
    if nearest:
        near_lower = nearest.lower()
        headline_signals = ["chapter", "part", "introduction", "inside", "how", "the story", "what"]
        for signal in headline_signals:
            if signal in near_lower:
                score += 8
                reasons.append(f"near headline text '{signal}' -> +8")
                break

        people_signals = ["reporter", "photographer", "editor", "by ", "correspondent", "portrait"]
        for signal in people_signals:
            if signal in near_lower:
                score -= 15
                reasons.append(f"near byline text '{signal}' -> -15")
                break

    return score, reasons


def select_hero_image(article_dir, config=None):
    if config is None:
        config = load_config()

    article_dir = Path(article_dir)
    manifest_path = article_dir / "manifest.json"

    if not manifest_path.exists():
        print(f"ERROR: No manifest.json in {article_dir}")
        return None

    with open(manifest_path) as f:
        manifest = json.load(f)

    total_height = manifest.get("total_height_px", 0)
    assets = manifest.get("assets", [])
    images = [a for a in assets if a.get("type") == "image"]

    if not images:
        print("No images found in manifest.")
        return None

    scored = []
    for img in images:
        s, reasons = score_image(img, article_dir, total_height, config)
        if s > 0:
            scored.append((s, img, reasons))

    scored.sort(key=lambda x: x[0], reverse=True)

    if not scored:
        print("No suitable images found after scoring.")
        return None

    print(f"\nFound {len(scored)} candidate images (from {len(images)} total)")
    print(f"{'=' * 70}")

    top_n = min(5, len(scored))
    for i, (s, img, reasons) in enumerate(scored[:top_n]):
        print(f"\n  [{i + 1}] SCORE: {s:.1f}")
        print(f"      File: {img.get('path', '')}")
        print(f"      Size: {img.get('bytes', 0):,} bytes")
        print(f"      Y position: {img.get('y', 0)}")
        nearest = img.get("nearest_text_preview", "")
        if nearest:
            print(f"      Near text: {nearest[:80]}")
        for r in reasons:
            print(f"        {r}")

    print(f"\n{'=' * 70}")

    if len(scored) > 1:
        print(f"\nRecommendation: Image [1] (score {scored[0][0]:.1f})")
        choice = input("Press ENTER to accept, or type a number [1-{}]: ".format(top_n)).strip()
        if choice and choice.isdigit():
            idx = int(choice) - 1
            if 0 <= idx < top_n:
                selected = scored[idx][1]
            else:
                selected = scored[0][1]
        else:
            selected = scored[0][1]
    else:
        selected = scored[0][1]

    return selected


def prepare_for_upload(article_dir, selected_asset, config=None):
    if config is None:
        config = load_config()

    article_dir = Path(article_dir)
    src_path = article_dir / selected_asset["path"]

    if not src_path.exists():
        print(f"ERROR: Source file not found: {src_path}")
        return None

    upload_dir = article_dir / "upload_ready"
    upload_dir.mkdir(exist_ok=True)

    prep_cfg = config.get("image_prep", {})
    max_dim = prep_cfg.get("max_dimension", 2048)
    output_fmt = prep_cfg.get("output_format", "png")

    stem = src_path.stem
    clean_stem = re.sub(r"^\d{6}__IMAGE__", "", stem)

    try:
        from PIL import Image
        img = Image.open(src_path)
        if img.mode == "RGBA":
            bg = Image.new("RGB", img.size, (255, 255, 255))
            bg.paste(img, mask=img.split()[3])
            img = bg
        elif img.mode != "RGB":
            img = img.convert("RGB")

        w, h = img.size
        if max(w, h) > max_dim:
            ratio = max_dim / max(w, h)
            new_w = int(w * ratio)
            new_h = int(h * ratio)
            img = img.resize((new_w, new_h), Image.LANCZOS)
            print(f"  Resized: {w}x{h} -> {new_w}x{new_h}")

        out_name = f"hero_{clean_stem}.{output_fmt}"
        out_path = upload_dir / out_name
        if output_fmt == "png":
            img.save(out_path, "PNG")
        else:
            quality = prep_cfg.get("quality", 95)
            img.save(out_path, "JPEG", quality=quality)

        print(f"  Prepared (PIL): {out_path.name} ({out_path.stat().st_size:,} bytes)")

    except ImportError:
        out_ext = src_path.suffix
        out_name = f"hero_{clean_stem}{out_ext}"
        out_path = upload_dir / out_name
        shutil.copy2(src_path, out_path)
        print(f"  Copied (no PIL): {out_path.name} ({out_path.stat().st_size:,} bytes)")

    meta = {
        "source_file": selected_asset.get("path", ""),
        "source_url": selected_asset.get("original_url", ""),
        "source_y": selected_asset.get("y", 0),
        "nearest_text": selected_asset.get("nearest_text_preview", ""),
        "prepared_file": out_name,
    }
    meta_path = upload_dir / "hero_meta.json"
    with open(meta_path, "w") as f:
        json.dump(meta, f, indent=2)

    print(f"\n  UPLOAD THIS IMAGE TO:")
    print(f"    Meshy:     https://www.meshy.ai/workspace  (Image to 3D)")
    print(f"    Tripo:     https://www.tripo3d.ai/app  (Image to 3D)")
    print(f"    WorldLabs: https://marble.worldlabs.ai  (Create from image)")
    print(f"\n  File location: {out_path}")

    return out_path


def main():
    if len(sys.argv) < 2:
        print("Usage: python select_hero.py <article_directory> [config.yaml]")
        sys.exit(1)

    article_dir = sys.argv[1]
    config_path = sys.argv[2] if len(sys.argv) > 2 else "config.yaml"
    config = load_config(config_path)

    selected = select_hero_image(article_dir, config)
    if selected:
        prepare_for_upload(article_dir, selected, config)


if __name__ == "__main__":
    main()
