# Contributing to `ue-parallel`

Thank you for contributing!

## Development Setup

```bash
git clone https://github.com/rasmis1235/ue-parallel.git
cd ue-parallel
python -m venv .venv
.venv/Scripts/activate  # Windows
pip install -e .
```

## Running Tests

`ue-parallel` uses only Python's standard library (`unittest`, zero runtime dependencies):

```bash
python -m unittest discover -s tests -v
```

## Style Guidelines

- Keep runtime `dependencies = []` in `pyproject.toml`.
- Never use destructive recursive deletion across NTFS junctions (`cleanup_slot` handles Windows junctions safely via `rmdir /s /q`).
- Ensure every new behavior has unit tests that pass on both Windows and Linux/macOS CI runners.
