"""Fixed operations for a networkless, read-only container. No model-supplied code."""

import base64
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


if __name__ == "__main__":
    resource.setrlimit(resource.RLIMIT_FSIZE, (256000, 256000))
    resource.setrlimit(resource.RLIMIT_CPU, (10, 10))
    resource.setrlimit(resource.RLIMIT_AS, (512 * 1024**2, 512 * 1024**2))
    frame = json.loads(sys.stdin.buffer.readline(3000000))
    data = extract(frame["pdf_base64"]) if "pdf_base64" in frame else calculate(frame["values"])
    print(json.dumps({"data": data}, allow_nan=False))
