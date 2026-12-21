import hashlib

from cmipget import (
    DownloadPlan,
    PlannedFile,
    Query,
)

DATA = b"climate data" * 1024


def plan(root, n=1):
    files = [
        PlannedFile(
            project="cmip6",
            dataset_id="ds",
            filename=f"{i}.nc",
            dest_path=str(root / f"{i}.nc"),
            size_bytes=len(DATA),
            variable_id="tos",
            sha256=hashlib.sha256(DATA).hexdigest(),
            urls=[f"https://node.example.org/{i}.nc"],
        )
        for i in range(n)
    ]
    return DownloadPlan(
        query=Query(project="cmip6"),
        output_dir=str(root),
        layout="flat",
        total_files=n,
        files_to_download=n,
        files_skipped=0,
        total_bytes=n * len(DATA),
        bytes_to_download=n * len(DATA),
        free_disk_bytes=10**9,
        disk_ok=True,
        exceeds_limit=False,
        files=files,
    )
