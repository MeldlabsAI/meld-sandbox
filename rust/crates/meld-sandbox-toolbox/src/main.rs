use anyhow::Result;
use axum::{
    Json, Router,
    body::Body,
    extract::{
        OriginalUri, Path as AxumPath, Query, State, WebSocketUpgrade,
        ws::{Message, WebSocket},
    },
    http::{HeaderMap, Method, StatusCode, header},
    response::{IntoResponse, Response},
    routing::{get, post, put},
};
use clap::Parser;
use futures_util::{SinkExt, StreamExt};
use hyper::server::conn::http1;
use hyper_util::rt::TokioIo;
use hyper_util::service::TowerToHyperService;
use meld_sandbox_common::{ExecRequest, ExecResult};
use nix::sys::signal::{Signal, killpg};
use nix::unistd::{Pid, setpgid};
use serde::{Deserialize, Serialize};
use serde_json::json;
use std::{
    collections::HashMap,
    os::unix::fs::{MetadataExt, PermissionsExt},
    path::{Path, PathBuf},
    sync::{Arc, OnceLock},
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};
use tokio::{
    io::{AsyncReadExt, AsyncSeekExt, AsyncWriteExt},
    net::{TcpListener, TcpStream, UnixListener},
    process::Command,
    sync::RwLock,
};
use tokio_vsock::{VMADDR_CID_ANY, VsockAddr, VsockListener};
use uuid::Uuid;

mod system;

#[derive(Parser)]
struct Args {
    #[arg(long, default_value = "vsock")]
    listen: String,
    #[arg(long, default_value_t = 3001)]
    port: u32,
    #[arg(long, default_value = "/run/meld-sandbox/toolbox.sock")]
    socket: PathBuf,
    #[arg(long, default_value = "127.0.0.1:3001")]
    address: String,
}

#[derive(Clone)]
struct AppState {
    started: Instant,
    commands: Arc<RwLock<HashMap<String, CommandInfo>>>,
    client: reqwest::Client,
}
#[derive(Clone, Serialize, Deserialize)]
struct CommandInfo {
    id: String,
    command: String,
    pid: u32,
    status: String,
    exit_code: Option<i32>,
    started_at: f64,
    finished_at: Option<f64>,
    log_path: String,
}
#[derive(Deserialize)]
struct FileQuery {
    path: String,
    mode: Option<String>,
    #[serde(default)]
    recursive: bool,
}
#[derive(Deserialize)]
struct LogQuery {
    #[serde(default)]
    offset: u64,
    #[serde(default)]
    follow: bool,
}

/// Default identity for user processes, set by the guest init from the image config.
#[derive(Clone, Debug, Default, PartialEq)]
struct UserDefaults {
    uid: Option<u32>,
    gid: Option<u32>,
    cwd: String,
}
static DEFAULTS: OnceLock<UserDefaults> = OnceLock::new();

fn defaults_from(vars: &HashMap<String, String>) -> UserDefaults {
    let uid = vars.get("MELD_SANDBOX_UID").and_then(|x| x.parse().ok());
    let gid = vars
        .get("MELD_SANDBOX_GID")
        .and_then(|x| x.parse().ok())
        .or(uid);
    let cwd = vars
        .get("MELD_SANDBOX_WORKDIR")
        .filter(|x| !x.is_empty())
        .or_else(|| vars.get("HOME").filter(|x| !x.is_empty()))
        .cloned()
        .unwrap_or_else(|| "/root".into());
    UserDefaults {
        uid: uid.filter(|u| *u != 0),
        gid: if uid.unwrap_or(0) == 0 { None } else { gid },
        cwd,
    }
}
fn defaults() -> &'static UserDefaults {
    DEFAULTS.get_or_init(|| defaults_from(&std::env::vars().collect()))
}

