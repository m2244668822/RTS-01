# License review scope

The following root LICENSE files were inspected at the exact pinned upstream
commits in upstream-lock.json. Git blob IDs identify the reviewed files.

| Upstream | License at root | LICENSE blob |
| --- | --- | --- |
| DBOS | MIT | fbfc96becbfce6026378db95a29dc68a6bfb3979 |
| Temporal server | MIT | 3349f76795f4409cba6ae18ea56adf9fbd8346f3 |
| LangGraph | MIT | fc0602feecdd6748623c852ab534e1ca612673c7 |
| OpenTelemetry Python | Apache-2.0 | 261eeb9e9f8b2b4b0d119366dda99c6fd7d35c64 |
| Inspect AI | MIT | 72fc87742ef8a944fab4f28fe6231696c62f2fa4 |
| Temporal Python SDK | MIT | c7f1b9e7e809f4134614fdd5bd1b00c5e3a8df87 |

The accompanying dependency inventory records installed wheel metadata for
Windows and Python 3.13. It does not replace inspection of each distribution's
license texts, notices, bundled components, or platform-specific dependencies.
The hashed lock includes other platform variants. Review those artifacts and
their notices before redistribution. The source commits and runtime wheels have
separate provenance. No legal clearance or production certification is claimed.

## Metadata exceptions

The installed agent-client-protocol 1.1.0 wheel includes an Apache-2.0
LICENSE, and tiktoken 0.14.0 includes an MIT LICENSE. The sqlite-vec 0.1.9
wheel has no license file in its distribution metadata. Its PyPI page lists
MIT and Apache-2.0. Confirm the applicable license and bundled notices before
redistributing it. The httpx2-jsfetch lock entry applies only to Emscripten
and was not installed in the Windows inventory.

Source: https://pypi.org/project/sqlite-vec/0.1.9/
