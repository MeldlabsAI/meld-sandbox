//! Bounded, sequence-numbered change feed served at `GET /events`.

use serde_json::{Map, Value, json};
use std::collections::VecDeque;

pub struct Ring {
    epoch: String,
    seq: u64,
    cap: usize,
    buf: VecDeque<Value>,
}

impl Ring {
    pub fn new(epoch: String, cap: usize) -> Self {
        Self {
            epoch,
            seq: 0,
            cap: cap.max(1),
            buf: VecDeque::new(),
        }
    }

    /// Append an event; `seq` and `at` are assigned here.
    pub fn push(&mut self, at: f64, mut fields: Map<String, Value>) -> u64 {
        self.seq += 1;
        fields.insert("seq".into(), self.seq.into());
        fields.insert("at".into(), at.into());
        self.buf.push_back(Value::Object(fields));
        while self.buf.len() > self.cap {
            self.buf.pop_front();
        }
        self.seq
    }

    /// Events after `since`. `truncated` means the caller missed events (ring overflow,
    /// or a sequence number from another epoch) and must resynchronize fully.
    pub fn since(&self, since: u64) -> Value {
        let oldest = self
            .buf
            .front()
            .and_then(|e| e["seq"].as_u64())
            .unwrap_or(self.seq + 1);
        let truncated = since > self.seq || since + 1 < oldest;
        let events: Vec<_> = self
            .buf
            .iter()
            .filter(|e| e["seq"].as_u64().unwrap_or(0) > since)
            .cloned()
            .collect();
        json!({"epoch": self.epoch, "seq": self.seq, "truncated": truncated, "events": events})
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ev(id: &str) -> Map<String, Value> {
        json!({"sandbox_id": id, "type": "state", "state": "running"})
            .as_object()
            .unwrap()
            .clone()
    }

    #[test]
    fn returns_events_after_cursor() {
        let mut r = Ring::new("e".into(), 10);
        r.push(1.0, ev("a"));
        r.push(2.0, ev("b"));
        let out = r.since(1);
        assert_eq!(out["seq"], 2);
        assert_eq!(out["truncated"], false);
        assert_eq!(out["events"].as_array().unwrap().len(), 1);
        assert_eq!(out["events"][0]["sandbox_id"], "b");
        assert_eq!(r.since(2)["events"].as_array().unwrap().len(), 0);
        assert_eq!(r.since(0)["truncated"], false);
    }

    #[test]
    fn overflow_and_foreign_cursor_truncate() {
        let mut r = Ring::new("e".into(), 2);
        for id in ["a", "b", "c", "d"] {
            r.push(0.0, ev(id));
        }
        assert_eq!(r.since(0)["truncated"], true);
        assert_eq!(r.since(1)["truncated"], true);
        assert_eq!(r.since(2)["truncated"], false);
        assert_eq!(r.since(99)["truncated"], true);
        let empty = Ring::new("e".into(), 2);
        assert_eq!(empty.since(0)["truncated"], false);
    }
}
