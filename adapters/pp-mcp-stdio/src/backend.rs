use crate::config::Config;
use crate::wire::{normalize_single_line_json, read_jsonrpc_message, ClientStdout};
use serde_json::{json, Value};
use std::io::{self, BufReader, BufWriter, Write};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicI32, AtomicU64, Ordering};
use std::sync::Arc;
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

const INTERNAL_INIT_ID: &str = "__pp_proxy_internal_init__";

#[cfg(unix)]
extern "C" {
    fn kill(pid: i32, sig: i32) -> i32;
}

#[cfg(unix)]
pub fn send_unix_signal(pid: i32, sig: i32) {
    if pid > 1 {
        unsafe {
            let _ = kill(pid, sig);
        }
    }
}

#[cfg(not(unix))]
pub fn send_unix_signal(_pid: i32, _sig: i32) {}

pub struct StatefulBackend {
    child: Child,
    stdin: Option<BufWriter<ChildStdin>>,
    pump_thread: Option<JoinHandle<()>>,
    child_pid_slot: Arc<AtomicI32>,
}

impl StatefulBackend {
    pub fn spawn(
        cfg: &Config,
        perform_silent_handshake: bool,
        saved_init_params: Option<&Value>,
        client_out: ClientStdout,
        last_activity: Arc<AtomicU64>,
        start_instant: Instant,
        child_pid_slot: Arc<AtomicI32>,
    ) -> Result<Self, String> {
        let mut cmd = Command::new(&cfg.python_bin);
        cmd.arg("-m")
            .arg("phone_pilot.mcp.server")
            .env("PYTHONUNBUFFERED", "1")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::inherit());

        if let Some(ref pp) = cfg.pythonpath {
            cmd.env("PYTHONPATH", pp);
        }
        if let Some(ref root) = cfg.repo_root {
            if cmd.get_current_dir().is_none() {
                let _ = root;
            }
        }

        let mut child = cmd.spawn().map_err(|e| {
            format!(
                "Failed to spawn Python MCP backend ({} -m phone_pilot.mcp.server): {}",
                cfg.python_bin, e
            )
        })?;

        let pid = child.id() as i32;
        child_pid_slot.store(pid, Ordering::SeqCst);

        let child_stdin = child
            .stdin
            .take()
            .ok_or_else(|| "Failed to capture Python backend stdin".to_string())?;
        let child_stdout = child
            .stdout
            .take()
            .ok_or_else(|| "Failed to capture Python backend stdout".to_string())?;

        let mut stdin_writer = BufWriter::with_capacity(64 * 1024, child_stdin);
        let mut stdout_reader = BufReader::with_capacity(64 * 1024, child_stdout);

        if perform_silent_handshake {
            let default_params = json!({
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": { "name": "pp-mcp-stdio", "version": env!("CARGO_PKG_VERSION") }
            });
            let init_req = json!({
                "jsonrpc": "2.0",
                "id": INTERNAL_INIT_ID,
                "method": "initialize",
                "params": saved_init_params.unwrap_or(&default_params)
            });

            if let Err(e) = write_backend_line(&mut stdin_writer, &init_req) {
                let _ = child.kill();
                let _ = child.wait();
                child_pid_slot.store(0, Ordering::SeqCst);
                return Err(format!("Failed writing initialize to Python backend: {}", e));
            }

            // Wait for matching __pp_proxy_internal_init__ reply before starting pump thread
            loop {
                let Some((msg_bytes, _)) = read_jsonrpc_message(&mut stdout_reader) else {
                    let _ = child.kill();
                    let _ = child.wait();
                    child_pid_slot.store(0, Ordering::SeqCst);
                    return Err(
                        "Python MCP backend closed stdout before completing initialize handshake"
                            .to_string(),
                    );
                };
                if let Ok(parsed) = serde_json::from_slice::<Value>(&msg_bytes) {
                    if parsed.get("id").and_then(|v| v.as_str()) == Some(INTERNAL_INIT_ID) {
                        if let Some(err_obj) = parsed.get("error") {
                            let _ = child.kill();
                            let _ = child.wait();
                            child_pid_slot.store(0, Ordering::SeqCst);
                            return Err(format!(
                                "Python MCP backend rejected initialize: {}",
                                err_obj
                            ));
                        }
                        break;
                    }
                }
                // Forward any early server notification emitted during startup
                let _ = client_out.write_raw(&msg_bytes);
            }

            let initialized_notif = json!({
                "jsonrpc": "2.0",
                "method": "notifications/initialized"
            });
            if let Err(e) = write_backend_line(&mut stdin_writer, &initialized_notif) {
                let _ = child.kill();
                let _ = child.wait();
                child_pid_slot.store(0, Ordering::SeqCst);
                return Err(format!(
                    "Failed writing notifications/initialized to Python backend: {}",
                    e
                ));
            }
        }

