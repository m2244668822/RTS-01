# Third-party notice review

## Scope and evidence

This engineering review covers the Python 3.13 x86-64 Windows and Linux
installations of requirements.lock. The inventories record package versions,
wheel tags, license metadata, hashes of legal files and shared libraries, and
the lock hash. Windows was generated from the installed environment. Linux was
generated from hash-verified Linux wheels without executing them. CI checks the
Linux inventory against its actual installation.

- [Windows inventory](third-party-notices-windows-py313.json)
- [Linux inventory](third-party-notices-linux-py313.json)
- [Pinned upstream license review](license-review.md)

The inventory identifies files for review. Its text signals are search hints and
can match a reference inside another license. They do not determine which
license applies. A shared-library flag can also refer to a package's own
extension. Statically linked components may not be individually visible.
The inventories exclude other platforms and do not establish a relationship
between runtime wheels and the separately pinned source commits.

## Review results

| Item | Evidence and disposition |
| --- | --- |
| Notices and attribution | Both platforms contain notice or author files for beautifulsoup4, boto3, botocore, jsonpointer, propcache, pygments, requests, requests-toolbelt, s3transfer, sqlalchemy and yarl. Preserve applicable notices and attribution with any redistributed artifacts. Botocore's NOTICE also identifies vendored requests, urllib3 and CA certificates. |
| pathlib-abc 0.5.2 | The bundled LICENSE.txt identifies the Python Software Foundation agreement. The inventory recognizes this text. |
| sqlite-vec 0.1.9 | The wheels contain no bundled license file. PyPI lists MIT and Apache-2.0. The upstream v0.1.9 tag has [MIT](https://github.com/asg017/sqlite-vec/blob/v0.1.9/LICENSE-MIT) and [Apache-2.0](https://github.com/asg017/sqlite-vec/blob/v0.1.9/LICENSE-APACHE) license files with Git blob IDs 9c106bc48c760f7ed9f5b8255dea7adeef029cbe and abbef71fa08fc8040d469ea4e6e99f0ff8edd6cb. The tag does not prove the wheel's build provenance. Confirm the applicable license and collect notices before redistribution. |
| psycopg and psycopg-binary 3.3.11 | Both declare LGPL-3.0-only. The binary wheel includes libpq and OpenSSL libraries on Windows and additional shared libraries on Linux. Before redistribution, review the applicable LGPL/GPL requirements, replacement or relinking and source availability as applicable, plus each bundled library's notices. |
| NumPy 2.5.5 | The wheel includes multiple license texts and a native OpenBLAS library. Its metadata lists BSD-3-Clause, 0BSD, MIT, Zlib and CC0-1.0. References to GNU licenses in the combined text do not alone establish that NumPy is AGPL-licensed. Review bundled component terms for the specific distribution. |
| certifi and meteorjson | certifi identifies MPL-2.0. meteorjson declares MPL-2.0 AND (Apache-2.0 OR MIT) and ships the corresponding license files. Review applicable file-level source and notice obligations before distributing covered files. |

The local synthetic tests use installed packages. This review does not approve
redistribution, certify every bundled component, or cover a production image.
For a release, identify the exact artifacts being shipped, preserve their
applicable license and NOTICE texts, resolve native and statically linked
component obligations, and obtain the appropriate legal review.

License texts for reference are the [Apache License 2.0](https://www.apache.org/licenses/LICENSE-2.0),
[Mozilla Public License 2.0](https://www.mozilla.org/en-US/MPL/2.0/) and
[GNU LGPL 3.0](https://www.gnu.org/licenses/lgpl-3.0.html).

## Reproduce

In a clean Python 3.13 x86-64 environment, install the hashed lock, run
`python -m pip check`, then run the matching command.

- Linux `python -m integration.notice_inventory --platform linux-x86_64 --check integration/third-party-notices-linux-py313.json`
- Windows `python -m integration.notice_inventory --platform windows-x86_64 --check integration/third-party-notices-windows-py313.json`

Use `--output <file>` in place of `--check <file>` to generate a candidate
inventory after an intentional lock update. Review changes to notices and
shared libraries before accepting the new inventory.
