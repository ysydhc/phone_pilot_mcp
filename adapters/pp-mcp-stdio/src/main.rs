mod backend;
mod config;
mod schemas;
mod wire;

use backend::{send_unix_signal, StatefulBackend};
use config::Config;
use schemas::{build_initialize_result, core_tools_list_result};
use serde_json::{json, Value};
use std::env;
use std::io::{self, BufReader};
use std::process::Command;
use std::sync::atomic::{AtomicI32, AtomicU64, Ordering};
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant};
use wire::{read_jsonrpc_message, ClientStdout};

#[cfg(unix)]
extern "C" {
    fn getppid() -> i32;
}

#[cfg(unix)]
fn current_ppid() -> i32 {
    unsafe { getppid() }
}

#[cfg(not(unix))]
fn current_ppid() -> i32 {
    0
}

fn print_help() {
    println!("pp-mcp-stdio {}", env!("CARGO_PKG_VERSION"));
    println!("Ultra-lightweight lazy-spawn stateful MCP stdio proxy for phone-pilot.");
    println!();
    println!("Environment variables:");
    println!("  PP_PYTHON                  Explicit Python interpreter path");
    println!("  PP_REPO_ROOT               Explicit phone_pilot repository root");
    println!("  PP_USE_PYTHON_MCP=1        Bypass Rust proxy and exec Python server directly");
    println!("  PHONE_PILOT_LOAD_ALL_TOOLS=1  Spawn Python backend immediately for full 67+ tool list");
    println!("  PP_IDLE_TIMEOUT_SEC        Optional idle auto-exit timeout in seconds (default: 0)");
    println!("  PP_SHUTDOWN_GRACE_MS       Grace window on stdin EOF before SIGTERM (default: 4000)");
}

fn exec_python_directly(cfg: &Config, extra_args: &[String]) -> ! {
    let mut cmd = Command::new(&cfg.python_bin);
    cmd.arg("-m").arg("phone_pilot.mcp.server").args(extra_args);
    cmd.env("PYTHONUNBUFFERED", "1");
    if let Some(ref pp) = cfg.pythonpath {
        cmd.env("PYTHONPATH", pp);
    }
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        let err = cmd.exec();
        eprintln!(
            "pp-mcp-stdio: failed to exec {} -m phone_pilot.mcp.server: {}",
            cfg.python_bin, err
        );
        std::process::exit(1);
    }
    #[cfg(not(unix))]
    {
        let status = cmd.status().map(|s| s.code().unwrap_or(1)).unwrap_or(1);
        std::process::exit(status);
    }
}

