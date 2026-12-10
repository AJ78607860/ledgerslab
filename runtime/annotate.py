"""Turn a JSON report into GitHub Actions notices so results are visible on
the run summary. Reports already contain only booleans, counts and costs."""
import json
import sys


def flatten(data, prefix=""):
    for k, v in data.items():
        name = f"{prefix}{k}"
        if isinstance(v, dict):
            yield from flatten(v, name + ".")
        else:
            yield name, v


def main(path: str) -> None:
    try:
        with open(path) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        print("::warning title=report::no JSON report produced")
        return
    line = "; ".join(f"{k}={json.dumps(v)}" for k, v in flatten(data))
    print(f"::notice title=report::{line[:3500]}")


if __name__ == "__main__":
    main(sys.argv[1])
