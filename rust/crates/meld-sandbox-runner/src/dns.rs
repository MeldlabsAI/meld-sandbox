//! Policy-enforcing DNS forwarder for domain-based guest egress allowlists.
//!
//! A guest whose egress is restricted by domain resolves names only through this
//! forwarder. Names outside the policy are refused, and IPv4 addresses from allowed
//! answers are admitted to the guest's firewall chain before the answer is returned, so
//! the guest can never connect to an address it learned before the rule exists.

use anyhow::{Result, bail};
use futures_util::future::BoxFuture;
use std::{
    net::{Ipv4Addr, SocketAddr},
    sync::Arc,
    time::Duration,
};
use tokio::net::UdpSocket;

const TYPE_A: u16 = 1;
const TYPE_AAAA: u16 = 28;
const TYPE_SVCB: u16 = 64;
const TYPE_HTTPS: u16 = 65;
const CLASS_IN: u16 = 1;
const RCODE_SERVFAIL: u16 = 2;
const RCODE_REFUSED: u16 = 5;
const UPSTREAM_TIMEOUT: Duration = Duration::from_secs(2);
const MAX_IN_FLIGHT: usize = 128;

#[derive(Clone, Debug)]
pub struct DomainPolicy {
    exact: Vec<String>,
    /// Stored with a leading dot: `*.example.com` → `.example.com`.
    suffixes: Vec<String>,
}

fn normalize(name: &str) -> String {
    name.strip_suffix('.').unwrap_or(name).to_ascii_lowercase()
}

impl DomainPolicy {
    /// Exact names or a single leading "*." wildcard; case-insensitive; trailing dot ignored.
    /// Errors on empty labels, invalid chars, wildcards elsewhere, >253 chars.
    pub fn new(patterns: &[String]) -> Result<Self> {
        let mut policy = Self {
            exact: Vec::new(),
            suffixes: Vec::new(),
        };
        for pattern in patterns {
            let normalized = normalize(pattern.trim());
            let (wildcard, name) = match normalized.strip_prefix("*.") {
                Some(rest) => (true, rest),
                None => (false, normalized.as_str()),
            };
            if name.is_empty() || name.len() > 253 {
                bail!("invalid domain pattern {pattern:?}")
            }
            for label in name.split('.') {
                if label.is_empty()
                    || label.len() > 63
                    || !label
                        .bytes()
                        .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
                {
                    bail!("invalid domain pattern {pattern:?}")
                }
            }
            if wildcard {
                policy.suffixes.push(format!(".{name}"));
            } else {
                policy.exact.push(name.to_string());
            }
        }
        Ok(policy)
    }

    /// "*.example.com" matches "a.example.com" and "a.b.example.com" but not "example.com".
    pub fn allows(&self, name: &str) -> bool {
        let name = normalize(name);
        self.exact.contains(&name)
            || self
                .suffixes
                .iter()
                .any(|s| name.len() > s.len() && name.ends_with(s.as_str()))
    }
}

/// Runs until the task is aborted. Allowed queries are forwarded to the upstreams (first
/// success, ~2s timeout each); IPv4 addresses from A records in the answer section
/// (including those after CNAMEs) are passed to `admit` and awaited BEFORE replying.
/// Disallowed names get REFUSED (rcode 5) with id/question preserved. AAAA queries for
/// allowed names get NOERROR with no answers (guests are IPv4-only). Malformed packets
/// are dropped.
pub async fn serve(
    socket: UdpSocket,
    upstreams: Vec<SocketAddr>,
    policy: DomainPolicy,
    admit: Arc<dyn Fn(Vec<Ipv4Addr>) -> BoxFuture<'static, ()> + Send + Sync>,
) -> Result<()> {
    if upstreams.is_empty() {
        bail!("DNS forwarder needs at least one upstream resolver")
    }
    let socket = Arc::new(socket);
    let upstreams = Arc::new(upstreams);
    let policy = Arc::new(policy);
    let in_flight = Arc::new(tokio::sync::Semaphore::new(MAX_IN_FLIGHT));
    let mut buffer = vec![0u8; 4096];
    loop {
        let (count, peer) = match socket.recv_from(&mut buffer).await {
            Ok(received) => received,
            Err(_) => {
                tokio::time::sleep(Duration::from_millis(10)).await;
                continue;
            }
        };
        // Overloaded: drop; the guest resolver retries.
        let Ok(permit) = in_flight.clone().try_acquire_owned() else {
            continue;
        };
        let packet = buffer[..count].to_vec();
        let (socket, upstreams, policy, admit) = (
            socket.clone(),
            upstreams.clone(),
            policy.clone(),
            admit.clone(),
        );
        tokio::spawn(async move {
            let _permit = permit;
            let reply = match decide(&packet, &policy) {
                Decision::Drop => return,
                Decision::Reply(reply) => reply,
                Decision::Forward { question_end } => {
                    match forward(&packet, &upstreams).await.and_then(|response| {
                        answer_ipv4(&response).map(|addresses| (response, addresses))
                    }) {
                        Some((response, mut addresses)) => {
                            addresses.sort_unstable();
                            addresses.dedup();
                            if !addresses.is_empty() {
                                admit(addresses).await;
                            }
                            response
                        }
                        None => build_reply(&packet, question_end, RCODE_SERVFAIL),
                    }
                }
            };
            let _ = socket.send_to(&reply, peer).await;
        });
    }
}

