//! Optional OpenTelemetry tracing. Spans are exported over OTLP/HTTP only when
//! `OTEL_EXPORTER_OTLP_ENDPOINT` (or the traces-specific variant) is set; otherwise
//! every helper is a cheap no-op and incoming `traceparent` headers pass through.

use axum::http::{HeaderMap, HeaderName, HeaderValue};
use opentelemetry::{
    Context, KeyValue, global,
    propagation::{Extractor, Injector},
    trace::{Span, Status, TraceContextExt, Tracer},
};
use opentelemetry_sdk::{Resource, propagation::TraceContextPropagator, trace::SdkTracerProvider};
use std::sync::OnceLock;

static PROVIDER: OnceLock<SdkTracerProvider> = OnceLock::new();

pub fn init() {
    let configured = [
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
    ]
    .iter()
    .any(|v| std::env::var(v).is_ok_and(|x| !x.is_empty()));
    if !configured {
        return;
    }
    let exporter = match opentelemetry_otlp::SpanExporter::builder()
        .with_http()
        .build()
    {
        Ok(e) => e,
        Err(e) => {
            eprintln!("OpenTelemetry exporter disabled: {e}");
            return;
        }
    };
    let provider = SdkTracerProvider::builder()
        .with_batch_exporter(exporter)
        .with_resource(
            Resource::builder()
                .with_service_name("meld-sandbox-runner")
                .build(),
        )
        .build();
    global::set_text_map_propagator(TraceContextPropagator::new());
    global::set_tracer_provider(provider.clone());
    let _ = PROVIDER.set(provider);
}

pub fn enabled() -> bool {
    PROVIDER.get().is_some()
}

pub fn shutdown() {
    if let Some(p) = PROVIDER.get() {
        let _ = p.shutdown();
    }
}

struct HeaderExtract<'a>(&'a HeaderMap);
impl Extractor for HeaderExtract<'_> {
    fn get(&self, key: &str) -> Option<&str> {
        self.0.get(key).and_then(|v| v.to_str().ok())
    }
    fn keys(&self) -> Vec<&str> {
        self.0.keys().map(|k| k.as_str()).collect()
    }
}
struct HeaderInject<'a>(&'a mut HeaderMap);
impl Injector for HeaderInject<'_> {
    fn set(&mut self, key: &str, value: String) {
        if let (Ok(k), Ok(v)) = (HeaderName::try_from(key), HeaderValue::try_from(value)) {
            self.0.insert(k, v);
        }
    }
}

/// Start a span as a child of the request's `traceparent` (if any).
pub fn start(name: &'static str, headers: Option<&HeaderMap>, attrs: Vec<KeyValue>) -> Context {
    if !enabled() {
        return Context::new();
    }
    let parent = headers
        .map(|h| global::get_text_map_propagator(|p| p.extract(&HeaderExtract(h))))
        .unwrap_or_default();
    child(name, &parent, attrs)
}

pub fn child(name: &'static str, parent: &Context, attrs: Vec<KeyValue>) -> Context {
    if !enabled() {
        return Context::new();
    }
    let tracer = global::tracer("meld-sandbox-runner");
    let mut span = tracer.start_with_context(name, parent);
    span.set_attributes(attrs);
    parent.with_span(span)
}

/// Replace outgoing `traceparent` with the current span. Without a provider, the
/// caller's headers (including an incoming traceparent) are left untouched.
pub fn inject(cx: &Context, headers: &mut HeaderMap) {
    if enabled() && cx.has_active_span() {
        global::get_text_map_propagator(|p| p.inject_context(cx, &mut HeaderInject(headers)));
    }
}

pub fn finish<T, E: std::fmt::Display>(cx: &Context, result: &Result<T, E>) {
    if !enabled() {
        return;
    }
    let span = cx.span();
    if let Err(e) = result {
        span.set_status(Status::error(e.to_string()));
    }
    span.end();
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn disabled_is_passthrough() {
        let mut h = HeaderMap::new();
        h.insert(
            "traceparent",
            HeaderValue::from_static("00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"),
        );
        let cx = start("x", Some(&h), vec![]);
        inject(&cx, &mut h);
        assert_eq!(
            h["traceparent"],
            "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
        );
        finish::<(), String>(&cx, &Ok(()));
    }
}
