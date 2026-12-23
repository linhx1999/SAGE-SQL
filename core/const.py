from core.prompts import load_prompt

MAX_ROUND = 3
PCSL_MAX_ROUND = 6
PCSL_TOP_K = 3
PCSL_MAX_JOIN_REPAIRS = 1
DEFAULT_REFINER_MAX_ATTEMPTS = 2

SAGE_DRIVEN_SELECTOR_NAME = 'SAGE_Driven_Selector'
SAGE_DRIVEN_DECOMPOSER_NAME = 'SAGE_Driven_Decomposer'
SAGE_REFINER_NAME = 'SAGE_Refiner'
JOIN_PATH_GUARD_NAME = 'Join_Path_Guard'
SYSTEM_NAME = 'System'
REPAIR_PROBE_STAGE = 'Repair_Probe'
REPAIR_CONTINUATION_STAGE = 'Repair_Continuation'

healthcheck_prompt = "Hello world!\n"

summarizer_template = load_prompt("summarizer_template.md")

selector_template = load_prompt("selector.md")
decomposer_template = load_prompt("decomposer.md")
refiner_template = load_prompt("refiner.md")
empty_subquery_template = load_prompt("empty_subquery.md")

subq_pattern = r"Sub question\s*\d+\s*:"

join_path_refiner_template = load_prompt("join_path_refiner_template.md")
