from dataclasses import dataclass

from fastapi import HTTPException


@dataclass(frozen=True)
class Page:
    limit: int = 50
    offset: int = 0

    def validate(self, maximum: int = 100) -> "Page":
        if self.limit < 1 or self.limit > maximum or self.offset < 0:
            raise HTTPException(status_code=422, detail=f"Use a page size from 1 to {maximum}.")
        return self


def parse_date_range(start, end):
    if start is not None and end is not None and start > end:
        raise HTTPException(status_code=422, detail="The start date must be before the end date.")
    return start, end

