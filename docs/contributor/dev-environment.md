# Development Environment

This guide covers setting up a development environment for contributing to aiohomematic.

## Prerequisites

- **Python**: 3.14 or higher
- **Git**: For version control
- **Package Manager**: pip or uv (recommended)

## Initial Setup

### Clone and Create Virtual Environment

```bash
# Clone the repository
git clone https://github.com/sukramj/aiohomematic.git
cd aiohomematic

# Create virtual environment
python3.14 -m venv venv
source venv/bin/activate  # On Windows: venv\Scripts\activate

# Install dependencies
pip install -r requirements.txt
pip install -r requirements_test.txt

# Install pre-commit hooks
prek install
```

### Verify Setup

```bash
# Run tests
pytest tests/

# Run linters
pre-commit run --all-files

# Type check
mypy
```

## Project Structure

```
aiohomematic/
├── aiohomematic/           # Main package (~26.8K LOC)
│   ├── central/            # Central orchestration
│   ├── client/             # Protocol adapters
│   ├── model/              # Device, Channel, DataPoint
│   ├── interfaces/         # Protocol interfaces for DI
│   ├── store/              # Caching and persistence
│   └── const.py            # Constants and enums
├── tests/                  # Test suite
├── docs/                   # Documentation (MkDocs)
├── script/                 # Development scripts
└── aiohomematic_test_support/  # Test infrastructure
```

## Core Dependencies

| Package                 | Purpose                 |
| ----------------------- | ----------------------- |
| `aiohttp>=3.12.0`       | Async HTTP client       |
| `orjson>=3.11.0`        | Fast JSON serialization |
| `pydantic>=2.10.0`      | Data validation         |
| `python-slugify>=8.0.0` | URL-safe strings        |

## Running Tests

```bash
# Run all tests
pytest tests/

# Run with coverage
pytest --cov=aiohomematic tests/

# Run specific test file
pytest tests/test_central.py

# Run with verbose output
pytest -v tests/

# Run specific test markers
pytest -m "not slow" tests/
```

## Running Linters

```bash
# Run all pre-commit hooks
prek run --all-files

# Individual tools
ruff check --fix        # Lint and auto-fix
ruff format             # Format code
mypy                    # Type check
pylint -j 0 aiohomematic  # Full linting
bandit --quiet          # Security check
codespell               # Spell check
```

## Development Scripts

| Script                              | Purpose                                                                                           |
| ----------------------------------- | ------------------------------------------------------------------------------------------------- |
| `script/sort_class_members.py`      | Organize class members                                                                            |
| `script/check_i18n.py`              | Validate translation usage                                                                        |
| `script/check_i18n_catalogs.py`     | Check translation completeness                                                                    |
| `script/lint_kwonly.py`             | Enforce keyword-only arguments                                                                    |
| `script/lint_package_imports.py`    | Enforce import conventions                                                                        |
| `script/lint_all_exports.py`        | Validate `__all__` exports                                                                        |
| `script/lint_event_tiers.py`        | Enforce event import boundaries (no internal event imports by external consumers)                 |
| `script/lint_delegated_property.py` | Validate correct usage of DelegatedProperty descriptors                                           |
| `script/lint_rega_scripts.py`       | Validate ReGa script syntax and naming conventions                                                |
| `script/check_pre_commit_pins.py`   | Keep `.pre-commit-config.yaml` hook revisions and `requirements_test_pre_commit.txt` pins in sync |

## Pre-commit Hooks

The following hooks run automatically on commit:

1. **sort-class-members** - Organize class members
2. **check-i18n** - Validate translations
3. **lint-package-imports** - Enforce package imports
4. **lint-all-exports** - Validate exports
5. **check-pre-commit-pins** - Keep hook revisions and pinned tool versions in sync
6. **ruff** - Lint and format
7. **mypy** - Type check
8. **pylint** - Additional linting
9. **codespell** - Spell check
10. **bandit** - Security check
11. **yamllint** - YAML validation

To bypass hooks (not recommended):

```bash
git commit --no-verify -m "message"
```

## IDE Configuration

### VS Code

Recommended extensions:

- Python
- Pylance
- Ruff
- mypy

Settings (`.vscode/settings.json`):

```json
{
  "python.defaultInterpreterPath": "./venv/bin/python",
  "python.analysis.typeCheckingMode": "strict",
  "editor.formatOnSave": true,
  "[python]": {
    "editor.defaultFormatter": "charliermarsh.ruff"
  }
}
```

### PyCharm

1. Set Python interpreter to `./venv/bin/python`
2. Enable mypy plugin with strict mode
3. Configure ruff as external tool

## Debugging Tips

### Enable Debug Logging

```python
import logging

logging.basicConfig(level=logging.DEBUG)
```

### Use Session Recorder

```python
from aiohomematic.const import OptionalSettings

config = CentralConfig(
    ...,
    # Records the RPC traffic of the first DEFAULT_SESSION_RECORDER_START_FOR_SECONDS
    # after start() and saves it; add SR_DISABLE_RANDOMIZE_OUTPUT to keep addresses.
    optional_settings=(OptionalSettings.SR_RECORD_SYSTEM_INIT,),
)
```

### Performance Metrics

Metrics are always collected; there is no setting to enable them.

```python
snapshot = central.metrics_aggregator.snapshot()
```

## godevccu simulator for tests

The simulator-backed tests run against [godevccu](https://github.com/SukramJ/godevccu),
a virtual CCU shipped as a single binary. The version is pinned in `.godevccu-version`,
the SHA-256 checksums of its binaries in `.godevccu-checksums`; change both together
(the checksums are the `.sha256` files of the godevccu release). Install it once (and
again after the pin changes):

```bash
script/install_godevccu.sh   # downloads into .godevccu/ and verifies the pinned checksum
```

The fixtures look for the binary in this order: `GODEVCCU_BIN`, `.godevccu/godevccu`,
`godevccu` on `PATH`. Without one they fail with these instructions.

## Next Steps

- [Coding Standards](coding/naming.md) - Naming conventions and style
- [Testing Guidelines](testing/coverage.md) - How to write tests
- [Git Workflow](git-workflow.md) - Branch and commit conventions
- [Contributing](contributing.md) - How to submit changes
