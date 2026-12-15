from PySide6.QtCore import QSettings


SHOW_GAME_RESULT_KEY = "match/showGameResult"


def load_show_game_result(settings: QSettings) -> bool:
    value = settings.value(SHOW_GAME_RESULT_KEY, True)
    # INI形式を開き直すとboolを文字列で取得することがある。
    return not (value is False or (isinstance(value, str) and value == "false"))


def store_show_game_result(settings: QSettings, value: bool) -> None:
    settings.setValue(SHOW_GAME_RESULT_KEY, value)