/// Run user processes in their own process group and, when the image declares a
/// non-root USER, with that identity. The toolbox itself stays root to manage files.
fn prepare(cmd: &mut Command) {
    // Environment set after a template restore, below anything the request set explicitly.
    for (key, value) in system::overlay() {
        if !cmd.as_std().get_envs().any(|(k, _)| k == key.as_str()) {
            cmd.env(key, value);
        }
    }
    let d = defaults().clone();
    unsafe {
        cmd.pre_exec(move || {
            setpgid(Pid::from_raw(0), Pid::from_raw(0)).map_err(std::io::Error::other)?;
            if let (Some(uid), Some(gid)) = (d.uid, d.gid)
                && (libc::setgroups(0, std::ptr::null()) != 0
                    || libc::setgid(gid) != 0
                    || libc::setuid(uid) != 0)
            {
                return Err(std::io::Error::last_os_error());
            }
            Ok(())
        });
    }
}
#[derive(Deserialize)]
struct StartRequest {
    command: String,
    cwd: Option<String>,
    #[serde(default)]
    env: HashMap<String, String>,
}
#[derive(Deserialize)]
struct CodeRequest {
    code: String,
    #[serde(default = "python_lang")]
    language: String,
    #[serde(default)]
    argv: Vec<String>,
    cwd: Option<String>,
    #[serde(default)]
    env: HashMap<String, String>,
    timeout: Option<f64>,
}
fn python_lang() -> String {
    "python".into()
}
#[derive(Deserialize)]
struct MoveQuery {
    source: String,
    destination: String,
}

fn unix_time() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs_f64()
}
fn error(status: StatusCode, msg: impl ToString) -> Response {
    (status, Json(json!({"detail": msg.to_string()}))).into_response()
}

#[tokio::main]
async fn main() -> Result<()> {
    let args = Args::parse();
    let state = AppState {
        started: Instant::now(),
        commands: Default::default(),
        client: reqwest::Client::new(),
    };
    let app = Router::new()
        .route("/health", get(health))
        .route("/system/reconfigure", post(system::reconfigure))
        .route("/process/execute", post(execute))
        .route("/process/code_run", post(code_run))
        .route("/process/pty", get(pty_upgrade))
        .route("/process/tcp/{port}", get(tcp_upgrade))
        .route("/process/commands", post(start_command).get(list_commands))
        .route(
            "/process/commands/{id}",
            get(get_command).delete(kill_command),
        )
        .route("/process/commands/{id}/logs", get(command_logs))
        .route("/files", get(list_files).delete(delete_file))
        .route("/files/info", get(file_info))
        .route("/files/download", get(download))
        .route("/files/upload", put(upload))
        .route("/files/folder", post(create_folder))
        .route("/files/move", post(move_file))
        .route("/proxy/{port}/", axum::routing::any(proxy_root))
        .route("/proxy/{port}/{*path}", axum::routing::any(proxy))
        .with_state(state);
    match args.listen.as_str() {
        "unix" => serve_unix(&args.socket, app).await,
        "tcp" => {
            axum::serve(TcpListener::bind(&args.address).await?, app).await?;
            Ok(())
        }
        "vsock" => serve_vsock(args.port, app).await,
        other => anyhow::bail!("unknown listen mode {other}"),
    }
}

async fn serve_unix(path: &Path, app: Router) -> Result<()> {
    if path.exists() {
        std::fs::remove_file(path)?;
    }
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent)?;
    }
    let listener = UnixListener::bind(path)?;
    loop {
        let (stream, _) = listener.accept().await?;
        let service = TowerToHyperService::new(app.clone());
        tokio::spawn(async move {
            let _ = http1::Builder::new()
                .serve_connection(TokioIo::new(stream), service)
                .with_upgrades()
                .await;
        });
    }
}
async fn serve_vsock(port: u32, app: Router) -> Result<()> {
    let listener = VsockListener::bind(VsockAddr::new(VMADDR_CID_ANY, port))?;
    loop {
        let (stream, _) = listener.accept().await?;
        let service = TowerToHyperService::new(app.clone());
        tokio::spawn(async move {
            let _ = http1::Builder::new()
                .serve_connection(TokioIo::new(stream), service)
                .with_upgrades()
                .await;
        });
    }
}

