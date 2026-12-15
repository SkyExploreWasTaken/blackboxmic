# BlackboxMic

Device-loss and destroy-proof continuous audio streaming server.

BlackboxMic receives live Opus audio frames over WebSocket and writes them into incrementally flushed Ogg/Opus files organized by device and recording start time:

```text
<recordings_dir>/<device_id>/<YYYY>/<MM>/<DD>/<HH>-<MM>.opus
```

Because Ogg pages are flushed to disk continuously, recordings remain playable up to the last flushed second even if the client device is destroyed or disconnects abruptly.

## Local Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
cp config.example.toml config.toml
```

Run the server:

```bash
.venv/bin/blackboxmic-server --config config.toml
```

Stream a test 440 Hz tone (or live Linux mic with `--mode mic`) in another terminal:

```bash
.venv/bin/blackboxmic-client --mode tone --duration 5
```

Run tests:

```bash
.venv/bin/pytest
```

## License

Licensed under the [GNU General Public License v3.0](LICENSE).
