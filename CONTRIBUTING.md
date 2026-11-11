# Contributing to OpenModal

Thank you for your interest in contributing to OpenModal! OpenModal is an open-source serverless Python compute platform for any GPU or CPU node.

## Development Setup

1. **Clone the repository**:
   ```bash
   git clone https://github.com/openmodal/openmodal.git
   cd openmodal
   ```

2. **Create and activate a virtual environment**:
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   ```

3. **Install dependencies**:
   ```bash
   pip install -r control_plane/requirements.txt
   pip install -r agent/requirements.txt
   pip install -e sdk/
   ```

## Running the Platform Locally

Start the OpenModal cluster (Control Plane and Worker Agent):
```bash
./openmodal_up.sh
```

To stop the cluster cleanly:
```bash
./openmodal_down.sh
```

## Running Tests

Run the security and regression unit tests:
```bash
python -m unittest tests/test_security_and_worker.py tests/test_v16_complete.py
```

Run all example scripts:
```bash
python tests/run_all_examples.py
```

## Pull Request Guidelines

1. Ensure all existing tests pass before opening a pull request.
2. If adding a new feature or fixing a bug, provide appropriate unit tests.
3. Keep pull requests focused on a single change.
