import csv
import io
import re

KEY = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
RESERVED = {"model", "mode", "document", "ocr", "dpi", "api_key", "authorization", "base_url"}


def parse_options(value: str) -> dict[str, str]:
    """세미콜론 분리, 큰따옴표로 값 전체를 감싸며 중복 키는 거부한다."""
    options = {}
    if not value:
        return options
    try:
        items = next(csv.reader(io.StringIO(value), delimiter=";", strict=True))
    except (csv.Error, StopIteration) as error:
        raise ValueError("추가 API 옵션 형식이 올바르지 않습니다") from error
    for item in items:
        key, separator, option = item.partition("=")
        key = key.strip()
        if not separator or not KEY.fullmatch(key) or not option.strip():
            raise ValueError("추가 API 옵션은 key=value 형식이어야 합니다")
        if key.lower() in RESERVED or key in options:
            raise ValueError(f"추가 API 옵션의 공통 필드 또는 중복 키: {key}")
        options[key] = option.strip()
    return options


