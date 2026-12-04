class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}


class ValidationError(ApiError):
    def __init__(self, message: str, details=None):
        super().__init__(400, "VALIDATION_ERROR", message, details)


class NotFoundError(ApiError):
    def __init__(self, resource: str, resource_id: str):
        super().__init__(404, "NOT_FOUND", f"{resource} {resource_id!r} not found", {"resource": resource, "id": resource_id})


class ConflictError(ApiError):
    def __init__(self, message: str, details=None):
        super().__init__(409, "CONFLICT", message, details)


class RightsViolationError(ApiError):
    def __init__(self, report: dict):
        super().__init__(422, "RIGHTS_VIOLATION", "version does not satisfy rights, attribution, or required-scene coverage", {"report": report})
        self.report = report


class CapacityError(ApiError):
    def __init__(self, details: dict):
        super().__init__(409, "LICENSE_CAPACITY_EXCEEDED", "license concurrent-order capacity is full", details)