#[derive(Debug, PartialEq)]
enum Decision {
    Drop,
    Reply(Vec<u8>),
    Forward { question_end: usize },
}

struct Question {
    name: String,
    qtype: u16,
    qclass: u16,
    end: usize,
}

fn read_u16(packet: &[u8], at: usize) -> Option<u16> {
    Some(u16::from_be_bytes([*packet.get(at)?, *packet.get(at + 1)?]))
}

/// Decode a (possibly compressed) name starting at `pos`. Returns the lowercase name, or
/// `None` for anything malformed, and the offset just past the name in the record.
/// Compression pointers must point strictly backwards, which rules out loops. With
/// `strict`, labels must be hostname-like so the text form cannot be ambiguous (a label
/// containing a dot would otherwise look like two labels to the policy).
fn read_name(packet: &[u8], mut pos: usize, strict: bool) -> Option<(String, usize)> {
    let mut name = String::new();
    let mut end = None;
    let mut wire_length = 0;
    loop {
        let length = *packet.get(pos)? as usize;
        match length & 0xC0 {
            0x00 => {
                if length == 0 {
                    pos += 1;
                    break;
                }
                let label = packet.get(pos + 1..pos + 1 + length)?;
                wire_length += length + 1;
                if wire_length > 255 {
                    return None;
                }
                if strict
                    && !label
                        .iter()
                        .all(|b| b.is_ascii_alphanumeric() || *b == b'-' || *b == b'_')
                {
                    return None;
                }
                if !name.is_empty() {
                    name.push('.');
                }
                name.extend(label.iter().map(|b| b.to_ascii_lowercase() as char));
                pos += 1 + length;
            }
            0xC0 => {
                let target = (read_u16(packet, pos)? & 0x3FFF) as usize;
                if target >= pos {
                    return None;
                }
                end.get_or_insert(pos + 2);
                pos = target;
            }
            _ => return None,
        }
    }
    Some((name, end.unwrap_or(pos)))
}

fn read_question(packet: &[u8]) -> Option<Question> {
    if packet.len() < 12 || read_u16(packet, 4)? != 1 {
        return None;
    }
    let (name, after) = read_name(packet, 12, true)?;
    Some(Question {
        name,
        qtype: read_u16(packet, after)?,
        qclass: read_u16(packet, after + 2)?,
        end: after + 4,
    })
}

fn decide(packet: &[u8], policy: &DomainPolicy) -> Decision {
    let Some(flags) = read_u16(packet, 2) else {
        return Decision::Drop;
    };
    if flags & 0x8000 != 0 {
        return Decision::Drop;
    }
    let Some(question) = read_question(packet) else {
        return Decision::Drop;
    };
    let opcode = (flags >> 11) & 0xF;
    if opcode != 0 || !policy.allows(&question.name) {
        return Decision::Reply(build_reply(packet, question.end, RCODE_REFUSED));
    }
    // IPv6 answers and SVCB/HTTPS address hints would bypass IPv4 admission.
    if matches!(question.qtype, TYPE_AAAA | TYPE_SVCB | TYPE_HTTPS) {
        return Decision::Reply(build_reply(packet, question.end, 0));
    }
    Decision::Forward {
        question_end: question.end,
    }
}

