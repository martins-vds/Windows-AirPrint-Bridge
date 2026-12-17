"""Fingerprint individually reviewed equivalent and presentation-only mutants."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import TypedDict

import tomllib

from scripts.run_static_analysis import ROOT


class Review(TypedDict):
    mutant: str
    sha256: str
    category: str
    reason: str


def fingerprint(diff: str) -> str:
    return hashlib.sha256(diff.encode("utf-8")).hexdigest()


def source_fingerprint(root: Path) -> str:
    config = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    files: set[Path] = set()
    for entry in config["tool"]["mutmut"]["source_paths"]:
        path = root / entry
        files.update(path.rglob("*.py") if path.is_dir() else [path])
    digest = hashlib.sha256()
    for path in sorted(files, key=lambda source: source.relative_to(root).as_posix()):
        digest.update(path.relative_to(root).as_posix().encode("utf-8") + b"\0")
        digest.update(path.read_text(encoding="utf-8").encode("utf-8") + b"\0")
    return digest.hexdigest()


def load_reviews(path: Path, *, source_hash: str | None = None) -> list[Review]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(data, dict)
        or set(data) != {"version", "source_sha256", "reviews"}
        or type(data["version"]) is not int
        or data["version"] != 1
        or not isinstance(data["source_sha256"], str)
    ):
        raise ValueError("Invalid mutation review manifest")
    if source_hash is not None and data["source_sha256"] != source_hash:
        raise ValueError("Production sources changed; re-review the mutation manifest")
    if not isinstance(data["reviews"], list):
        raise ValueError("Mutation reviews must be a list")
    reviews: list[Review] = []
    names: set[str] = set()
    for item in data["reviews"]:
        if (
            not isinstance(item, dict)
            or set(item) != {"mutant", "sha256", "category", "reason"}
            or any(not isinstance(value, str) or not value.strip() for value in item.values())
        ):
            raise ValueError("Each mutation review needs a mutant, fingerprint, category, and reason")
        if item["category"] not in ("equivalent", "presentation"):
            raise ValueError(f"Unknown mutation review category: {item['category']}")
        if item["mutant"] in names:
            raise ValueError(f"Duplicate mutation review: {item['mutant']}")
        names.add(item["mutant"])
        reviews.append(
            Review(
                mutant=item["mutant"],
                sha256=item["sha256"],
                category=item["category"],
                reason=item["reason"],
            )
        )
    return reviews


def validate_reviews(reviews: list[Review], survivors: dict[str, str]) -> None:
    for review in reviews:
        name = review["mutant"]
        if name not in survivors:
            raise ValueError(f"Reviewed mutation is no longer a current survivor: {name}")
        if review["sha256"] != fingerprint(survivors[name]):
            raise ValueError(f"Mutation changed; review its new diff: {name}")


def survivor_diffs(root: Path) -> dict[str, str]:
    from mutmut.__main__ import get_diff_for_mutant

    metadata = sorted((root / "mutants").rglob("*.py.meta"))
    if not metadata:
        raise ValueError("No mutation metadata found")
    survivors: dict[str, str] = {}
    for path in metadata:
        results = json.loads(path.read_text(encoding="utf-8"))["exit_code_by_key"]
        for name, result in results.items():
            if type(result) is not int or result not in (0, 1, 3):
                raise ValueError(f"Mutation is incomplete or unresolved: {name}")
            if result == 0:
                survivors[name] = get_diff_for_mutant(name)
    return survivors


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--category", choices=("equivalent", "presentation"), required=True)
    parser.add_argument("--reason", required=True)
    parser.add_argument("mutants", nargs="+", help="Exact names whose displayed diffs have been reviewed")
    arguments = parser.parse_args()
    if not arguments.reason.strip():
        parser.error("Review reason must not be empty")
    path = ROOT / "mutation-reviews.json"
    source_hash = source_fingerprint(ROOT)
    survivors = survivor_diffs(ROOT)
    reviews = {review["mutant"]: review for review in load_reviews(path, source_hash=source_hash)}
    for name in arguments.mutants:
        if name not in survivors:
            raise ValueError(f"Not a current surviving mutation: {name}")
        reviews[name] = Review(
            mutant=name,
            sha256=fingerprint(survivors[name]),
            category=arguments.category,
            reason=arguments.reason,
        )
    updated = sorted(reviews.values(), key=lambda review: review["mutant"])
    validate_reviews(updated, survivors)
    path.write_text(
        json.dumps({"version": 1, "source_sha256": source_hash, "reviews": updated}, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"Recorded {len(arguments.mutants)} reviews; {len(updated)} total")


if __name__ == "__main__":
    main()
