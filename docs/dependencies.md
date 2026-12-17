# Dependencies and licenses

Pinned in `requirements.txt` (versions checked against the installed package metadata).

| Package | Version | License | Use |
| --- | --- | --- | --- |
| playwright | 1.65.3 | Apache-2.0 | Edge automation |
| greenlet | 3.5.6 | MIT AND PSF-2.0 | Playwright dependency |
| Pillow | 13.0.0 | MIT-CMU | Image handling |
| psutil | 7.2.2 | BSD-3-Clause | Process and load checks |
| pystray | 0.19.5 | **LGPL-3.0** | System tray icon |

`pystray` is LGPL-3.0: it is installed unmodified as a separate dependency from PyPI and is not vendored or modified here.
If you redistribute a bundled build (for example a frozen executable), you must comply with the LGPL for that package.
The project ships no third-party fonts, images or other assets. Transitive dependencies are installed by `pip` and carry their own licenses.

**Project license:** [MIT](../LICENSE), Copyright (c) 2026 Sethires. The MIT License covers this project's own source only.
It does not relicense any dependency: each package above keeps its own license and notices, which apply to you when you install or redistribute it.