async fn pty_upgrade(ws: WebSocketUpgrade) -> impl IntoResponse {
    ws.on_upgrade(pty_session)
}

/// Only guest loopback is reachable; callers cannot choose a remote host.
async fn tcp_upgrade(AxumPath(port): AxumPath<u16>, ws: WebSocketUpgrade) -> Response {
    if port == 0 {
        return error(StatusCode::BAD_REQUEST, "invalid TCP port");
    }
    let stream = match TcpStream::connect(("127.0.0.1", port)).await {
        Ok(stream) => stream,
        Err(e) => return error(StatusCode::BAD_GATEWAY, e),
    };
    ws.protocols(["binary"])
        .on_upgrade(move |socket| async move {
            let (mut reader, mut writer) = stream.into_split();
            let (mut sender, mut receiver) = socket.split();
            let mut buffer = vec![0; 65536];
            loop {
                tokio::select! {
                    chunk = reader.read(&mut buffer) => match chunk {
                        Ok(0) | Err(_) => break,
                        Ok(n) => {
                            if sender.send(Message::Binary(buffer[..n].to_vec().into())).await.is_err() { break; }
                        }
                    },
                    message = receiver.next() => match message {
                        Some(Ok(Message::Binary(data))) => {
                            if writer.write_all(&data).await.is_err() { break; }
                        },
                        Some(Ok(Message::Ping(_))) | Some(Ok(Message::Pong(_))) => {},
                        _ => break,
                    }
                }
            }
        })
        .into_response()
}

async fn pty_session(socket: WebSocket) {
    let shell = std::env::var("SHELL")
        .ok()
        .filter(|s| Path::new(s).exists())
        .or_else(|| {
            ["/bin/bash", "/bin/sh"]
                .into_iter()
                .find(|s| Path::new(s).exists())
                .map(str::to_string)
        })
        .unwrap_or_else(|| "/bin/sh".into());
    // script(1) provides a real pseudo-terminal. Minimal images may lack it; fall back
    // to an interactive shell on pipes so the session still works for line-oriented use.
    let has_script = find_in_path("script").is_some();
    let mut command = if has_script {
        let mut c = Command::new("script");
        c.args(["-qfec", &format!("{shell} -l"), "/dev/null"]);
        c
    } else {
        let mut c = Command::new(&shell);
        c.arg("-i");
        c
    };
    command.current_dir(&defaults().cwd);
    prepare(&mut command);
    let mut child = match command
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .kill_on_drop(true)
        .spawn()
    {
        Ok(child) => child,
        Err(error) => {
            let (mut sender, _) = socket.split();
            let _ = sender
                .send(Message::Text(
                    format!("failed to start PTY: {error}").into(),
                ))
                .await;
            return;
        }
    };
    let mut input = child.stdin.take().unwrap();
    let output = child.stdout.take().unwrap();
    let errors = child.stderr.take().unwrap();
    let (mut sender, mut receiver) = socket.split();
    if !has_script {
        let _ = sender
            .send(Message::Text(
                "meld-sandbox: script(1) is not installed; using a shell without a pseudo-terminal\r\n"
                    .into(),
            ))
            .await;
    }
    let output_task = tokio::spawn(async move {
        let mut out = tokio_util::io::ReaderStream::new(output);
        let mut err = tokio_util::io::ReaderStream::new(errors);
        let (mut out_open, mut err_open) = (true, true);
        while out_open || err_open {
            let chunk = tokio::select! {
                c = out.next(), if out_open => match c { Some(Ok(c)) => c, _ => { out_open = false; continue } },
                c = err.next(), if err_open => match c { Some(Ok(c)) => c, _ => { err_open = false; continue } },
            };
            if sender.send(Message::Binary(chunk)).await.is_err() {
                break;
            }
        }
        Result::<()>::Ok(())
    });
    while let Some(Ok(message)) = receiver.next().await {
        let bytes = match message {
            Message::Text(text) => text.as_bytes().to_vec(),
            Message::Binary(bytes) => bytes.to_vec(),
            Message::Close(_) => break,
            _ => continue,
        };
        if input.write_all(&bytes).await.is_err() {
            break;
        }
    }
    drop(input);
    let _ = child.kill().await;
    let _ = output_task.await;
}

