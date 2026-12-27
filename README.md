# RTSP Frame Graph

Version 1.3

Monitor one RTSP camera, or compare two in a single graph. Each camera uses one PyAV connection for both analysis and its optional live preview.

## Run on Linux

Use a graphical desktop session. From the source checkout, run the app with uv to install the locked dependencies and launch it.

```sh
uv run --locked python rtsp_frame_graph.py
```

For a pip-based setup, use Python 3.12 or later and create a virtual environment.

```sh
python -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python rtsp_frame_graph.py
```

The PyAV wheels provide the FFmpeg libraries used for capture. You can also launch with a URL to start Camera A immediately.

```sh
.venv/bin/python rtsp_frame_graph.py rtsp://camera.example/stream
```

Enter the RTSP URL and any credentials, then start either camera. Open **Live View** and select **Actual pixels (1:1)** to inspect a portion of the source at native resolution. Drag the image or use the scrollbars to move around it.

Each camera remembers its last successful URL and username. Both URL dropdowns share the same history. Select **Remember password** before connecting to save a working password in the OS credential store. The app looks up saved passwords by camera host, port, and username when the password field is blank. **Forget password** removes the saved entry. Supported stores are Windows Credential Locker, macOS Keychain, and Linux Secret Service.

On Linux, these settings are stored outside the checkout in `$XDG_CONFIG_HOME/rtsp-frame-graph.ini`, which defaults to `~/.config/rtsp-frame-graph.ini`. Git also ignores that settings file if the configuration directory points inside the checkout.

**MBs received** shows the total compressed video payload in decimal megabytes and the overall bitrate in Mbps over active capture time. Automatic reconnects preserve the totals. A manual **Start** or **Restart** resets that camera's totals.

The larger video track shows encoded frame sizes and video-only bitrate. **Metadata** and **Audio** show packet sizes in KiB on separate tracks below it. Drag the dividers to resize tracks. All tracks share the same timeline and camera colors. Uncheck a track for both cameras to hide it. Re-enabling a track shows its retained history.

Click **Metadata ↗** beside either camera’s checkbox to open its live metadata window.

The app measures demuxed payload, excluding transport overhead. Audio bars represent compressed packet sizes, not volume. The stream URL must request the relevant tracks. For example, some Axis profiles need `&analytics=polygon` appended to the URL for ONVIF metadata. CSV recording includes packet sizes for each enabled track and retains the combined video-plus-metadata bitrate column when metadata is enabled.

The controls to the right of Camera B act on both configured camera slots. The graph retains 10 minutes of history and follows the latest 60 seconds by default. Drag horizontally to pan or use the scroll wheel to zoom the time axis. **Back to Live** restores automatic following. You can browse the retained data after stopping both cameras. Starting either camera from that state clears the plot and starts at zero elapsed time.

Use **Bitrate averaging** to choose a 1–30 second window or **Auto (GOV period)**. The default is 5 seconds. Auto uses the median of each camera’s last three measured intervals between I-frames and starts with 5 seconds while it learns the period. With centered exponential smoothing, new bitrate points trail the live frame-size graph by about half the selected window. Changes apply to new points, and the app remembers the setting. CSV rows use the center time shown on the graph. Use **Start Recording** to save new frame-size and smoothed-bitrate points to a CSV. Each row identifies the camera and graph session. Recording stays enabled across camera stops and starts until you select **Stop Recording** or close the app. **Save Snapshot** exports the current graph to a PNG with both camera summaries and their RTSP URLs. The snapshot excludes login details. The default save location is your Documents folder, when available.

## Codec coverage

Decoding depends on the FFmpeg build linked to PyAV and on how the camera packetizes video over RTP. H.264 and H.265 can also provide encoded frame sizes when the decoder can associate a frame with its original packet. Other codecs, including AV1 when the linked build supports its RTSP payload and decoder, can provide live video, packet-byte bitrate, and decoded frame counts. The graph indicates when frame sizes are unavailable.

## Windows bundle

Download `RTSP-Frame-Graph-Windows-x64.zip` from the [latest release](https://github.com/klecu/rtsp-frame-graph/releases/latest), extract the entire ZIP, and launch `RTSP Frame Graph.exe`. The bundle includes Python, Qt, and FFmpeg.

Run **Windows package** from the repository's **Actions** tab to build a ZIP for download from the run's artifacts. Pushing a version tag such as `v1.3` also builds the ZIP and attaches it to the matching GitHub Release.

To build the ZIP with the same locked dependencies and x64 Python 3.12 as GitHub Actions, run the following from the source checkout in PowerShell.

```powershell
uv run --locked --python 3.12 --group windows-build python build_windows.py
```

For a pip-based build, use 64-bit Python 3.12 or later.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt pyinstaller
.\.venv\Scripts\python.exe build_windows.py
```

The script writes the ZIP in `dist/`. See [the spec](rtsp_frame_graph_spec.md) for the behavior and acceptance checks.
