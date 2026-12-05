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


class MergeConflictError(ApiError):
    """A proposal based on an older draft conflicts with merged edits."""

    def __init__(self, details: dict):
        super().__init__(409, "MERGE_CONFLICT",
                         "proposal conflicts with edits already merged after its base draft", details)


class MergeSignoffError(ApiError):
    def __init__(self, details: dict):
        super().__init__(409, "MERGE_SIGNOFF_REQUIRED",
                         "the proposal (or current draft's adopted material) needs a valid reviewer sign-off", details)


class MergeStaleDraftError(ApiError):
    def __init__(self, details: dict):
        super().__init__(409, "STALE_DRAFT",
                         "expected draft is not the workspace's current draft", details)


class MergeDeliveryBlockedError(ApiError):
    def __init__(self, details: dict):
        super().__init__(409, "DELIVERY_BLOCKED", "current draft cannot be delivered", details)


class MergeComplianceError(ApiError):
    def __init__(self, report: dict):
        super().__init__(422, "DELIVERY_COMPLIANCE_FAILED",
                         "current draft fails the existing editing compliance checks", {"report": report})
        self.report = report


class MergeConflictError(ApiError):
    def __init__(self, details: dict):
        super().__init__(409, "MERGE_CONFLICT", "proposal conflicts with edits already merged after its base draft", details)


class MergeSignoffError(ApiError):
    def __init__(self, details: dict):
        super().__init__(409, "MERGE_SIGNOFF_REQUIRED", "current draft still needs proposal sign-offs", details)


class StaleDraftError(ApiError):
    def __init__(self, details: dict):
        super().__init__(409, "STALE_DRAFT", "expected draft is not the current draft", details)


class DeliveryComplianceError(ApiError):
    def __init__(self, report: dict):
        super().__init__(422, "DELIVERY_COMPLIANCE_FAILED", "delivered draft does not pass editing compliance", {"report": report})
        self.report = report