async fn health(State(s): State<AppState>) -> Json<serde_json::Value> {
    Json(
        json!({"status":"ok", "uptime":s.started.elapsed().as_secs_f64(), "pid":std::process::id()}),
    )
}

fn find_in_path(name: &str) -> Option<PathBuf> {
    std::env::var_os("PATH").and_then(|p| {
        std::env::split_paths(&p)
            .map(|d| d.join(name))
            .find(|x| x.is_file())
    })
}
fn shell(req: &ExecRequest) -> Command {
    let mut cmd = Command::new("/bin/sh");
    cmd.args(["-c", &req.command]);
    cmd.current_dir(req.cwd.as_deref().unwrap_or(&defaults().cwd));
    cmd.envs(&req.env);
    prepare(&mut cmd);
    cmd
}
async fn execute(Json(req): Json<ExecRequest>) -> Response {
    let start = Instant::now();
    let child = match shell(&req)
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
    {
        Ok(c) => c,
        Err(e) => return error(StatusCode::BAD_REQUEST, e),
    };
    let pid = child.id().unwrap_or(0);
    let wait = child.wait_with_output();
    let output = if let Some(secs) = req.timeout {
        match tokio::time::timeout(Duration::from_secs_f64(secs), wait).await {
            Ok(r) => match r {
                Ok(o) => Some(o),
                Err(e) => return error(StatusCode::INTERNAL_SERVER_ERROR, e),
            },
            Err(_) => {
                let _ = killpg(Pid::from_raw(pid as i32), Signal::SIGKILL);
                None
            }
        }
    } else {
        match wait.await {
            Ok(o) => Some(o),
            Err(e) => return error(StatusCode::INTERNAL_SERVER_ERROR, e),
        }
    };
    let timed_out = output.is_none();
    let (code, stdout, stderr) = output
        .map(|o| {
            (
                o.status.code().unwrap_or(-1),
                String::from_utf8_lossy(&o.stdout).into_owned(),
                String::from_utf8_lossy(&o.stderr).into_owned(),
            )
        })
        .unwrap_or((-1, String::new(), String::new()));
    Json(ExecResult {
        exit_code: code,
        result: format!("{stdout}{stderr}"),
        stdout,
        stderr,
        timed_out,
        duration: start.elapsed().as_secs_f64(),
    })
    .into_response()
}

fn shq(s: &str) -> String {
    format!("'{}'", s.replace('\'', "'\\''"))
}
async fn code_run(Json(req): Json<CodeRequest>) -> Response {
    let (program, ext) = match req.language.as_str() {
        "python" => ("python3", "py"),
        "javascript" => ("node", "js"),
        "bash" => ("bash", "sh"),
        _ => return error(StatusCode::BAD_REQUEST, "unsupported language"),
    };
    let path = format!("/tmp/meld-sandbox-code-{}.{}", Uuid::new_v4().simple(), ext);
    if let Err(e) = tokio::fs::write(&path, req.code).await {
        return error(StatusCode::INTERNAL_SERVER_ERROR, e);
    }
    let command = std::iter::once(program.to_string())
        .chain(std::iter::once(shq(&path)))
        .chain(req.argv.iter().map(|x| shq(x)))
        .collect::<Vec<_>>()
        .join(" ");
    let result = execute(Json(ExecRequest {
        command,
        cwd: req.cwd,
        env: req.env,
        timeout: req.timeout,
    }))
    .await;
    let _ = tokio::fs::remove_file(path).await;
    result
}

