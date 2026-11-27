import pytest
from unittest.mock import AsyncMock, patch

import run2


def _commands(bot_mock) -> set[str]:
    commands = bot_mock.set_my_commands.call_args.args[0]
    return {c.command for c in commands}


@pytest.mark.asyncio
async def test_set_personal_commands_logged_out():
    with patch.object(run2, "bot", AsyncMock()) as bot:
        await run2.set_personal_commands(1111, logged_in=False)
    assert _commands(bot) == {"start", "login"}


@pytest.mark.asyncio
async def test_set_personal_commands_logged_in():
    with patch.object(run2, "bot", AsyncMock()) as bot:
        await run2.set_personal_commands(1111, logged_in=True)
    assert {"takequestion", "aichats", "logout"} <= _commands(bot)
    assert "lawinfo" not in _commands(bot)
