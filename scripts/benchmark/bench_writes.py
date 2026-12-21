"""Compare segment merge and direct writes on a scratch filesystem."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from cmipget.transfer.segmented import _merge_and_hash_segments
from cmipget.validation.checksum import compute_sha256


def benchmark(root: Path, blocks=16, block_size=8 * 1024**2):
    payloads = [bytes([i % 251]) * block_size for i in range(blocks)]
    expected = hashlib.sha256()
    for data in payloads:
        expected.update(data)
    result = {}
    with tempfile.TemporaryDirectory(dir=root) as tmp, ThreadPoolExecutor(4) as pool:
        base = Path(tmp)
        segments = [base / f"{i}.seg" for i in range(blocks)]
        merged = base / "merged"
        start = time.monotonic()
        list(pool.map(Path.write_bytes, segments, payloads))
        _, digest = _merge_and_hash_segments(segments, merged)
        with merged.open("rb") as fh:
            os.fsync(fh.fileno())
        result["merge_seconds"] = time.monotonic() - start
        assert digest == expected.hexdigest()
        target = base / "direct"
        start = time.monotonic()
        with target.open("wb") as out:
            out.truncate(blocks * block_size)

            def write(i):
                written = os.pwrite(out.fileno(), payloads[i], i * block_size)
                assert written == block_size

            list(pool.map(write, reversed(range(blocks))))
            os.fsync(out.fileno())
        digest = compute_sha256(target)
        result["pwrite_seconds"] = time.monotonic() - start
        assert digest == expected.hexdigest()
    return result


if __name__ == "__main__":
    print(json.dumps(benchmark(Path(sys.argv[1] if len(sys.argv) > 1 else "."))))
