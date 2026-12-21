"""Fixed operations for a networkless, read-only container. No model-supplied code."""

import base64
import io
import json
import math
import resource
import statistics
import subprocess
import sys
import tempfile


def calculate(values: list[float]) -> dict:
    result = {
        "count": len(values),
        "sum": math.fsum(values),
        "mean": statistics.mean(values),
        "median": statistics.median(values),
        "min": min(values),
        "max": max(values),
        "population_stddev": statistics.pstdev(values),
    }
    if len(values) > 1:
        result["slope_per_index"] = statistics.linear_regression(range(len(values)), values).slope
        result["quartiles"] = statistics.quantiles(values, method="inclusive")
        q1, _, q3 = result["quartiles"]
        margin = 1.5 * (q3 - q1)
        low, high = q1 - margin, q3 + margin
        result["outlier_fences_1_5_iqr"] = [low, high]
        result["outlier_count_1_5_iqr"] = sum(x < low or x > high for x in values)
    return result


def extract(encoded: str) -> str:
    raw = base64.b64decode(encoded, validate=True)
    if not raw.startswith(b"%PDF-"):
        raise ValueError
    with tempfile.TemporaryFile() as output:
        subprocess.run(
            ["/usr/bin/pdftotext", "-enc", "UTF-8", "-", "-"],
            input=raw,
            stdout=output,
            stderr=subprocess.DEVNULL,
            timeout=8,
            check=True,
        )
        output.seek(0)
        text = output.read(192001).decode("utf-8")
    if len(text) > 48000 or not text.strip():
        raise ValueError
    return text


def normalize_image(encoded: str) -> str:
    from PIL import Image, ImageOps

    raw = base64.b64decode(encoded, validate=True)
    if len(raw) > 2_000_000:
        raise ValueError
    with Image.open(io.BytesIO(raw), formats=("PNG", "JPEG")) as source:
        if (
            max(source.size) > 8192
            or source.width * source.height > 12_000_000
            or getattr(source, "n_frames", 1) != 1
        ):
            raise ValueError
        source.load()
        source.thumbnail((1536, 1536), Image.Resampling.LANCZOS)
        pixels = ImageOps.exif_transpose(source).convert("RGBA")
        # A fresh canvas discards metadata and obscured pixels under transparency.
        clean = Image.new("RGB", pixels.size, "white")
        clean.paste(pixels, mask=pixels.getchannel("A"))
    for edge, quality in ((1536, 90), (1280, 80), (960, 75), (720, 70), (512, 60), (320, 55)):
        clean.thumbnail((edge, edge), Image.Resampling.LANCZOS)
        output = io.BytesIO()
        clean.save(output, "JPEG", quality=quality, optimize=True)
        if output.tell() <= 60_000:
            return base64.b64encode(output.getvalue()).decode("ascii")
    raise ValueError


if __name__ == "__main__":
    resource.setrlimit(resource.RLIMIT_FSIZE, (256000, 256000))
    resource.setrlimit(resource.RLIMIT_CPU, (10, 10))
    resource.setrlimit(resource.RLIMIT_AS, (512 * 1024**2, 512 * 1024**2))
    frame = json.loads(sys.stdin.buffer.readline(3000000))
    if "image_base64" in frame:
        data = normalize_image(frame["image_base64"])
    elif "pdf_base64" in frame:
        data = extract(frame["pdf_base64"])
    else:
        data = calculate(frame["values"])
    print(json.dumps({"data": data}, allow_nan=False))