async fn start_command(State(state): State<AppState>, Json(req): Json<StartRequest>) -> Response {
    let id = Uuid::new_v4().simple().to_string()[..12].to_string();
    let dir = PathBuf::from("/tmp/.meld-sandbox/commands");
    if let Err(e) = tokio::fs::create_dir_all(&dir).await {
        return error(StatusCode::INTERNAL_SERVER_ERROR, e);
    }
    let log = dir.join(format!("{id}.log"));
    let file = match std::fs::File::create(&log) {
        Ok(f) => f,
        Err(e) => return error(StatusCode::INTERNAL_SERVER_ERROR, e),
    };
    let mut cmd = Command::new("/bin/sh");
    cmd.args(["-c", &req.command])
        .current_dir(req.cwd.as_deref().unwrap_or(&defaults().cwd))
        .envs(&req.env)
        .stdout(file.try_clone().unwrap())
        .stderr(file);
    prepare(&mut cmd);
    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(e) => return error(StatusCode::BAD_REQUEST, e),
    };
    let pid = child.id().unwrap_or(0);
    let info = CommandInfo {
        id: id.clone(),
        command: req.command,
        pid,
        status: "running".into(),
        exit_code: None,
        started_at: unix_time(),
        finished_at: None,
        log_path: log.display().to_string(),
    };
    state
        .commands
        .write()
        .await
        .insert(id.clone(), info.clone());
    let commands = state.commands.clone();
    tokio::spawn(async move {
        let exit = child.wait().await.ok().and_then(|s| s.code()).unwrap_or(-1);
        if let Some(c) = commands.write().await.get_mut(&id) {
            c.status = "exited".into();
            c.exit_code = Some(exit);
            c.finished_at = Some(unix_time());
        }
    });
    Json(info).into_response()
}
async fn list_commands(State(s): State<AppState>) -> Json<Vec<CommandInfo>> {
    Json(s.commands.read().await.values().cloned().collect())
}
async fn get_command(State(s): State<AppState>, AxumPath(id): AxumPath<String>) -> Response {
    match s.commands.read().await.get(&id) {
        Some(c) => Json(c.clone()).into_response(),
        None => error(StatusCode::NOT_FOUND, "command not found"),
    }
}
async fn kill_command(State(s): State<AppState>, AxumPath(id): AxumPath<String>) -> Response {
    let map = s.commands.read().await;
    match map.get(&id) {
        Some(c) => {
            let _ = killpg(Pid::from_raw(c.pid as i32), Signal::SIGKILL);
            Json(c.clone()).into_response()
        }
        None => error(StatusCode::NOT_FOUND, "command not found"),
    }
}
async fn command_logs(
    State(s): State<AppState>,
    AxumPath(id): AxumPath<String>,
    Query(q): Query<LogQuery>,
) -> Response {
    let path = {
        let m = s.commands.read().await;
        match m.get(&id) {
            Some(c) => c.log_path.clone(),
            None => return error(StatusCode::NOT_FOUND, "command not found"),
        }
    };
    let mut file = match tokio::fs::File::open(&path).await {
        Ok(f) => f,
        Err(e) => return error(StatusCode::INTERNAL_SERVER_ERROR, e),
    };
    if let Err(e) = file.seek(std::io::SeekFrom::Start(q.offset)).await {
        return error(StatusCode::INTERNAL_SERVER_ERROR, e);
    }
    let text = [(header::CONTENT_TYPE, "text/plain")];
    if !q.follow {
        return (
            text,
            Body::from_stream(tokio_util::io::ReaderStream::new(file)),
        )
            .into_response();
    }
    // Stream until the command has exited and the log is drained.
    let commands = s.commands.clone();
    let stream = async_stream(file, move || {
        let commands = commands.clone();
        let id = id.clone();
        async move {
            commands
                .read()
                .await
                .get(&id)
                .is_none_or(|c| c.exit_code.is_some())
        }
    });
    (text, Body::from_stream(stream)).into_response()
}

