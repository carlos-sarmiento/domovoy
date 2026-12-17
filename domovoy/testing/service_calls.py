from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class ServiceCall:
    """A Home Assistant service call captured by the test harness."""

    domain: str
    service: str
    data: dict[str, object] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return f"{self.domain}.{self.service}"


class ServiceCalls:
    """Ordered service-call recorder with subset assertions."""

    def __init__(self) -> None:
        self.calls: list[ServiceCall] = []

    @property
    def last(self) -> ServiceCall | None:
        return self.calls[-1] if self.calls else None

    def record(self, domain: str, service: str, **kwargs: object) -> ServiceCall:
        call = ServiceCall(domain=domain, service=service, data=dict(kwargs))
        self.calls.append(call)
        return call

    def clear(self) -> None:
        self.calls.clear()

    def matching(self, service_name: str, **subset_kwargs: object) -> list[ServiceCall]:
        return [
            call
            for call in self.calls
            if call.name == service_name
            and all(key in call.data and call.data[key] == value for key, value in subset_kwargs.items())
        ]

    def assert_called_with(self, service_name: str, **subset_kwargs: object) -> ServiceCall:
        matches = self.matching(service_name, **subset_kwargs)
        if matches:
            return matches[-1]

        rendered = ", ".join(f"{call.name}({call.data!r})" for call in self.calls) or "<none>"
        msg = f"Expected {service_name} call matching {subset_kwargs!r}; recorded calls: {rendered}"
        raise AssertionError(msg)

    def assert_never_called(self, service_name: str) -> None:
        matches = [call for call in self.calls if call.name == service_name]
        if matches:
            rendered = ", ".join(repr(call.data) for call in matches)
            msg = f"Expected {service_name} to never be called; matching calls: {rendered}"
            raise AssertionError(msg)
