"""저장·전달할 때만 검사하는 공통 형식."""

from datetime import datetime
from typing import Annotated, Any

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

Text = Annotated[str, Field(pattern=r"\S")]
Identifier = Annotated[str, Field(pattern=r"^\S+$")]
Version = Annotated[int, Field(ge=1)]
Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


def _moment(value: str) -> str:
    # 그래프의 승인 해시는 시각 문자열의 원래 표기도 구분한다.
    if datetime.fromisoformat(value).tzinfo is None:
        raise ValueError("시간대가 필요합니다")
    return value


Moment = Annotated[
    str,
    Field(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:[0-5]\d)$"),
    AfterValidator(_moment),
]


class Contract(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid", hide_input_in_errors=True)

    @model_validator(mode="before")
    @classmethod
    def known_fields(cls, data: Any) -> Any:
        # 알 수 없는 키 자체에 비밀값이 들어 있을 수 있다.
        if isinstance(data, dict) and not data.keys() <= cls.model_fields.keys():
            raise ValueError("알 수 없는 항목입니다")
        return data