/// Tail `file`, yielding new data until `done()` reports completion and EOF is reached.
fn async_stream<F, Fut>(
    file: tokio::fs::File,
    done: F,
) -> impl futures_util::Stream<Item = std::io::Result<bytes::Bytes>>
where
    F: Fn() -> Fut + Send + 'static,
    Fut: std::future::Future<Output = bool> + Send,
{
    futures_util::stream::unfold(
        (file, done, false),
        |(mut file, done, finished)| async move {
            if finished {
                return None;
            }
            let mut buf = vec![0u8; 64 * 1024];
            loop {
                match file.read(&mut buf).await {
                    Ok(0) => {
                        if done().await {
                            // Final drain after the writer finished.
                            return match file.read(&mut buf).await {
                                Ok(n) if n > 0 => {
                                    buf.truncate(n);
                                    Some((Ok(bytes::Bytes::from(buf)), (file, done, false)))
                                }
                                _ => None,
                            };
                        }
                        tokio::time::sleep(Duration::from_millis(100)).await;
                    }
                    Ok(n) => {
                        buf.truncate(n);
                        return Some((Ok(bytes::Bytes::from(buf)), (file, done, false)));
                    }
                    Err(e) => return Some((Err(e), (file, done, true))),
                }
            }
        },
    )
}

