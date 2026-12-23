import hashlib
import json
import os
import tempfile


def _sha256_file(file_path):
    digest = hashlib.sha256()
    with open(file_path, "rb") as file_obj:
        for chunk in iter(lambda: file_obj.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def get_match_cache_path(dataset_path):
    dataset_dir = os.path.dirname(dataset_path)
    dataset_stem = os.path.splitext(os.path.basename(dataset_path))[0]
    summary_dir = os.path.join(dataset_dir, f"{dataset_stem}Summary")
    return os.path.join(summary_dir, "match_content.json")


def _get_database_fingerprint(data_path, db_ids):
    database_files = []
    for db_id in sorted(set(db_ids)):
        db_file = os.path.join(data_path, db_id, f"{db_id}.sqlite")
        stat = os.stat(db_file)
        database_files.append({
            "db_id": db_id,
            "size": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
        })
    serialized = json.dumps(
        database_files, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def get_match_cache_metadata(dataset_path, tables_json_path, data_path, dataset):
    return {
        "dataset_sha256": _sha256_file(dataset_path),
        "tables_sha256": _sha256_file(tables_json_path),
        "database_fingerprint": _get_database_fingerprint(
            data_path, (data["db_id"] for data in dataset)
        ),
    }


def get_match_cache_key(data, fallback_idx=None):
    identity = {
        "question_id": data.get("question_id", fallback_idx),
        "db_id": data.get("db_id", ""),
        "question": data.get("question", data.get("query", "")),
        "evidence": data.get("evidence", ""),
    }
    serialized = json.dumps(
        identity, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def load_match_cache(cache_path, expected_metadata):
    if not os.path.exists(cache_path):
        return None
    try:
        with open(cache_path, "r", encoding="utf-8") as file_obj:
            cache = json.load(file_obj)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"Ignore unreadable match cache {cache_path}: {exc}")
        return None

    if not isinstance(cache, dict) or cache.get("metadata") != expected_metadata:
        print(f"Match cache is stale or uses a legacy format: {cache_path}")
        return None
    matches = cache.get("matches")
    if not isinstance(matches, dict):
        print(f"Match cache has invalid matches: {cache_path}")
        return None
    return matches


def save_match_cache(cache_path, metadata, matches):
    directory = os.path.dirname(cache_path)
    os.makedirs(directory, exist_ok=True)
    cache = {"metadata": metadata, "matches": matches}
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=directory,
            prefix=".match_content.",
            suffix=".tmp",
            delete=False,
        ) as file_obj:
            temp_path = file_obj.name
            json.dump(cache, file_obj, ensure_ascii=False, indent=2)
            file_obj.flush()
            os.fsync(file_obj.fileno())
        os.replace(temp_path, cache_path)
    finally:
        if temp_path and os.path.exists(temp_path):
            os.unlink(temp_path)
