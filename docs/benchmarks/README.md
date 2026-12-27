# Transfer benchmarks

The [segment benchmark](../../scripts/benchmark/bench_segments.py) measures range throughput. The [write benchmark](../../scripts/benchmark/bench_writes.py) measures local storage. Record the source, device, concurrency, file size and elapsed time for comparisons. Keep raw measurements and local paths out of distributable packages.

## Process resources on Linux

Run from a checkout with the target package installed. Each command uses a fresh process and writes a temporary file under the current directory.

```sh
python -m scripts.benchmark.bench_resources
python -m scripts.benchmark.bench_resources --segmented
```

The benchmark feeds 16 KiB chunks through HTTPX MockTransport and checks that the transfer reported a verified SHA-256 and the expected file length. The table shows medians of five alternating runs per version on one Linux host, with 64 MiB per transfer and four workers in segmented mode.

| Mode | Version | Elapsed (s) | CPU (s) | Peak RSS (KiB) | Read bytes | Written bytes | Read calls | Write calls |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Single | 0.1.3 | 1.386 | 0.815 | 57,740 | 67,205,138 | 67,321,409 | 101 | 618 |
| Single | 0.1.4 | 0.937 | 0.324 | 56,800 | 67,205,137 | 67,312,986 | 100 | 355 |
| Single | 1.0.0 | 0.851 | 0.308 | 57,336 | 67,177,872 | 67,308,842 | 97 | 160 |
| Segmented | 0.1.3 | 1.856 | 1.602 | 57,940 | 67,205,138 | 134,578,593 | 104 | 760 |
| Segmented | 0.1.4 | 0.868 | 0.420 | 57,660 | 67,205,297 | 67,428,581 | 108 | 431 |
| Segmented | 1.0.0 | 0.766 | 0.305 | 60,512 | 67,177,872 | 67,374,869 | 97 | 196 |

CPU and elapsed time cover the download call. Peak RSS covers the whole process. Linux `/proc/self/io` counters (`rchar`, `wchar`, `syscr`, `syscw`) include metadata and journal activity. Page caching and filesystem writeback affect physical device operations. Measure device IOPS and public network throughput separately. Both modes reread the completed file to verify SHA-256. Segmented downloads also read the progress map.
