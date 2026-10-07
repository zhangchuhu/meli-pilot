"""Verified host editing capabilities, independent of any model API."""
from dataclasses import asdict, dataclass, fields


class CapabilityError(ValueError):
    pass


@dataclass(frozen=True)
class GenerationCapabilities:
    backend_id: str
    supports_edit: bool
    max_input_images: int | None
    size_mode: str
    timeout_seconds: int | None
    result_delivery: str
    supports_query: bool
    version: str
    provenance: str
    model: str | None = None

    def __post_init__(self):
        for name in ('backend_id', 'size_mode', 'result_delivery', 'version', 'provenance'):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip() or len(value) > 2048:
                raise CapabilityError(f'{name} requires bounded verified provenance')
        if type(self.supports_edit) is not bool or type(self.supports_query) is not bool:
            raise CapabilityError('capability support flags must be booleans')
        for name in ('max_input_images', 'timeout_seconds'):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or value <= 0):
                raise CapabilityError(f'{name} must be a positive integer or null')
        if self.model is not None and (not isinstance(self.model, str) or not self.model.strip() or len(self.model) > 256):
            raise CapabilityError('actual model must be a bounded string or null')

    def validate_inputs(self, total_images: int) -> None:
        if not self.supports_edit:
            raise CapabilityError('capability_unavailable: image editing unsupported')
        if type(total_images) is not int or total_images < 2:
            raise CapabilityError('editing requires the target and at least one reference')
        if total_images > 10:
            raise CapabilityError('capacity_insufficient: local policy allows at most ten input images')
        if self.max_input_images is not None and total_images > self.max_input_images:
            raise CapabilityError('capacity_insufficient: required images exceed host capacity')

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: object):
        if not isinstance(value, dict) or set(value) != {field.name for field in fields(cls)}:
            raise CapabilityError('capability snapshot fields are invalid')
        return cls(**value)
