# depfresh

**Check how stale your Python dependencies are.**

`pip-audit` checks for vulnerabilities. `pip list --outdated` checks installed packages. Neither tells you which of your dependencies are **abandoned** — no release in years, maintainer gone, ticking time bomb in your stack.

depfresh queries PyPI for every package in your requirements and tells you:

```
⚠ POTENTIALLY ABANDONED (no release in 2+ years)
────────────────────────────────────────────────────────────
  ✗ docopt — last release 11.6y ago
    Latest: 0.6.2 (2014-06-16)
  ✗ nose — last release 10.7y ago
    Latest: 1.3.7 (2015-06-02)

↑ MAJOR UPGRADES AVAILABLE (3)
────────────────────────────────────────────────────────────
  ↑ pylint: 3.0.3 → 4.0.4
  ↑ setuptools: 69.0.0 → 80.10.2
  ↑ numpy: 1.26.2 → 2.4.2

10 packages: ✓ 7 fresh, ✗ 2 abandoned, ? 1 not found
```

Zero dependencies. Stdlib only. Single file.

## Install

```bash
curl -o depfresh.py https://raw.githubusercontent.com/kriskimmerle/depfresh/main/depfresh.py
chmod +x depfresh.py

# Or clone
git clone https://github.com/kriskimmerle/depfresh.git
```

## Usage

### Check a requirements file

```bash
depfresh requirements.txt
depfresh pyproject.toml
```

### Show all packages (including fresh)

```bash
depfresh requirements.txt -v
```

### CI mode

```bash
# Exit 1 on stale or abandoned packages
depfresh requirements.txt --check

# Exit 1 only on abandoned (2+ years)
depfresh requirements.txt --check-abandoned
```

### Output formats

```bash
depfresh requirements.txt                  # Human-readable (default)
depfresh requirements.txt --format json    # JSON for automation
depfresh requirements.txt --markdown       # Markdown table for PRs
```

### Custom thresholds

```bash
# Flag packages older than 1 year (default: 18 months)
depfresh requirements.txt --max-age 365

# Change abandoned threshold (default: 2 years)
depfresh requirements.txt --abandoned-age 1095   # 3 years
```

### Pipe from stdin

```bash
cat requirements.txt | depfresh -
```

## What it checks

For each package in your requirements file, depfresh:

1. **Queries PyPI** for the latest version and release date
2. **Classifies freshness:**
   - 🟢 **Fresh** — released within threshold (default: 18 months)
   - 🟡 **Stale** — no release in 18+ months
   - 🔴 **Abandoned** — no release in 2+ years
   - ❓ **Not found** — package doesn't exist on PyPI
3. **Detects upgrades** — shows available version bumps (major/minor/patch)
4. **Shows package info** — summary, homepage, release dates

## Why "abandoned" matters

An abandoned dependency is a security risk:
- No one is patching vulnerabilities
- No one is maintaining compatibility with new Python versions
- You're building on a foundation that's rotting

Common examples: `nose` (last release 2015), `docopt` (last release 2014), many more. They still "work" but they're liabilities.

## CI/CD integration

### GitHub Actions

```yaml
name: Dependency Freshness
on:
  schedule:
    - cron: '0 9 * * 1'  # Weekly Monday 9am
  pull_request:
    paths: ['requirements*.txt', 'pyproject.toml']

jobs:
  depfresh:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Check for abandoned dependencies
        run: python depfresh.py requirements.txt --check-abandoned
```

## JSON output

```json
{
  "version": "1.0.0",
  "packages": [
    {
      "name": "docopt",
      "pinned_version": "0.6.2",
      "latest_version": "0.6.2",
      "latest_release_date": "2014-06-16T11:18:57+00:00",
      "days_since_release": 4248,
      "freshness": "abandoned",
      "upgrade_available": false,
      "summary": "Pythonic argument parser, that will make you smile"
    }
  ],
  "summary": {
    "total": 10,
    "fresh": 7,
    "stale": 0,
    "abandoned": 2,
    "upgrades_available": 7,
    "major_upgrades": 3
  }
}
```

## Options

| Flag | Description |
|------|-------------|
| `-v, --verbose` | Show all packages including fresh |
| `--check` | CI mode: exit 1 on stale or abandoned |
| `--check-abandoned` | CI mode: exit 1 only on abandoned |
| `--max-age DAYS` | Stale threshold (default: 540 / 18 months) |
| `--abandoned-age DAYS` | Abandoned threshold (default: 730 / 2 years) |
| `--format text\|json\|markdown` | Output format |
| `-w, --workers N` | Concurrent PyPI requests (default: 8) |
| `--timeout N` | PyPI request timeout (default: 10s) |
| `--no-color` | Disable colored output |

## Requirements

- Python 3.7+
- Internet access (queries PyPI)
- Zero dependencies (stdlib only)

## License

MIT
