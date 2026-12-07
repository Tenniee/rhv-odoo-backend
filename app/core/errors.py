from fastapi import HTTPException, status


def service_unavailable(detail: str = "The service is not ready.") -> HTTPException:
    return HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=detail)

