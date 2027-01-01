"""Compare two checked-out Alarm.com release candidates before publication."""

import sys
from pathlib import Path


def inventory(root: Path) -> dict[str, bytes]:
    """Read tracked release content, excluding Python-generated cache files."""
    files = {}
    for directory in ("custom_components/alarmdotcom", "www", "tests", "release-notes"):
        for path in (root / directory).rglob("*"):
            if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
                files[path.relative_to(root).as_posix()] = path.read_bytes()
    for name in ("CHANGELOG.md", "requirements-dev.txt"):
        files[name] = (root / name).read_bytes()
    return files


def main() -> int:
    """Report missing or different release files without changing either checkout."""
    if len(sys.argv) != 3:
        print("Usage: check_distribution_parity.py UPSTREAM_CHECKOUT FORK_CHECKOUT")
        return 2
    left, right = (inventory(Path(value)) for value in sys.argv[1:])
    # These support URLs intentionally identify the installed distribution.
    # Validate the exact expected URLs first; compare all remaining bytes.
    for files, repo in ((left, "pyalarmdotcom/alarmdotcom"), (right, "ibasebcast/ha-alarmdotcom")):
        base = f"https://github.com/{repo}".encode()
        for name in ("custom_components/alarmdotcom/manifest.json", "custom_components/alarmdotcom/const.py"):
            if base not in files[name] or base + b"/issues" not in files[name]:
                print(f"Incorrect support URL: {repo}/{name}")
                return 1
            files[name] = files[name].replace(base, b"https://github.com/DISTRIBUTION")
    differences = sorted(name for name in left.keys() | right.keys() if left.get(name) != right.get(name))
    for name in differences:
        print(f"Different or missing: {name}")
    print(f"{len(differences)} differing release files")
    return int(bool(differences))


if __name__ == "__main__":
    raise SystemExit(main())
