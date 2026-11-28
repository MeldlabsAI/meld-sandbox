"""Optional OpenTelemetry tracing.

Enabled when OTEL_EXPORTER_OTLP_ENDPOINT (or OTEL_EXPORTER_OTLP_TRACES_ENDPOINT) is set and the
`otel` extra is installed. Incoming W3C trace context is continued, and every control-plane ->
runner request carries `traceparent`, so a trace spans API, runner and guest toolbox.
"""
import contextlib
import os
import sys

_tracer = None
_propagate = None


def setup(service_name="meld-sandbox-api"):
    global _tracer, _propagate
    if not (os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")):
        return False
    try:
        from opentelemetry import propagate, trace
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError as e:
        print(f"[api] OpenTelemetry requested but unavailable ({e}); install meld-sandbox[otel]",
              file=sys.stderr, flush=True)
        return False
    provider = TracerProvider(resource=Resource.create({
        "service.name": os.environ.get("OTEL_SERVICE_NAME", service_name)}))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    _tracer = trace.get_tracer("meldsandbox")
    _propagate = propagate
    return True


def enabled():
    return _tracer is not None


@contextlib.contextmanager
def server_span(name, headers, attributes=None):
    """Continue the caller's trace (if any) for one request."""
    if not _tracer:
        yield None
        return
    from opentelemetry.trace import SpanKind
    ctx = _propagate.extract(dict(headers))
    with _tracer.start_as_current_span(name, context=ctx, kind=SpanKind.SERVER,
                                       attributes=attributes or {}) as span:
        yield span


@contextlib.contextmanager
def span(name, attributes=None):
    if not _tracer:
        yield None
        return
    with _tracer.start_as_current_span(name, attributes=attributes or {}) as s:
        yield s


def inject(headers):
    """Add traceparent/tracestate for the current span to an outgoing header dict."""
    if _propagate:
        _propagate.inject(headers)
    return headers
