from PySide6.QtCore import QSettings

from source.controller.match_controller import AI_MOVE_MIN_MS_VALUES, validate_ai_move_min_ms


AI_MOVE_MIN_MS_KEY = "match/aiMoveMinMs"
DEFAULT_AI_MOVE_MIN_MS = 1000


def load_ai_move_min_ms(settings: QSettings) -> int:
    value = settings.value(AI_MOVE_MIN_MS_KEY, DEFAULT_AI_MOVE_MIN_MS)
    if isinstance(value, str):
        # INIファイルからは整数も文字列で読み込まれる。
        value = next((ms for ms in AI_MOVE_MIN_MS_VALUES if str(ms) == value), None)
    try:
        return validate_ai_move_min_ms(value)
    except ValueError:
        return DEFAULT_AI_MOVE_MIN_MS


def store_ai_move_min_ms(settings: QSettings, value: object) -> None:
    settings.setValue(AI_MOVE_MIN_MS_KEY, validate_ai_move_min_ms(value))
