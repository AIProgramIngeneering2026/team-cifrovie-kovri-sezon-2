import pytest

from app.registry import DuplicateToolError, Registry, UnknownToolError
from app.tools.asleep import AsleepTool
from app.tools.fetch import FetchTool
from tests.fakes import EchoTool


def test_registry_get_registered_type_returns_same_tool() -> None:
    fetch = FetchTool()
    registry = Registry([AsleepTool(), fetch])

    tool = registry.get("fetch")

    assert tool is fetch
    assert registry.types() == ["asleep", "fetch"]


def test_registry_register_new_type_makes_tool_available() -> None:
    registry = Registry([AsleepTool()])
    echo = EchoTool()

    registry.register(echo)

    assert registry.get("echo") is echo
    assert registry.types() == ["asleep", "echo"]


def test_registry_types_when_empty_returns_empty_list() -> None:
    registry = Registry()

    types = registry.types()

    assert types == []


@pytest.mark.parametrize("type_", ["resize", "", "ASLEEP", "asleep ", "fetch/v2"])
def test_registry_get_unknown_type_raises_unknown_tool_error(type_: str) -> None:
    registry = Registry([AsleepTool(), FetchTool()])

    with pytest.raises(UnknownToolError) as exc_info:
        _ = registry.get(type_)

    assert exc_info.value.code == "unknown_type"
    assert exc_info.value.type_ == type_
    assert isinstance(exc_info.value, KeyError)  # контракт: неизвестный тип — KeyError


def test_registry_register_duplicate_type_raises_and_keeps_first_tool() -> None:
    first = AsleepTool()
    registry = Registry([first])

    with pytest.raises(DuplicateToolError) as exc_info:
        registry.register(AsleepTool())

    assert exc_info.value.type_ == "asleep"
    assert registry.get("asleep") is first
    assert registry.types() == ["asleep"]


def test_registry_init_with_duplicate_types_raises_duplicate_error() -> None:
    tools = [EchoTool(), EchoTool()]

    with pytest.raises(DuplicateToolError) as exc_info:
        _ = Registry(tools)

    assert exc_info.value.type_ == "echo"