        let pump_out = client_out;
        let pump_act = Arc::clone(&last_activity);
        let pump_handle = thread::Builder::new()
            .name("pp-backend-out".to_string())
            .spawn(move || {
                while let Some((msg_bytes, _)) = read_jsonrpc_message(&mut stdout_reader) {
                    pump_act.store(start_instant.elapsed().as_secs(), Ordering::Relaxed);
                    if pump_out.write_raw(&msg_bytes).is_err() {
                        break;
                    }
                }
            })
            .map_err(|e| format!("Failed spawning backend stdout pump thread: {}", e))?;

        Ok(Self {
            child,
            stdin: Some(stdin_writer),
            pump_thread: Some(pump_handle),
            child_pid_slot,
        })
    }

    pub fn forward_raw(&mut self, raw_msg: &[u8]) -> io::Result<()> {
        let Some(ref mut writer) = self.stdin else {
            return Err(io::Error::new(
                io::ErrorKind::BrokenPipe,
                "Python backend stdin closed",
            ));
        };
        let line = normalize_single_line_json(raw_msg).ok_or_else(|| {
            io::Error::new(io::ErrorKind::InvalidData, "Invalid JSON-RPC payload")
        })?;
        writer.write_all(&line)?;
        writer.write_all(b"\n")?;
        writer.flush()
    }

    pub fn shutdown(mut self, grace_ms: u64) {
        self.teardown_inner(grace_ms);
    }

    fn teardown_inner(&mut self, grace_ms: u64) {
        // 1. Close child stdin so Python server exits mcp.run() and runs _teardown_all_mcp_resources()
        drop(self.stdin.take());

        let deadline = Instant::now() + Duration::from_millis(grace_ms);
        let mut exited = false;
        while Instant::now() < deadline {
            match self.child.try_wait() {
                Ok(Some(_)) => {
                    exited = true;
                    break;
                }
                Ok(None) => thread::sleep(Duration::from_millis(25)),
                Err(_) => break,
            }
        }

        if !exited {
            let pid = self.child.id() as i32;
            // SIGTERM = 15 on Unix
            send_unix_signal(pid, 15);
            let term_deadline = Instant::now() + Duration::from_millis(1000);
            while Instant::now() < term_deadline {
                if let Ok(Some(_)) = self.child.try_wait() {
                    exited = true;
                    break;
                }
                thread::sleep(Duration::from_millis(25));
            }
        }

        if !exited {
            let _ = self.child.kill();
        }
        let _ = self.child.wait();
        self.child_pid_slot.store(0, Ordering::SeqCst);

        if let Some(handle) = self.pump_thread.take() {
            let _ = handle.join();
        }
    }
}

impl Drop for StatefulBackend {
    fn drop(&mut self) {
        if self.stdin.is_some() || self.pump_thread.is_some() {
            self.teardown_inner(1500);
        }
    }
}

fn write_backend_line<W: Write>(writer: &mut W, val: &Value) -> io::Result<()> {
    let bytes =
        serde_json::to_vec(val).map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?;
    writer.write_all(&bytes)?;
    writer.write_all(b"\n")?;
    writer.flush()
}
