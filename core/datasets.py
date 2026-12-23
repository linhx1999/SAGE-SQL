from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class DatasetLayout:
    """Paths and runtime metadata derived from a dataset identifier."""

    dataset: str
    dataset_name: str
    dataset_mode: str
    input_file: Path
    db_path: Path
    tables_json_path: Path

    def validate(self) -> None:
        """Raise a clear error when a required dataset path is missing."""
        required_paths = (
            ("input file", self.input_file, Path.is_file),
            ("database directory", self.db_path, Path.is_dir),
            ("tables JSON", self.tables_json_path, Path.is_file),
        )
        for label, path, predicate in required_paths:
            if not predicate(path):
                raise FileNotFoundError(f"Dataset {label} not found: {path}")

    def as_dict(self) -> dict[str, str]:
        """Return a JSON-serializable representation for runtime logging."""
        return {
            "dataset": self.dataset,
            "dataset_name": self.dataset_name,
            "dataset_mode": self.dataset_mode,
            "input_file": str(self.input_file),
            "db_path": str(self.db_path),
            "tables_json_path": str(self.tables_json_path),
        }

    def load_examples(self) -> list[dict[str, Any]]:
        """Load and validate the top-level dataset JSON array."""
        with self.input_file.open(encoding="utf-8") as input_fp:
            examples = json.load(input_fp)
        if not isinstance(examples, list):
            raise ValueError(
                f"Dataset input must contain a JSON array: {self.input_file}"
            )
        return examples


@dataclass(frozen=True)
class _DatasetSpec:
    dataset_name: str
    dataset_mode: str
    input_filename: str
    database_dirname: str
    tables_filename: str


_DATASET_SPECS = {
    "bird_minidev": _DatasetSpec(
        dataset_name="bird",
        dataset_mode="dev",
        input_filename="mini_dev_sqlite.json",
        database_dirname="dev_databases",
        tables_filename="dev_tables.json",
    ),
    "bird_dev": _DatasetSpec(
        dataset_name="bird",
        dataset_mode="dev",
        input_filename="dev.json",
        database_dirname="dev_databases",
        tables_filename="dev_tables.json",
    ),
    "spider_dev": _DatasetSpec(
        dataset_name="spider",
        dataset_mode="dev",
        input_filename="dev.json",
        database_dirname="database",
        tables_filename="tables.json",
    ),
    "spider_test": _DatasetSpec(
        dataset_name="spider",
        dataset_mode="test",
        input_filename="test.json",
        database_dirname="test_database",
        tables_filename="test_tables.json",
    ),
}


def available_datasets() -> tuple[str, ...]:
    """Return supported dataset identifiers in a stable order."""
    return tuple(_DATASET_SPECS)


def resolve_dataset(data_root: str | Path, dataset: str) -> DatasetLayout:
    """Resolve one supported dataset from its dataset-specific root."""
    try:
        spec = _DATASET_SPECS[dataset]
    except KeyError as exc:
        supported = ", ".join(available_datasets())
        raise ValueError(
            f"Unsupported dataset {dataset!r}; choose one of: {supported}"
        ) from exc

    dataset_root = Path(data_root).expanduser()
    return DatasetLayout(
        dataset=dataset,
        dataset_name=spec.dataset_name,
        dataset_mode=spec.dataset_mode,
        input_file=dataset_root / spec.input_filename,
        db_path=dataset_root / spec.database_dirname,
        tables_json_path=dataset_root / spec.tables_filename,
    )
