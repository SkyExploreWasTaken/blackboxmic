# Contributing to BlackboxMic

1. Fork the repository and create a feature branch.
2. Set up the local Python environment:
   ```bash
   python3 -m venv .venv
   .venv/bin/pip install -e ".[dev]"
   ```
3. Run the server test suite before committing:
   ```bash
   .venv/bin/pytest -v
   ```
4. For Android changes, build the debug APK:
   ```bash
   gradle -p android assembleDebug
   ```
5. Open a pull request with a clear description of your changes.
