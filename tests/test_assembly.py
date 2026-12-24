import operator
from typing import Annotated

import pytest
from langchain.agents.middleware import AgentMiddleware, AgentState
from langchain_core.tools import tool

from harness.assembly import bind_plan, plan_agent
from harness.control import RunStop
from harness.models import Offline
from harness.store import Store
from harness.subagents.specs import Role


@tool
def read_file(name: str) -> str:
    """Tool description withheld from the manifest."""
    return name


def plan(*tools, **options):
    defaults = {
        "model": Offline(),
        "role": None,
        "remote": [],
        "middleware": [],
        "prompt": "",
        "policy": {},
    }
    return plan_agent(tools=list(tools), **(defaults | options))


def test_tool_provenance_and_role():
    role = Role(name="reader", description="Read", prompt="Read", tools={"read_file"})
    remote = read_file.model_copy(update={"name": "server_lookup"})
    worker = plan(read_file, role=role)
    assert worker.tools == [read_file]
    assert worker.as_dict()["tools"][0]["effect"] == "read"
    entry = plan(remote, remote=[remote]).as_dict()["tools"][0]
    assert (entry["source"], entry["effect"]) == ("mcp", "external")
    with pytest.raises(ValueError, match="Duplicate"):
        plan(read_file, read_file)
    with pytest.raises(ValueError, match="Reserved"):
        plan(read_file, remote=[read_file])
    with pytest.raises(ValueError, match="Unauthorized"):
        plan(read_file, remote, remote=[remote], role=role)
    with pytest.raises(ValueError, match="Missing worker"):
        plan(role=role)


def test_middleware_cannot_replace_reducers_or_grant_tools():
    class AppendState(AgentState):
        results: Annotated[list[str], operator.add]

    class ExtendState(AgentState):
        results: Annotated[list[str], operator.concat]

    class Append(AgentMiddleware):
        state_schema = AppendState

    class Extend(AgentMiddleware):
        state_schema = ExtendState

    class Extra(AgentMiddleware):
        tools = (read_file,)

    with pytest.raises(ValueError, match="reducer: results"):
        plan(middleware=[Append(), Extend()])
    with pytest.raises(ValueError, match="Duplicate middleware"):
        plan(middleware=[Append(), Append()])
    with pytest.raises(ValueError, match="Unplanned middleware"):
        plan(middleware=[Extra()])


def test_branch_contract_survives_retry_without_persisting_secrets(tmp_path):
    class Failing(Offline):
        pass

    store = Store(tmp_path)
    try:
        run = store.begin(store.thread("test")["id"], "private command")
        options = {"prompt": "private prompt", "policy": {"key": "private value"}}
        original = plan(read_file, model=Failing(), **options)
        bind_plan(store, run, None, original)
        retry = dict(run, attempt=2)
        bind_plan(store, retry, None, plan(read_file, **options))
        changed = plan(read_file, **(options | {"policy": {"key": "different"}}))
        bind_plan(store, retry, "worker-1", changed)
        with pytest.raises(RunStop) as exc:
            bind_plan(store, retry, None, changed)
        assert exc.value.reason == "configuration_changed"
        rows = store.all("SELECT branch,manifest FROM assembly_plans")
        assert {row["branch"] for row in rows} == {"", "worker-1"}
        assert original.fingerprint in next(
            r["manifest"] for r in rows if not r["branch"]
        )
        assert "private" not in str(rows) and "withheld" not in str(rows)
    finally:
        store.db.close()
