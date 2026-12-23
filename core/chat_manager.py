import time

from core.agents import SAGE_Refiner
from core.agents_difficult import SAGE_Driven_Selector, SAGE_Driven_Decomposer
from core.const import (
    DEFAULT_REFINER_MAX_ATTEMPTS,
    MAX_ROUND,
    PCSL_MAX_ROUND,
    SAGE_DRIVEN_SELECTOR_NAME,
    SYSTEM_NAME,
    healthcheck_prompt,
)
from core.schema_graph import SchemaRegistry
from core.sql_join_guard import Join_Path_Guard

INIT_LOG__PATH_FUNC = None
LLM_API_FUC = None
try:
    from core import api
    LLM_API_FUC = api.safe_call_llm
    INIT_LOG__PATH_FUNC = api.init_log_path
    print(f"Use func from core.api in chat_manager.py")
except:
    from core import llm
    LLM_API_FUC = llm.safe_call_llm
    INIT_LOG__PATH_FUNC = llm.init_log_path
    print(f"Use func from core.llm in chat_manager.py")


class ChatManager(object):
    def __init__(
        self,
        data_path: str,
        tables_json_path: str,
        log_path: str,
        model_name: str,
        dataset_name: str,
        dataset_path: str,
        dataset_mode: str,
        lazy: bool = False,
        without_selector: bool = False,
        execution_timeout: float = 30.0,
        execution_row_limit: int = 5,
        enable_pcsl: bool = True,
        preserve_mixed_nulls: bool = True,
        check_network: bool = True,
        disable_guard: bool = True,
        guard_only: bool = False,
        max_rounds: int | None = None,
        refiner_max_attempts: int = DEFAULT_REFINER_MAX_ATTEMPTS,
        progressive_repair: bool = True,
        aggregate_probe: bool = True,
    ):
        self.data_path = data_path  # root path to database dir, including all databases
        self.tables_json_path = tables_json_path # path to table description json file
        self.log_path = log_path  # path to record important printed content during running
        self.model_name = model_name
        self.dataset_name = dataset_name
        self.dataset_mode = dataset_mode
        self.dataset_path = dataset_path
        self.progressive_repair = progressive_repair
        enable_pcsl = enable_pcsl and not guard_only
        enable_guard = guard_only or (enable_pcsl and not disable_guard)
        self.enable_pcsl = enable_pcsl
        self.max_rounds = PCSL_MAX_ROUND if enable_pcsl or enable_guard or dataset_name == "spider" else MAX_ROUND
        if max_rounds is not None:
            self.max_rounds = max_rounds
        if check_network:
            self.ping_network()
        self.schema_registry = (
            SchemaRegistry(tables_json_path, data_path) if (enable_pcsl or enable_guard) else None
        )
        selector = SAGE_Driven_Selector(
            dataset_mode=self.dataset_mode,
            data_path=self.data_path,
            tables_json_path=self.tables_json_path,
            model_name=self.model_name,
            dataset_name=dataset_name,
            dataset_path=dataset_path,
            lazy=lazy,
            without_selector=without_selector,
            enable_pcsl=enable_pcsl,
            schema_registry=self.schema_registry,
        )
        decomposer = SAGE_Driven_Decomposer(dataset_name=dataset_name, enable_guard=enable_guard)
        refiner = SAGE_Refiner(
            data_path=self.data_path,
            dataset_name=dataset_name,
            execution_timeout=execution_timeout,
            execution_row_limit=execution_row_limit,
            enable_guard=enable_guard,
            preserve_mixed_nulls=preserve_mixed_nulls,
            aggregate_probe=progressive_repair and aggregate_probe,
            refiner_max_attempts=refiner_max_attempts,
            schema_registry=self.schema_registry,
        )
        self.chat_group = [selector, decomposer]
        if enable_guard:
            self.chat_group.append(Join_Path_Guard(self.schema_registry, refiner_max_attempts=refiner_max_attempts))
        self.chat_group.append(refiner)
        self.activate_logging()

    def activate_logging(self):
        """Bind this manager's log files to the current worker thread."""
        INIT_LOG__PATH_FUNC(self.log_path)

    def ping_network(self):
        print("Checking network status...", flush=True)
        try:
            _ = LLM_API_FUC(healthcheck_prompt)
            print("Network is available", flush=True)
        except Exception as e:
            raise Exception(f"Network is not available: {e}")

    def _chat_single_round(self, message: dict):
        # we use `dict` type so value can be changed in the function
        for agent in self.chat_group:
            if message['send_to'] == agent.name:
                agent.talk(message)

    def start(self, user_message: dict):
        # we use `dict` type so value can be changed in the function
        start_time = time.time()
        if user_message['send_to'] == SYSTEM_NAME:
            user_message['send_to'] = SAGE_DRIVEN_SELECTOR_NAME
        for _ in range(self.max_rounds):  # start chat in group
            self._chat_single_round(user_message)
            if user_message['send_to'] == SYSTEM_NAME:  # should terminate chat
                break
        if user_message.get('send_to') != SYSTEM_NAME:
            user_message.setdefault(
                'failure',
                {
                    'stage': user_message.get('send_to', 'unknown'),
                    'exception_class': 'MaxRoundsExceeded',
                    'message': f'pipeline did not terminate within {self.max_rounds} rounds',
                },
            )
            user_message['status'] = 'failed'
            user_message['send_to'] = SYSTEM_NAME
        elif user_message.get('status') not in {'success', 'failed'}:
            user_message.setdefault(
                'failure',
                {
                    'stage': 'System',
                    'exception_class': 'MissingFinalStatus',
                    'message': 'pipeline terminated without an explicit final status',
                },
            )
            user_message['status'] = 'failed'
        if self.progressive_repair:
            self.chat_group[-1].recover_terminal(user_message)
        end_time = time.time()
        exec_time = end_time - start_time
        user_message['exec_time'] = exec_time
        print(f"\033[0;34mExecute {exec_time} seconds\033[0m", flush=True)
