"""Thread-safe request, question and invocation accounting without model calls."""
from __future__ import annotations

import fcntl
import functools
import hashlib
import inspect
import json
import os
from pathlib import Path
import threading
import time
import uuid

from core.prompts import prompt_path, spider_decomposer_prompt_path
from core.utils import load_output_records, write_json_atomic

_local = threading.local()
_lock = threading.Lock()
_directory = None
_session_id = None


def append(name, record):
    if _directory is None:
        return
    with _lock, (_directory / name).open('a', encoding='utf-8') as stream:
        stream.write(json.dumps(record, ensure_ascii=False) + '\n')
        stream.flush()
        os.fsync(stream.fileno())


def begin_question(idx, db_id):
    _local.context = {'idx': idx, 'db_id': db_id, 'execution_id': uuid.uuid4().hex,
                      'session_id': _session_id}
    return dict(_local.context)


def begin_call(metadata):
    _local.call_id = uuid.uuid4().hex
    _local.attempt = 0
    _local.stage = metadata.get('send_to', 'unknown')
    return _local.call_id


def request(create, **kwargs):
    _local.attempt = getattr(_local, 'attempt', 0) + 1
    record = dict(getattr(_local, 'context', {}), call_id=getattr(_local, 'call_id', None),
                  attempt=_local.attempt, stage=getattr(_local, 'stage', 'unknown'),
                  model=kwargs.get('model', kwargs.get('engine')), temperature=kwargs.get('temperature'),
                  request_scope='sdk_invocation',
                  started_unix=time.time(), prompt_tokens=None, completion_tokens=None, reasoning_tokens=None,
                  prompt_sha256=hashlib.sha256(json.dumps(kwargs.get('messages'), sort_keys=True).encode()).hexdigest())
    started = time.monotonic()
    try:
        response = create(**kwargs)
        usage = getattr(response, 'usage', None)
        choices = getattr(response, 'choices', None) or []
        record.update(status='success', response_received=True,
                      prompt_tokens=getattr(usage, 'prompt_tokens', None), completion_tokens=getattr(usage, 'completion_tokens', None),
                      reasoning_tokens=getattr(getattr(usage, 'completion_tokens_details', None), 'reasoning_tokens', None),
                      finish_reason=getattr(choices[0], 'finish_reason', None) if choices else None)
        return response
    except Exception as exc:
        record.update(status='failed', exception_class=type(exc).__name__)
        raise
    finally:
        record['elapsed_seconds'] = time.monotonic() - started
        append('llm_attempts.jsonl', record)


def _record_spider_prompt(directory: Path, checkpoint: Path, previous_run: dict) -> dict:
    template = spider_decomposer_prompt_path()
    identity = {"path": str(template), "sha256": hashlib.sha256(template.read_bytes()).hexdigest()}
    stamp = directory / "spider_decomposer_prompt.json"
    if checkpoint.is_file() and checkpoint.stat().st_size:
        if stamp.is_file():
            previous_digest = json.loads(stamp.read_text(encoding="utf-8"))["sha256"]
        else:
            # Older Spider checkpoints used the shared Decomposer.
            previous_digest = previous_run.get("code_sha256", {}).get("core/prompts/decomposer.md")
            if previous_digest is None:
                previous_digest = hashlib.sha256(prompt_path("decomposer.md").read_bytes()).hexdigest()
        if previous_digest != identity["sha256"]:
            raise ValueError("Spider Decomposer prompt differs from checkpoint; use a separate output directory")
    write_json_atomic(str(stamp), identity)
    return identity