fn safe_path(s: &str) -> Result<PathBuf> {
    let p = if s.starts_with('/') {
        PathBuf::from(s)
    } else {
        PathBuf::from("/root").join(s)
    };
    if p.starts_with("/.meld-sandbox") || p.starts_with("/run/meld-sandbox") {
        anyhow::bail!("reserved path")
    };
    Ok(p)
}
#[derive(Serialize)]
struct FileInfo {
    name: String,
    path: String,
    size: u64,
    is_dir: bool,
    mode: String,
    mod_time: f64,
    is_symlink: bool,
}
fn info(p: &Path) -> Result<FileInfo> {
    let m = std::fs::symlink_metadata(p)?;
    Ok(FileInfo {
        name: p.file_name().unwrap_or_default().to_string_lossy().into(),
        path: p.display().to_string(),
        size: m.len(),
        is_dir: m.is_dir(),
        mode: format!("{:o}", m.permissions().mode() & 0o7777),
        mod_time: m.mtime() as f64,
        is_symlink: m.file_type().is_symlink(),
    })
}
async fn list_files(Query(q): Query<FileQuery>) -> Response {
    let p = match safe_path(&q.path) {
        Ok(p) => p,
        Err(e) => return error(StatusCode::FORBIDDEN, e),
    };
    let mut out = vec![];
    let rd = match std::fs::read_dir(p) {
        Ok(r) => r,
        Err(e) => return error(StatusCode::NOT_FOUND, e),
    };
    for e in rd.flatten() {
        if let Ok(i) = info(&e.path()) {
            out.push(i)
        }
    }
    out.sort_by(|a, b| a.name.cmp(&b.name));
    Json(out).into_response()
}
async fn file_info(Query(q): Query<FileQuery>) -> Response {
    match safe_path(&q.path).and_then(|p| info(&p)) {
        Ok(i) => Json(i).into_response(),
        Err(e) => error(StatusCode::NOT_FOUND, e),
    }
}
async fn download(Query(q): Query<FileQuery>) -> Response {
    let p = match safe_path(&q.path) {
        Ok(p) => p,
        Err(e) => return error(StatusCode::FORBIDDEN, e),
    };
    match tokio::fs::File::open(&p).await {
        Ok(f) => {
            let len = f.metadata().await.map(|m| m.len()).ok();
            let mut response = (
                [(header::CONTENT_TYPE, "application/octet-stream")],
                Body::from_stream(tokio_util::io::ReaderStream::with_capacity(f, 256 * 1024)),
            )
                .into_response();
            if let Some(len) = len {
                response
                    .headers_mut()
                    .insert(header::CONTENT_LENGTH, len.into());
            }
            response
        }
        Err(e) => error(StatusCode::NOT_FOUND, e),
    }
}
async fn upload(Query(q): Query<FileQuery>, body: Body) -> Response {
    let p = match safe_path(&q.path) {
        Ok(p) => p,
        Err(e) => return error(StatusCode::FORBIDDEN, e),
    };
    if let Some(parent) = p.parent()
        && let Err(e) = tokio::fs::create_dir_all(parent).await
    {
        return error(StatusCode::INTERNAL_SERVER_ERROR, e);
    }
    let tmp = p.with_extension(format!("upload-{}", Uuid::new_v4().simple()));
    if let Err(e) = write_body(&tmp, body).await {
        let _ = tokio::fs::remove_file(&tmp).await;
        return error(StatusCode::INSUFFICIENT_STORAGE, e);
    };
    if let Some(m) = q.mode.and_then(|x| u32::from_str_radix(&x, 8).ok()) {
        let _ = std::fs::set_permissions(&tmp, std::fs::Permissions::from_mode(m));
    }
    if let Err(e) = tokio::fs::rename(tmp, &p).await {
        return error(StatusCode::INTERNAL_SERVER_ERROR, e);
    };
    match info(&p) {
        Ok(i) => Json(i).into_response(),
        Err(e) => error(StatusCode::INTERNAL_SERVER_ERROR, e),
    }
}
async fn write_body(path: &Path, body: Body) -> Result<()> {
    let mut file = tokio::fs::File::create(path).await?;
    let mut stream = body.into_data_stream();
    while let Some(chunk) = stream.next().await {
        file.write_all(&chunk?).await?;
    }
    file.flush().await?;
    Ok(())
}
async fn create_folder(Query(q): Query<FileQuery>) -> Response {
    let p = match safe_path(&q.path) {
        Ok(p) => p,
        Err(e) => return error(StatusCode::FORBIDDEN, e),
    };
    if let Err(e) = tokio::fs::create_dir_all(&p).await {
        return error(StatusCode::INTERNAL_SERVER_ERROR, e);
    };
    match info(&p) {
        Ok(i) => Json(i).into_response(),
        Err(e) => error(StatusCode::INTERNAL_SERVER_ERROR, e),
    }
}
async fn delete_file(Query(q): Query<FileQuery>) -> Response {
    let p = match safe_path(&q.path) {
        Ok(p) => p,
        Err(e) => return error(StatusCode::FORBIDDEN, e),
    };
    let r = if p.is_dir() {
        if q.recursive {
            tokio::fs::remove_dir_all(&p).await
        } else {
            tokio::fs::remove_dir(&p).await
        }
    } else {
        tokio::fs::remove_file(&p).await
    };
    match r {
        Ok(_) => Json(json!({"deleted":p})).into_response(),
        Err(e) => error(StatusCode::BAD_REQUEST, e),
    }
}
async fn move_file(Query(q): Query<MoveQuery>) -> Response {
    let src = match safe_path(&q.source) {
        Ok(p) => p,
        Err(e) => return error(StatusCode::FORBIDDEN, e),
    };
    let dst = match safe_path(&q.destination) {
        Ok(p) => p,
        Err(e) => return error(StatusCode::FORBIDDEN, e),
    };
    if let Some(p) = dst.parent()
        && let Err(e) = tokio::fs::create_dir_all(p).await
    {
        return error(StatusCode::INTERNAL_SERVER_ERROR, e);
    }
    match tokio::fs::rename(src, &dst).await {
        Ok(_) => match info(&dst) {
            Ok(i) => Json(i).into_response(),
            Err(e) => error(StatusCode::INTERNAL_SERVER_ERROR, e),
        },
        Err(e) => error(StatusCode::BAD_REQUEST, e),
    }
}
async fn proxy_root(
    state: State<AppState>,
    AxumPath(port): AxumPath<u16>,
    uri: OriginalUri,
    method: Method,
    headers: HeaderMap,
    body: Body,
) -> Response {
    proxy(
        state,
        AxumPath((port, String::new())),
        uri,
        method,
        headers,
        body,
    )
    .await
}

