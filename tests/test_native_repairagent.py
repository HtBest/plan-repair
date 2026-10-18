"""Exercise native control flow in its legacy dependency environment, without APIs."""
import os
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / '.venv-backends/bin/python'


def native_check(code, tmp_path):
    if not BACKEND.is_file():
        pytest.skip('RepairAgent legacy environment is not installed')
    env = dict(os.environ, OPENAI_API_KEY='local-control-flow-fixture',
               PYTHONPATH=str(ROOT / 'repair_agent') + os.pathsep + str(ROOT))
    result = subprocess.run([str(BACKEND), '-c', code], cwd=tmp_path,
                            env=env, text=True, capture_output=True, timeout=45)
    assert result.returncode == 0, result.stdout + result.stderr


def test_native_success_saves_history_then_stops(tmp_path):
    native_check('''
from types import SimpleNamespace
from unittest.mock import Mock, patch
from autogpt.agents.agent import Agent
import autogpt.agents.agent as module
agent = Agent.__new__(Agent)
agent.config = SimpleNamespace(plugins=[])
agent.llm = SimpleNamespace(name='fixture')
agent.send_token_limit = 100
agent.history = Mock()
agent._save_plausible_patch = Mock()
with patch.object(module, 'execute_command', return_value=' 0 failing test cases'), patch.object(module, 'count_string_tokens', return_value=1):
    try:
        agent.execute('write_fix', {'changes_dicts':[{'file_name':'A.java'}]}, None)
    except SystemExit as exc:
        assert exc.code == 0
    else:
        raise AssertionError('A passing patch did not stop repair')
assert agent.run_exit_code == 0
agent._save_plausible_patch.assert_called_once_with([{'file_name':'A.java'}], source='write_fix')
agent.history.add.assert_called_once()
with patch.object(module, 'execute_command', return_value=' 1 failing test cases'), patch.object(module, 'count_string_tokens', return_value=1):
    assert '1 failing' in agent.execute('write_fix', {'changes_dicts':[]}, None)
assert agent._save_plausible_patch.call_count == 1
''', tmp_path)


def test_native_history_uses_executed_command_format_and_prices(tmp_path):
    native_check('''
from types import SimpleNamespace
from unittest.mock import Mock
import json, os
from autogpt.agents.agent import Agent
from autogpt.agents.base import BaseAgent
from autogpt.llm.base import Message
from autogpt.llm.api_manager import ApiManager
agent=Agent.__new__(Agent)
agent.history=[]
class History(list):
    def add(self,role,content,*_):self.append(Message(role,content))
agent.history=History()
canonical={'thoughts':'read','command':{'name':'read_range','args':{'project_name':'Csv','bug_index':'11','filepath':'F.java','startline':1,'endline':3}}}
agent.parse_and_process_response=Mock(return_value=('read_range',canonical['command']['args'],canonical))
raw=SimpleNamespace(content='{"command":"read_range","params":{}}')
result=BaseAgent.on_response(agent,raw,'one-shot',[Message('user','next')],'next')
assert result[0]=='read_range' and json.loads(agent.history[-1].content)==canonical
assert raw.content=='{"command":"read_range","params":{}}'
os.environ.update(FORMAL_SPEC_BUDGET_MODEL='fixture',FORMAL_SPEC_INPUT_PRICE='1.25',FORMAL_SPEC_OUTPUT_PRICE='5')
manager=ApiManager();manager.reset();manager.update_cost(1000,200,'fixture')
assert abs(manager.get_total_cost()-.00225)<1e-12
''', tmp_path)


@pytest.mark.parametrize('cli_limit,command_limit,expected', [(1,40,1),(3,40,3),(5,2,2)])
def test_native_continuous_budget_is_not_reset(tmp_path, cli_limit, command_limit, expected):
    native_check(f'''
from types import SimpleNamespace
from unittest.mock import Mock, patch
from contextlib import nullcontext
from autogpt.agents.base import BaseAgent
import autogpt.app.main as module
agent=SimpleNamespace(config=SimpleNamespace(continuous_mode=True, continuous_limit={cli_limit}, plain_output=True),
    ai_config=SimpleNamespace(ai_name='fixture'), prompt_dictionary={{}}, hyperparams={{'commands_limit':{command_limit}}},
    think=Mock(return_value=('read_range',{{}},{{}})), execute=Mock(return_value='read result'))
agent._stop_run=lambda reason,code:BaseAgent._stop_run(agent,reason,code)
with patch.object(module,'Spinner',return_value=nullcontext()), patch.object(module,'display_cycle_header'), patch.object(module,'update_user'), patch.object(module,'_display_cycle_cost_summary'), patch.object(module,'get_user_feedback',side_effect=AssertionError('Continuous mode asked for input')):
    try:
        module.run_interaction_loop(agent)
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError('Budget exhaustion was reported as success')
assert agent.execute.call_count == agent.think.call_count == {expected}
assert agent.hyperparams['commands_limit'] == {expected}
assert agent.run_exit_code == 2
''', tmp_path)


def test_native_cli_propagates_batch_failure_and_rejects_zero_limit(tmp_path):
    native_check('''
from unittest.mock import patch
from click.testing import CliRunner
import repairagent as module
import json
from inspect import signature
from autogpt.commands.defects4j import write_range
interface=json.loads((module.SCRIPT_DIR/'commands_interface.json').read_text())
assert interface['write_range']==[name for name in signature(write_range).parameters if name!='agent']
for invalid in (0,-1,True):
    try: module._resolve_max_cycles('unused',invalid)
    except ValueError: pass
    else: raise AssertionError('Invalid cycle limit accepted')
assert CliRunner().invoke(module.cli,['run','--bugs','Csv 11','--max-cycles','0']).exit_code == 2
with patch.object(module,'setup_defects4j_env'), patch.object(module.shutil,'which',return_value='fixture-defects4j'), patch.object(module,'generate_commands_descriptions'), patch.object(module,'increment_experiment',return_value='fixture'), patch.object(module,'run_single_bug',side_effect=[SystemExit(2),SystemExit(0)]):
    try: module.execute_run([('Csv','11'),('Csv','12')],'fixture',str(module.SCRIPT_DIR/'hyperparams.json'),1)
    except SystemExit as exc: assert exc.code == 1
    else: raise AssertionError('Failed batch exited successfully')
with patch.object(module,'setup_defects4j_env'), patch.object(module.shutil,'which',return_value='fixture-defects4j'), patch.object(module,'generate_commands_descriptions'), patch.object(module,'increment_experiment',return_value='fixture'), patch.object(module,'run_single_bug',side_effect=SystemExit(0)):
    module.execute_run([('Csv','11')],'fixture',str(module.SCRIPT_DIR/'hyperparams.json'),1)
''', tmp_path)