/// Answer header + the query's question section, with no records.
fn build_reply(query: &[u8], question_end: usize, rcode: u16) -> Vec<u8> {
    let flags = read_u16(query, 2).unwrap_or(0);
    // QR, original opcode and RD, RA, rcode.
    let flags = 0x8000 | (flags & 0x7800) | (flags & 0x0100) | 0x0080 | rcode;
    let mut reply = Vec::with_capacity(question_end);
    reply.extend_from_slice(&query[..2]);
    reply.extend_from_slice(&flags.to_be_bytes());
    reply.extend_from_slice(&[0, 1, 0, 0, 0, 0, 0, 0]);
    reply.extend_from_slice(&query[12..question_end]);
    reply
}

/// The response must answer this exact query: same id and question.
fn matches_query(query: &[u8], response: &[u8]) -> bool {
    let (Some(asked), Some(answered)) = (read_question(query), read_question(response)) else {
        return false;
    };
    response.get(..2) == query.get(..2)
        && read_u16(response, 2).is_some_and(|f| f & 0x8000 != 0)
        && asked.name == answered.name
        && asked.qtype == answered.qtype
        && asked.qclass == answered.qclass
}

/// Forward the query unchanged over a fresh, connected socket per upstream, so only the
/// chosen upstream can answer and the source port is random.
async fn forward(query: &[u8], upstreams: &[SocketAddr]) -> Option<Vec<u8>> {
    for upstream in upstreams {
        let bind = if upstream.is_ipv4() {
            "0.0.0.0:0"
        } else {
            "[::]:0"
        };
        let Ok(socket) = UdpSocket::bind(bind).await else {
            continue;
        };
        if socket.connect(upstream).await.is_err() || socket.send(query).await.is_err() {
            continue;
        }
        let deadline = tokio::time::Instant::now() + UPSTREAM_TIMEOUT;
        let mut buffer = vec![0u8; 65535];
        while let Ok(Ok(count)) = tokio::time::timeout_at(deadline, socket.recv(&mut buffer)).await
        {
            if matches_query(query, &buffer[..count]) {
                buffer.truncate(count);
                return Some(buffer);
            }
        }
    }
    None
}

