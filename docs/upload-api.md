# API

The desktop controller can accept NC jobs from local programs or LAN clients. It has no endpoint for starting jobs, sending commands or updating firmware. It is off by default.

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

Keep the original app as a backup. In **Settings → API** turn on **Enable API**. For a Windows CAM Workshop server, enable **Allow network access** and add its IPv4 address under **Allowed IP addresses**. Separate addresses with commas, for example `192.168.1.5, 192.168.1.6`. Existing single addresses still work. Malformed entries prevent API startup. Apply, quit and reopen the controller. Network and master switch changes require a restart. Under **Permissions**, **Upload and select G-code** is checked by default. Click Apply to change this permission immediately for new requests. A transfer already in progress will finish. Upgrading to a stock build will remove this feature until included upstream.

Turning off **Enable API** disables network settings and permissions. Turning off **Allow network access** disables discovery and the address list. Disabled controls retain their values.

Run `python workshop.py` on Windows. Open a printed LAN URL on the Mac. CAM Workshop automatically discovers controllers with discovery enabled. Choose one from the dropdown. The browser talks to Windows on TCP 8765. Windows sends jobs to the controller on TCP 8766.

## Optional multicast discovery

Enable **Settings → API → Enable network discovery** and restart. This is off by default and requires **Enable API** and **Allow network access**. The responder uses the same Allowed IP addresses list as HTTP. A blank list also permits discovery by any reachable client. Discovery works independently of the Upload and select G-code checkbox.

Send one ASCII datagram to **239.255.87.67 UDP 8767**, TTL 1, with no trailing newline. Replace the sample challenge with 16 fresh random bytes encoded as 32 lowercase hexadecimal characters.

```text
CAM-WORKSHOP/1 DISCOVER 0123456789abcdef0123456789abcdef
```

The controller joins the group on the default multicast interface and unicasts JSON back to the sender's IP and source port. A sample reply follows.

```json
{"service":"carvera-upload","version":1,"nonce":"0123456789abcdef0123456789abcdef","name":"Workshop-Mac","instance":"b03e1a4c521bd2a0a9ebd387ab347212","port":8766}
```

Match the nonce, use the reply's source IP, and check the instance against **GET /api/health**. Send that identifier in **X-Controller-Instance** on upload to reject a changed controller with HTTP 409. It changes on restart. These checks prevent accidental mix-ups and provide no authentication. Responses reveal the computer name. No file or machine commands are accepted over UDP.

## Client contract

Local mode listens on 127.0.0.1:8766. LAN mode listens on all IPv4 interfaces and accepts listed source addresses. **Leaving Allowed IP addresses blank permits any reachable IPv4 client to upload and select jobs**, including via other connected networks. The list is ignored when LAN mode is off. Use the numeric address in the Host header. Direct browser requests with Origin or Sec-Fetch-Site are rejected.

There is no API key or encryption. IP filtering does not authenticate users or protect against network tampering. Use only a trusted LAN and trusted computers. Never forward either port. The example below runs on the trusted server with the Mac's example IP. Use 127.0.0.1 in local mode.

```python
from http.client import HTTPConnection

headers = {"Content-Type": "application/json"}
client = HTTPConnection("192.168.1.25", 8766, timeout=100)
client.request("GET", "/api/health", headers=headers)
print(client.getresponse().read().decode())
```

Health reports enabled operations in the `operations` array. Disabling **Upload and select G-code** removes `upload-and-select` from this array and prevents new transfers. Machine readiness is checked separately. For an upload, use the same headers and send **POST /api/upload-and-select** with a UTF-8 JSON body up to 2 MiB. For example, a file with no motion commands is

```json
{"filename":"Check.nc","gcode":"(API transfer check)\nM2\n"}
```

Supply only these two fields. Use 1–48 ASCII letters, digits, underscores or hyphens before .nc. The controller adds a unique suffix and uses the current machine G-code folder. It checks the machine is idle and the UI available. Transfers use the existing upload and decompression callbacks. File contents are trusted as supplied. Verify them and the setup in the controller before running any job.

| HTTP result | Meaning |
| --- | --- |
| 200 | The controller selected the remote file. The viewer may still be loading. |
| 202 | Still unconfirmed after 90 seconds. Check the controller. Further API uploads remain blocked until completion or restart. |
| 400, 413, 415 | Invalid job, size or content type. |
| 403 | Operation disabled, wrong host or direct browser request. |
| 409 | Busy, disconnected, wrong folder, demo mode or modal open. |
| 500, 502, 503 | Dispatch, selection or transfer failed. Inspect the controller before retrying. |

Run `python3 -m unittest discover -s tests -p test_upload_api.py` for loopback tests without machine hardware.