async fn proxy(
    State(s): State<AppState>,
    AxumPath((port, path)): AxumPath<(u16, String)>,
    OriginalUri(uri): OriginalUri,
    method: Method,
    headers: HeaderMap,
    body: Body,
) -> Response {
    let query = uri.query().map(|q| format!("?{q}")).unwrap_or_default();
    let mut request = s
        .client
        .request(method, format!("http://127.0.0.1:{port}/{path}{query}"));
    for (k, v) in headers.iter() {
        if !matches!(
            k.as_str(),
            "host" | "connection" | "transfer-encoding" | "upgrade"
        ) {
            request = request.header(k, v)
        }
    }
    let data = reqwest::Body::wrap_stream(body.into_data_stream());
    let upstream = match request.body(data).send().await {
        Ok(r) => r,
        Err(e) => return error(StatusCode::BAD_GATEWAY, e),
    };
    let status = upstream.status();
    let hs = upstream.headers().clone();
    let mut response = Response::builder().status(status);
    for (k, v) in hs.iter() {
        if k.as_str() != "transfer-encoding"
            && k.as_str() != "connection"
            && k.as_str() != "content-length"
            && k.as_str() != "content-encoding"
        {
            response = response.header(k, v)
        }
    }
    response
        .body(Body::from_stream(upstream.bytes_stream()))
        .unwrap()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn root_preview_preserves_post_content_length() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = tokio::spawn(async move {
            let (mut socket, _) = listener.accept().await.unwrap();
            let mut received = Vec::new();
            let header_end = loop {
                let mut buffer = [0; 1024];
                let n = socket.read(&mut buffer).await.unwrap();
                assert!(n > 0);
                received.extend_from_slice(&buffer[..n]);
                if let Some(position) = received.windows(4).position(|x| x == b"\r\n\r\n") {
                    break position + 4;
                }
            };
            let headers = String::from_utf8_lossy(&received[..header_end]).to_lowercase();
            assert!(headers.starts_with("post / http/1.1"));
            assert!(headers.contains("content-length: 4"));
            assert!(!headers.contains("transfer-encoding"));
            while received.len() < header_end + 4 {
                let mut buffer = [0; 1024];
                let n = socket.read(&mut buffer).await.unwrap();
                assert!(n > 0);
                received.extend_from_slice(&buffer[..n]);
            }
            assert_eq!(&received[header_end..], b"ping");
            socket
                .write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\nConnection: close\r\n\r\npong")
                .await
                .unwrap();
        });
        let state = AppState {
            started: Instant::now(),
            commands: Default::default(),
            client: reqwest::Client::new(),
        };
        let headers = HeaderMap::from_iter([(header::CONTENT_LENGTH, "4".parse().unwrap())]);
        let response = proxy_root(
            State(state),
            AxumPath(port),
            OriginalUri(format!("/proxy/{port}/").parse().unwrap()),
            Method::POST,
            headers,
            Body::from("ping"),
        )
        .await;
        assert_eq!(response.status(), StatusCode::OK);
        let body = http_body_util::BodyExt::collect(response.into_body())
            .await
            .unwrap()
            .to_bytes();
        assert_eq!(body, "pong");
        server.await.unwrap();
    }

    #[test]
    fn defaults_follow_image_user_and_workdir() {
        let vars = |pairs: &[(&str, &str)]| {
            pairs
                .iter()
                .map(|(k, v)| (k.to_string(), v.to_string()))
                .collect::<HashMap<_, _>>()
        };
        assert_eq!(
            defaults_from(&vars(&[])),
            UserDefaults {
                uid: None,
                gid: None,
                cwd: "/root".into()
            }
        );
        let d = defaults_from(&vars(&[
            ("MELD_SANDBOX_UID", "1000"),
            ("MELD_SANDBOX_WORKDIR", "/app"),
            ("HOME", "/home/app"),
        ]));
        assert_eq!(
            (d.uid, d.gid, d.cwd.as_str()),
            (Some(1000), Some(1000), "/app")
        );
        let root = defaults_from(&vars(&[("MELD_SANDBOX_UID", "0"), ("HOME", "/root")]));
        assert_eq!((root.uid, root.gid), (None, None));
    }

    #[test]
    fn reserved_paths_are_rejected() {
        assert!(safe_path("/.meld-sandbox/bin/x").is_err());
        assert!(safe_path("/run/meld-sandbox/toolbox.sock").is_err());
        assert_eq!(safe_path("a/b").unwrap(), PathBuf::from("/root/a/b"));
    }
}