def log_run(function):
    @functools.wraps(function)
    def wrapped(*args, **kwargs):
        global _directory, _session_id
        params = inspect.signature(function).bind(*args, **kwargs)
        params.apply_defaults()
        if params.arguments.get('workers', 1) <= 0:
            raise ValueError('workers must be greater than 0')
        directory = Path(params.arguments['output_dir']).resolve()
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / '.cost_run.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            checkpoint = directory / 'output.jsonl'
            manifest = directory / 'run_config.json'
            if (directory / 'controlled_identity.json').exists():
                raise ValueError("controlled run exists; use a separate output directory")
            previous_run = json.loads(manifest.read_text(encoding="utf-8")) if manifest.exists() else {}
            if manifest.exists() or (checkpoint.exists() and checkpoint.stat().st_size):
                if manifest.exists():
                    configurations = [previous_run["config"]]
                else:
                    # An interrupted run may have checkpoint rows before its first manifest.
                    configurations = load_output_records(str(checkpoint))
                for config in configurations:
                    for key in ("enable_pcsl", "disable_guard", "guard_only", "without_selector",
                                "preserve_mixed_nulls", "refiner_max_attempts", "progressive_repair", "aggregate_probe"):
                        if key not in config:
                            raise ValueError(f"Checkpoint is missing {key}; use a separate output directory")
                        if config[key] != params.arguments[key]:
                            raise ValueError(f"{key} differs from checkpoint; use a separate output directory")
            session_id = uuid.uuid4().hex
            started = time.monotonic()
            record = {'session_id': session_id, 'started_unix': time.time(),
                      'status': 'interrupted_or_failed', 'config': {k: v for k, v in params.arguments.items() if k != 'dataset'},
                      'model': os.environ.get('MODEL_NAME'), 'request_scope': 'sdk_invocation',
                      'sdk_internal_retries': 'not individually observed; retry policy unchanged'}
            if params.arguments['dataset'].dataset_name == 'spider':
                record['spider_decomposer_prompt'] = _record_spider_prompt(directory, checkpoint, previous_run)
            source = Path(__file__).resolve().parents[1]
            sources = ['run.py', 'core/llm.py', 'core/generation_cost.py', 'core/agents.py',
                       'core/agents_difficult.py', 'core/chat_manager.py', 'core/schema_graph.py', 'core/const.py']
            if params.arguments['aggregate_probe']:
                sources.append('core/aggregate_probe.py')
            if params.arguments['progressive_repair']:
                sources.append('core/progressive_repair.py')
            if params.arguments['progressive_repair'] or not params.arguments['disable_guard']:
                sources.append('core/sql_join_guard.py')
            sources.extend(str(p.relative_to(source)) for p in sorted((source / 'core/prompts').glob('*.md')))
            record['config']['pcsl_mode'] = 'graph' if params.arguments['enable_pcsl'] else 'off'
            record['code_sha256'] = {name: hashlib.sha256((source / name).read_bytes()).hexdigest()
                                     for name in sources}
            record['dataset'] = params.arguments['dataset'].as_dict()
            record['input_sha256'] = hashlib.sha256(Path(params.arguments['dataset'].input_file).read_bytes()).hexdigest()
            from core.llm import MODEL_NAME, SDK_MAX_RETRIES, MAX_TOKENS, TEMPERATURE
            from core.api_config import API_TIMEOUT_SECONDS, LENGTH_MAX_ATTEMPTS, length_retry_temperatures
            record.update(temperature=TEMPERATURE, model=MODEL_NAME, sdk_max_retries=SDK_MAX_RETRIES, max_tokens=params.arguments.get('max_tokens') or MAX_TOKENS)
            record['api_timeout_seconds'] = API_TIMEOUT_SECONDS
            record['length_retry_temperatures'] = length_retry_temperatures(TEMPERATURE)[:LENGTH_MAX_ATTEMPTS - 1]
            _directory, _session_id = directory, session_id
            try:
                return_value = function(*args, **kwargs)
                record['status'] = 'completed'
                return return_value
            finally:
                record['run_time'] = time.monotonic() - started
                record['scope'] = 'this invocation only, including setup and export'
                append('run_sessions.jsonl', record)
                for name, data in [('run_time.json', record), ('run_config.json', {k: v for k, v in record.items() if k not in ['run_time', 'status']})]:
                    tmp = directory / (name + '.tmp')
                    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2))
                    tmp.replace(directory / name)
                _directory, _session_id = None, None
    return wrapped