fn main() {
    let cli_args: Vec<String> = env::args().skip(1).collect();
    if cli_args.iter().any(|a| a == "--version" || a == "-V") {
        println!("pp-mcp-stdio {}", env!("CARGO_PKG_VERSION"));
        return;
    }
    if cli_args.iter().any(|a| a == "--help" || a == "-h") {
        print_help();
        return;
    }

    let cfg = Config::load();
    if cfg.force_python_mcp {
        exec_python_directly(&cfg, &cli_args);
    }

    let start_instant = Instant::now();
    let last_activity = Arc::new(AtomicU64::new(0));
    let child_pid_slot = Arc::new(AtomicI32::new(0));

    spawn_lifecycle_guard(
        cfg.idle_timeout_sec,
        cfg.watchdog_interval_sec,
        start_instant,
        Arc::clone(&last_activity),
        Arc::clone(&child_pid_slot),
    );

    let client_out = ClientStdout::new();
    let core_tools_cached = core_tools_list_result();

    let mut backend: Option<StatefulBackend> = None;
    let mut saved_init_params: Option<Value> = None;

    if cfg.eager_backend {
        match StatefulBackend::spawn(
            &cfg,
            false,
            None,
            client_out.clone(),
            Arc::clone(&last_activity),
            start_instant,
            Arc::clone(&child_pid_slot),
        ) {
            Ok(b) => backend = Some(b),
            Err(err) => {
                eprintln!("pp-mcp-stdio: eager backend spawn error: {}", err);
                std::process::exit(1);
            }
        }
    }

    let stdin = io::stdin();
    let mut reader = BufReader::with_capacity(64 * 1024, stdin.lock());

    while let Some((raw_msg, framing)) = read_jsonrpc_message(&mut reader) {
        last_activity.store(start_instant.elapsed().as_secs(), Ordering::Relaxed);
        client_out.set_framing(framing);

        // Once the stateful Python backend is live, forward EVERY client message verbatim!
        if let Some(ref mut b) = backend {
            if b.forward_raw(&raw_msg).is_err() {
                break;
            }
            continue;
        }

        let parsed: Value = match serde_json::from_slice(&raw_msg) {
            Ok(v) => v,
            Err(e) => {
                let err = json!({
                    "jsonrpc": "2.0",
                    "id": null,
                    "error": { "code": -32700, "message": format!("Parse error: {}", e) }
                });
                if client_out.write_value(&err).is_err() {
                    break;
                }
                continue;
            }
        };

        let method = parsed.get("method").and_then(|v| v.as_str()).unwrap_or("");
        let params = parsed.get("params");

        // JSON-RPC notifications have no "id"
        let Some(req_id) = parsed.get("id").cloned() else {
            continue;
        };

        if method == "tools/call" {
            match StatefulBackend::spawn(
                &cfg,
                true,
                saved_init_params.as_ref(),
                client_out.clone(),
                Arc::clone(&last_activity),
                start_instant,
                Arc::clone(&child_pid_slot),
            ) {
                Ok(mut spawned) => {
                    if let Err(err) = spawned.forward_raw(&raw_msg) {
                        let resp = tool_call_error(
                            req_id,
                            &format!("Failed forwarding tools/call to Python backend: {}", err),
                        );
                        let _ = client_out.write_value(&resp);
                        spawned.shutdown(cfg.shutdown_grace_ms);
                        break;
                    }
                    backend = Some(spawned);
                }
                Err(err) => {
                    let resp = tool_call_error(req_id, &err);
                    if client_out.write_value(&resp).is_err() {
                        break;
                    }
                }
            }
            continue;
        }

        let response = match method {
            "initialize" => {
                if let Some(p) = params {
                    saved_init_params = Some(p.clone());
                }
                let proto = params
                    .and_then(|p| p.get("protocolVersion"))
                    .and_then(|v| v.as_str())
                    .unwrap_or("2024-11-05");
                json!({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": build_initialize_result(proto)
                })
            }
            "ping" => json!({ "jsonrpc": "2.0", "id": req_id, "result": {} }),
            "tools/list" => json!({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": core_tools_cached
            }),
            "resources/list" => {
                json!({ "jsonrpc": "2.0", "id": req_id, "result": { "resources": [] } })
            }
            "resources/templates/list" => {
                json!({ "jsonrpc": "2.0", "id": req_id, "result": { "resourceTemplates": [] } })
            }
            "prompts/list" => {
                json!({ "jsonrpc": "2.0", "id": req_id, "result": { "prompts": [] } })
            }
            _ => json!({
                "jsonrpc": "2.0",
                "id": req_id,
                "error": { "code": -32601, "message": format!("Method not found: {}", method) }
            }),
        };

        if client_out.write_value(&response).is_err() {
            break;
        }
    }

    if let Some(b) = backend.take() {
        b.shutdown(cfg.shutdown_grace_ms);
    }
}

fn tool_call_error(req_id: Value, msg: &str) -> Value {
    json!({
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {
            "content": [{ "type": "text", "text": msg }],
            "isError": true
        }
    })
}

fn reap_child_if_any(child_pid_slot: &AtomicI32) {
    let pid = child_pid_slot.swap(0, Ordering::SeqCst);
    if pid > 1 {
        // Give Python backend a brief window on SIGTERM to run _teardown_all_mcp_resources()
        send_unix_signal(pid, 15);
        thread::sleep(Duration::from_millis(400));
        send_unix_signal(pid, 9);
    }
}

fn spawn_lifecycle_guard(
    idle_timeout_sec: u64,
    interval_sec: u64,
    start: Instant,
    last_activity: Arc<AtomicU64>,
    child_pid_slot: Arc<AtomicI32>,
) {
    let initial_ppid = current_ppid();
    thread::Builder::new()
        .name("pp-mcp-guard".to_string())
        .spawn(move || loop {
            thread::sleep(Duration::from_secs(interval_sec));
            let cur_ppid = current_ppid();
            if initial_ppid > 0 && (cur_ppid == 1 || cur_ppid != initial_ppid) {
                reap_child_if_any(&child_pid_slot);
                std::process::exit(0);
            }
            if idle_timeout_sec > 0 {
                let now_s = start.elapsed().as_secs();
                let last_s = last_activity.load(Ordering::Relaxed);
                if now_s.saturating_sub(last_s) >= idle_timeout_sec {
                    reap_child_if_any(&child_pid_slot);
                    std::process::exit(0);
                }
            }
        })
        .ok();
}
