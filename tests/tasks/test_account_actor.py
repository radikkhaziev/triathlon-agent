"""actor_delete_user_data: erase first, then confirm in Telegram."""

from unittest.mock import patch

from data.db import UserDTO
from tasks.actors import actor_delete_user_data

_MODULE = "tasks.actors.account"


def _run(*, erased: bool):
    user = UserDTO(id=1, chat_id="111", language="en")
    with (
        patch(f"{_MODULE}.erase_user_data", return_value=erased) as erase,
        patch(f"{_MODULE}.TelegramTool") as tool,
    ):
        actor_delete_user_data(user.model_dump())
    return erase, tool


def test_erases_and_confirms_in_the_language_of_the_user():
    erase, tool = _run(erased=True)

    erase.assert_called_once_with(1)
    text = tool.return_value.send_message.call_args.args[0]
    assert text.startswith("Your Endurai data has been deleted")


def test_repeated_message_sends_nothing():
    _, tool = _run(erased=False)

    tool.assert_not_called()
