# Вход юриста в run2.py — только по логину и паролю (регистрация юристов убрана)
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import run2


def make_message(text: str):
    message = MagicMock()
    message.text = text
    message.from_user = MagicMock(id=555, username="law")
    message.answer = AsyncMock()
    message.delete = AsyncMock()
    return message


def make_state(login: str):
    state = AsyncMock()
    state.get_data.return_value = {"login": login}
    return state


@pytest.mark.asyncio
@pytest.mark.parametrize("login,password", [("lawyer", "wrong"), ("other", "lawyer")])
async def test_wrong_credentials_rejected(login, password):
    message = make_message(password)
    with patch.object(run2, "log_in", AsyncMock()) as log_in:
        await run2.login_get_password(message, make_state(login))

    log_in.assert_not_called()
    message.delete.assert_called_once()  # пароль не остаётся в чате
    assert "Неверный логин или пароль" in message.answer.call_args.args[0]


@pytest.mark.asyncio
async def test_correct_credentials_log_in():
    message = make_message(run2.LAWYER_PASSWORD)
    with patch.object(run2, "log_in", AsyncMock()) as log_in, \
         patch.object(run2, "set_personal_commands", AsyncMock()):
        await run2.login_get_password(message, make_state(run2.LAWYER_LOGIN))

    log_in.assert_called_once_with(message.from_user)
    message.delete.assert_called_once()
    assert "Вы вошли" in message.answer.call_args.args[0]


@pytest.mark.asyncio
async def test_menu_requires_login():
    message = make_message(run2.BTN_TAKE)
    with patch.object(run2, "is_lawyer", AsyncMock(return_value=False)):
        await run2.take_question(message, AsyncMock())

    assert "Сначала войдите" in message.answer.call_args.args[0]