/// IPv4 addresses of IN A records in the answer section; `None` if malformed.
fn answer_ipv4(response: &[u8]) -> Option<Vec<Ipv4Addr>> {
    let questions = read_u16(response, 4)?;
    let answers = read_u16(response, 6)?;
    let mut pos = 12;
    for _ in 0..questions {
        pos = read_name(response, pos, false)?.1 + 4;
    }
    let mut addresses = Vec::new();
    for _ in 0..answers {
        let after = read_name(response, pos, false)?.1;
        let rtype = read_u16(response, after)?;
        let class = read_u16(response, after + 2)?;
        let length = read_u16(response, after + 8)? as usize;
        let data = response.get(after + 10..after + 10 + length)?;
        if rtype == TYPE_A && class == CLASS_IN && length == 4 {
            addresses.push(Ipv4Addr::new(data[0], data[1], data[2], data[3]));
        }
        pos = after + 10 + length;
    }
    Some(addresses)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Mutex;
    use std::sync::atomic::{AtomicUsize, Ordering};

    fn policy(patterns: &[&str]) -> DomainPolicy {
        DomainPolicy::new(&patterns.iter().map(|p| p.to_string()).collect::<Vec<_>>()).unwrap()
    }

    fn encode_name(name: &str) -> Vec<u8> {
        let mut out = Vec::new();
        for label in name.split('.').filter(|l| !l.is_empty()) {
            out.push(label.len() as u8);
            out.extend_from_slice(label.as_bytes());
        }
        out.push(0);
        out
    }

    fn query(id: u16, name: &str, qtype: u16) -> Vec<u8> {
        let mut q = id.to_be_bytes().to_vec();
        q.extend_from_slice(&[0x01, 0x00, 0, 1, 0, 0, 0, 0, 0, 0]);
        q.extend(encode_name(name));
        q.extend_from_slice(&qtype.to_be_bytes());
        q.extend_from_slice(&CLASS_IN.to_be_bytes());
        q
    }

    /// Response to `q`: `alias CNAME target` (compressed owner), then A records for target.
    fn response(q: &[u8], cname: Option<&str>, addresses: &[[u8; 4]]) -> Vec<u8> {
        let mut r = q.to_vec();
        r[2] = 0x81;
        r[3] = 0x80;
        let answers = addresses.len() + usize::from(cname.is_some());
        r[6..8].copy_from_slice(&(answers as u16).to_be_bytes());
        let mut owner = vec![0xC0, 12];
        if let Some(target) = cname {
            let target_offset = r.len() + 12;
            let rdata = encode_name(target);
            r.extend_from_slice(&owner);
            r.extend_from_slice(&[0, 5, 0, 1, 0, 0, 0, 60]);
            r.extend_from_slice(&(rdata.len() as u16).to_be_bytes());
            r.extend(rdata);
            owner = vec![0xC0 | (target_offset >> 8) as u8, target_offset as u8];
        }
        for a in addresses {
            r.extend_from_slice(&owner);
            r.extend_from_slice(&[0, 1, 0, 1, 0, 0, 0, 60, 0, 4]);
            r.extend_from_slice(a);
        }
        r
    }

    #[test]
    fn policy_matching() {
        let p = policy(&["PyPI.org.", "*.pythonhosted.org", "api.example.com"]);
        assert!(p.allows("pypi.org"));
        assert!(p.allows("PYPI.ORG."));
        assert!(!p.allows("www.pypi.org"));
        assert!(!p.allows("evilpypi.org"));
        assert!(p.allows("files.pythonhosted.org"));
        assert!(p.allows("a.b.pythonhosted.org"));
        assert!(!p.allows("pythonhosted.org"));
        assert!(!p.allows("evilpythonhosted.org"));
        assert!(!p.allows("pythonhosted.org.evil.com"));
        assert!(p.allows("api.example.com"));
        assert!(!p.allows("example.com"));
        assert!(!policy(&[]).allows("pypi.org"));
    }

    #[test]
    fn policy_validation() {
        for bad in [
            "",
            "*",
            "*.",
            ".",
            "a..b",
            "*.*.example.com",
            "a.*.com",
            "ex*ample.com",
            "a b.com",
            "a/b.com",
            "**.com",
            "é.com",
        ] {
            assert!(DomainPolicy::new(&[bad.to_string()]).is_err(), "{bad:?}");
        }
        assert!(DomainPolicy::new(&[format!("{}.com", "a".repeat(64))]).is_err());
        let long = vec!["a".repeat(60); 5].join(".");
        assert!(long.len() > 253);
        assert!(DomainPolicy::new(&[long]).is_err());
        assert!(
            DomainPolicy::new(&[
                "_acme-challenge.example.com".into(),
                "xn--bcher-kva.example".into()
            ])
            .is_ok()
        );
    }

    #[test]
    fn name_compression_and_loops() {
        let q = query(7, "pypi.org", TYPE_A);
        let r = response(
            &q,
            Some("dualstack.python.map.fastly.net"),
            &[[151, 101, 0, 223]],
        );
        assert_eq!(read_name(&r, 12, true).unwrap().0, "pypi.org");
        assert_eq!(
            answer_ipv4(&r).unwrap(),
            vec![Ipv4Addr::new(151, 101, 0, 223)]
        );
        // Pointer to itself, forward pointer, pointer chain that loops.
        let mut looped = q[..12].to_vec();
        looped.extend_from_slice(&[0xC0, 12]);
        assert!(read_name(&looped, 12, false).is_none());
        let mut forward = q[..12].to_vec();
        forward.extend_from_slice(&[0xC0, 14, 1, b'a', 0]);
        assert!(read_name(&forward, 12, false).is_none());
        let mut chain = q[..12].to_vec();
        chain.extend_from_slice(&[1, b'a', 0xC0, 16, 0xC0, 14]);
        assert!(read_name(&chain, 16, false).is_none());
        // Reserved label types and truncation.
        let mut reserved = q[..12].to_vec();
        reserved.extend_from_slice(&[0x40, 0]);
        assert!(read_name(&reserved, 12, false).is_none());
        assert!(read_name(&q[..16], 12, false).is_none());
        // Names longer than 255 bytes.
        let mut long = q[..12].to_vec();
        for _ in 0..5 {
            long.push(63);
            long.extend_from_slice(&[b'a'; 63]);
        }
        long.push(0);
        assert!(read_name(&long, 12, false).is_none());
        // A label containing a dot cannot masquerade as two labels.
        let mut dotted = q[..12].to_vec();
        dotted.extend_from_slice(b"\x08evil.org\x00\x00\x01\x00\x01");
        assert!(read_name(&dotted, 12, true).is_none());
        assert_eq!(decide(&dotted, &policy(&["*.org"])), Decision::Drop);
    }

    #[test]
    fn answer_parsing_ignores_other_records() {
        let q = query(1, "x.example.com", TYPE_A);
        let mut r = response(&q, None, &[[10, 0, 0, 1], [10, 0, 0, 2]]);
        // Append a TXT record and bump ANCOUNT.
        r.extend_from_slice(&[
            0xC0, 12, 0, 16, 0, 1, 0, 0, 0, 60, 0, 4, 3, b'a', b'b', b'c',
        ]);
        r[7] = 3;
        assert_eq!(
            answer_ipv4(&r).unwrap(),
            vec![Ipv4Addr::new(10, 0, 0, 1), Ipv4Addr::new(10, 0, 0, 2)]
        );
        r[7] = 4;
        assert!(answer_ipv4(&r).is_none(), "missing record is malformed");
    }

    #[test]
    fn decisions() {
        let p = policy(&["pypi.org"]);
        let q = query(0xBEEF, "example.com", TYPE_A);
        let Decision::Reply(reply) = decide(&q, &p) else {
            panic!()
        };
        assert_eq!(&reply[..2], &[0xBE, 0xEF]);
        assert_eq!(reply[3] & 0x0F, RCODE_REFUSED as u8);
        assert_ne!(reply[2] & 0x80, 0, "QR set");
        assert_ne!(reply[2] & 0x01, 0, "RD echoed");
        assert_eq!(&reply[4..12], &[0, 1, 0, 0, 0, 0, 0, 0]);
        assert_eq!(&reply[12..], &q[12..]);

        let q = query(2, "PyPI.org", TYPE_AAAA);
        let Decision::Reply(reply) = decide(&q, &p) else {
            panic!()
        };
        assert_eq!(reply[3] & 0x0F, 0);
        assert_eq!(&reply[6..8], &[0, 0]);
        assert_eq!(&reply[12..], &q[12..]);
        assert!(matches!(
            decide(&query(3, "pypi.org", TYPE_HTTPS), &p),
            Decision::Reply(_)
        ));

        let q = query(4, "pypi.org", TYPE_A);
        assert_eq!(
            decide(&q, &p),
            Decision::Forward {
                question_end: q.len()
            }
        );
        assert!(matches!(
            decide(&query(5, "pypi.org", 16), &p),
            Decision::Forward { .. }
        ));

        // Responses, truncated packets, multiple questions, garbage: dropped.
        assert_eq!(decide(&response(&q, None, &[]), &p), Decision::Drop);
        assert_eq!(decide(&q[..10], &p), Decision::Drop);
        assert_eq!(decide(&q[..q.len() - 1], &p), Decision::Drop);
        let mut two = q.clone();
        two[5] = 2;
        assert_eq!(decide(&two, &p), Decision::Drop);
        assert_eq!(decide(&[], &p), Decision::Drop);
        // Non-standard opcodes are refused even for allowed names.
        let mut notify = q.clone();
        notify[2] |= 0x20;
        let Decision::Reply(reply) = decide(&notify, &p) else {
            panic!()
        };
        assert_eq!(reply[3] & 0x0F, RCODE_REFUSED as u8);
    }

    #[test]
    fn response_matching() {
        let q = query(9, "pypi.org", TYPE_A);
        assert!(matches_query(&q, &response(&q, None, &[[1, 2, 3, 4]])));
        let other = query(10, "pypi.org", TYPE_A);
        assert!(!matches_query(&q, &response(&other, None, &[])));
        let other = query(9, "evil.org", TYPE_A);
        assert!(!matches_query(&q, &response(&other, None, &[])));
        assert!(!matches_query(&q, &q), "a query is not a response");
    }

    struct Upstream {
        addr: SocketAddr,
        hits: Arc<AtomicUsize>,
    }

    async fn fake_upstream(answers: bool) -> Upstream {
        let socket = UdpSocket::bind("127.0.0.1:0").await.unwrap();
        let addr = socket.local_addr().unwrap();
        let hits = Arc::new(AtomicUsize::new(0));
        let counter = hits.clone();
        tokio::spawn(async move {
            let mut buffer = [0u8; 512];
            while let Ok((n, peer)) = socket.recv_from(&mut buffer).await {
                counter.fetch_add(1, Ordering::SeqCst);
                if answers {
                    let reply = response(
                        &buffer[..n],
                        Some("cdn.example.net"),
                        &[[192, 0, 2, 7], [192, 0, 2, 8]],
                    );
                    let _ = socket.send_to(&reply, peer).await;
                }
            }
        });
        Upstream { addr, hits }
    }

    async fn ask(server: SocketAddr, packet: &[u8], wait: Duration) -> Option<Vec<u8>> {
        let client = UdpSocket::bind("127.0.0.1:0").await.unwrap();
        client.send_to(packet, server).await.unwrap();
        let mut buffer = [0u8; 1024];
        let (n, _) = tokio::time::timeout(wait, client.recv_from(&mut buffer))
            .await
            .ok()?
            .ok()?;
        Some(buffer[..n].to_vec())
    }

    #[tokio::test]
    async fn serve_end_to_end() {
        let dead = fake_upstream(false).await;
        let live = fake_upstream(true).await;
        let socket = UdpSocket::bind("127.0.0.1:0").await.unwrap();
        let server = socket.local_addr().unwrap();
        let admitted: Arc<Mutex<Vec<Ipv4Addr>>> = Arc::default();
        let record = admitted.clone();
        let admit: Arc<dyn Fn(Vec<Ipv4Addr>) -> BoxFuture<'static, ()> + Send + Sync> =
            Arc::new(move |addresses| {
                let record = record.clone();
                Box::pin(async move {
                    // Slow firewall update: the reply must still wait for it.
                    tokio::time::sleep(Duration::from_millis(200)).await;
                    record.lock().unwrap().extend(addresses);
                })
            });
        let task = tokio::spawn(serve(
            socket,
            vec![dead.addr, live.addr],
            policy(&["*.example.com"]),
            admit,
        ));

        let reply = ask(
            server,
            &query(11, "www.example.com", TYPE_A),
            Duration::from_secs(5),
        )
        .await
        .expect("allowed query answered");
        assert_eq!(answer_ipv4(&reply).unwrap().len(), 2);
        assert_eq!(
            *admitted.lock().unwrap(),
            vec![Ipv4Addr::new(192, 0, 2, 7), Ipv4Addr::new(192, 0, 2, 8)],
            "addresses admitted before the reply was sent"
        );
        assert_eq!(
            dead.hits.load(Ordering::SeqCst),
            1,
            "first upstream tried and timed out"
        );
        let live_hits = live.hits.load(Ordering::SeqCst);

        let reply = ask(
            server,
            &query(12, "evil.com", TYPE_A),
            Duration::from_secs(1),
        )
        .await
        .unwrap();
        assert_eq!(reply[3] & 0x0F, RCODE_REFUSED as u8);
        let reply = ask(
            server,
            &query(13, "www.example.com", TYPE_AAAA),
            Duration::from_secs(1),
        )
        .await
        .unwrap();
        assert_eq!((reply[3] & 0x0F, reply[7]), (0, 0));
        assert_eq!(
            live.hits.load(Ordering::SeqCst),
            live_hits,
            "refused/AAAA never forwarded"
        );
        assert!(
            ask(server, b"\x00\x01garbage", Duration::from_millis(300))
                .await
                .is_none()
        );
        task.abort();
    }

    #[tokio::test]
    async fn serve_servfail_when_upstreams_fail() {
        let dead = fake_upstream(false).await;
        let socket = UdpSocket::bind("127.0.0.1:0").await.unwrap();
        let server = socket.local_addr().unwrap();
        let admit: Arc<dyn Fn(Vec<Ipv4Addr>) -> BoxFuture<'static, ()> + Send + Sync> =
            Arc::new(|_| Box::pin(async {}));
        let task = tokio::spawn(serve(
            socket,
            vec![dead.addr],
            policy(&["example.com"]),
            admit,
        ));
        let q = query(14, "example.com", TYPE_A);
        let reply = ask(server, &q, Duration::from_secs(5)).await.unwrap();
        assert_eq!(reply[3] & 0x0F, RCODE_SERVFAIL as u8);
        assert_eq!(&reply[12..], &q[12..]);
        task.abort();
        let socket = UdpSocket::bind("127.0.0.1:0").await.unwrap();
        let admit: Arc<dyn Fn(Vec<Ipv4Addr>) -> BoxFuture<'static, ()> + Send + Sync> =
            Arc::new(|_| Box::pin(async {}));
        assert!(serve(socket, vec![], policy(&[]), admit).await.is_err());
    }
}
