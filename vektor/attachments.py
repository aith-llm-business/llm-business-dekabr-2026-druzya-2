"""Meeting-specific text material, never added to the normative corpus."""
from .contracts import ContractError, bounded_string

MAX_MATERIALS = 5
MAX_MATERIAL_CHARS = 12000
MATERIAL_TYPES = {
    "client_email": "Письмо клиента", "colleague_email": "Письмо коллеги",
    "approval": "Материал согласования", "proposal": "Коммерческое предложение",
    "contract": "Проект договора", "technical": "Технический документ", "other": "Другой материал",
}


def validate_text(value):
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_MATERIAL_CHARS:
        raise ContractError("Материал должен содержать от 1 до 12 000 символов.")
    if any(ord(c) < 32 and c not in "\n\r\t" for c in value):
        raise ContractError("В материале недопустимые управляющие символы.")
    return value.replace("\r\n", "\n").replace("\r", "\n").strip()


def validate_material(data):
    if set(data) != {"review_token", "title", "kind", "text", "synthetic"} or data.get("synthetic") is not True:
        raise ContractError("Неверный запрос материала. Допустимы только учебные данные.")
    title = bounded_string(data.get("title"), maximum=140)
    if any(ord(c) < 32 for c in title) or not isinstance(data.get("kind"), str) or data["kind"] not in MATERIAL_TYPES:
        raise ContractError("Укажите название и тип материала.")
    return title, data["kind"], validate_text(data["text"])
