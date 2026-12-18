# Local upload API

The desktop controller can accept NC jobs from trusted local programs. It has no endpoint for starting jobs, sending commands or updating firmware. It is off by default.

## macOS setup

The patch targets community controller v2.3.0 (8dc7f14). Skip the git apply commands if using the already modified checkout. Otherwise, from a clean checkout of this version with the patch in the parent folder, run

```sh
git apply --check ../carvera-upload-api.patch
git apply ../carvera-upload-api.patch
```

Follow the [development prerequisites and packaging guide](../README.md) on the Mac. With the Poetry environment prepared, build the desktop application once.

```sh
poetry run python scripts/build.py --os macos --version 2.3.0
```

Keep the original app as a backup. Launch the patched app, enable **Local upload API** in the **Controller** settings, apply, quit and reopen. Disable it the same way. Upgrading to a stock build will remove this feature until included upstream.

## Client contract

The server listens only on 127.0.0.1:8766. Each launch creates a random token in `~/.carvera-controller/upload.token` with owner-only permissions on macOS. Use a same-account client, keep the token out of browser scripts and logs, and do not forward this port. Requests with an Origin header are rejected. Only run trusted local software while enabled.

```python
import json
from http.client import HTTPConnection
from pathlib import Path

token = (Path.home() / ".carvera-controller/upload.token").read_text().strip()
headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
client = HTTPConnection("127.0.0.1", 8766, timeout=100)
client.request("GET", "/api/health", headers=headers)
print(client.getresponse().read().decode())
```

Health confirms API availability only. For an upload, use the same headers and send **POST /api/upload-and-select** with a UTF-8 JSON body up to 2 MiB. For example, a file with no motion commands is

```json
{"filename":"Check.nc","gcode":"(API transfer check)\nM2\n"}
```

Supply only these two fields. Use 1–48 ASCII letters, digits, underscores or hyphens before .nc. The controller adds a unique suffix and uses the current machine G-code folder. It checks the machine is idle and the UI available. Transfers use the existing upload and decompression callbacks. File contents are trusted as supplied. Verify them and the setup in the controller before running any job.

| HTTP result | Meaning |
| --- | --- |
| 200 | The controller selected the remote file. The viewer may still be loading. |
| 202 | Still unconfirmed after 90 seconds. Check the controller. Further API uploads remain blocked until completion or restart. |
| 400, 413, 415 | Invalid job, size or content type. |
| 403 | Wrong host, token or browser origin. |
| 409 | Busy, disconnected, wrong folder, demo mode or modal open. |
| 500, 502, 503 | Dispatch, selection or transfer failed. Inspect the controller before retrying. |

Run `python3 -m unittest discover -s tests -p test_upload_api.py` for loopback tests without machine hardware.
