use std::env;
use std::path::{Path, PathBuf};

#[derive(Debug, Clone)]
pub struct Config {
    pub python_bin: String,
    pub repo_root: Option<PathBuf>,
    pub pythonpath: Option<String>,
    pub force_python_mcp: bool,
    pub eager_backend: bool,
    pub idle_timeout_sec: u64,
    pub watchdog_interval_sec: u64,
    pub shutdown_grace_ms: u64,
}

impl Config {
    pub fn load() -> Self {
        let force_python_mcp = env_flag("PP_USE_PYTHON_MCP");
        let eager_backend = env_flag("PHONE_PILOT_LOAD_ALL_TOOLS");
        let idle_timeout_sec = env::var("PP_IDLE_TIMEOUT_SEC")
            .ok()
            .and_then(|v| v.trim().parse::<u64>().ok())
            .unwrap_or(0);
        let watchdog_interval_sec = env::var("PP_WATCHDOG_INTERVAL_SEC")
            .ok()
            .and_then(|v| v.trim().parse::<u64>().ok())
            .filter(|&v| v >= 1)
            .unwrap_or(2);
        let shutdown_grace_ms = env::var("PP_SHUTDOWN_GRACE_MS")
            .ok()
            .and_then(|v| v.trim().parse::<u64>().ok())
            .unwrap_or(4000);

        let repo_root = discover_repo_root();
        let cwd = env::current_dir().ok();
        let home = env::var("HOME").ok().map(PathBuf::from);
        let pp_python = env::var("PP_PYTHON").ok();
        let path_var = env::var("PATH").ok();

        let python_bin = resolve_python_bin(
            pp_python.as_deref(),
            repo_root.as_deref(),
            cwd.as_deref(),
            home.as_deref(),
            path_var.as_deref(),
        );

        let existing_py_path = env::var("PYTHONPATH").ok();
        let pythonpath = build_pythonpath(existing_py_path.as_deref(), repo_root.as_deref());

        Self {
            python_bin,
            repo_root,
            pythonpath,
            force_python_mcp,
            eager_backend,
            idle_timeout_sec,
            watchdog_interval_sec,
            shutdown_grace_ms,
        }
    }
}

pub fn env_flag(name: &str) -> bool {
    match env::var(name) {
        Ok(val) => matches!(
            val.trim().to_ascii_lowercase().as_str(),
            "1" | "true" | "yes"
        ),
        Err(_) => false,
    }
}

fn is_valid_repo_root(dir: &Path) -> bool {
    dir.join("phone_pilot").join("mcp").join("server.py").is_file()
}

fn find_ancestor_repo(start: &Path) -> Option<PathBuf> {
    let mut cur = Some(start);
    while let Some(dir) = cur {
        if is_valid_repo_root(dir) {
            return Some(dir.to_path_buf());
        }
        cur = dir.parent();
    }
    None
}

fn discover_repo_root() -> Option<PathBuf> {
    for key in ["PP_REPO_ROOT", "PHONE_PILOT_PROJECT_ROOT"] {
        if let Ok(raw) = env::var(key) {
            let trimmed = raw.trim();
            if !trimmed.is_empty() {
                let candidate = PathBuf::from(trimmed);
                if is_valid_repo_root(&candidate) {
                    return Some(candidate);
                }
            }
        }
    }
    if let Ok(exe) = env::current_exe() {
        if let Some(parent) = exe.parent() {
            if let Some(found) = find_ancestor_repo(parent) {
                return Some(found);
            }
        }
        if let Ok(canon) = exe.canonicalize() {
            if let Some(parent) = canon.parent() {
                if let Some(found) = find_ancestor_repo(parent) {
                    return Some(found);
                }
            }
        }
    }
    if let Ok(cwd) = env::current_dir() {
        if let Some(found) = find_ancestor_repo(&cwd) {
            return Some(found);
        }
    }
    None
}

fn is_executable_file(path: &Path) -> bool {
    if !path.is_file() {
        return false;
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        if let Ok(meta) = path.metadata() {
            return (meta.permissions().mode() & 0o111) != 0;
        }
        false
    }
    #[cfg(not(unix))]
    {
        true
    }
}

pub fn resolve_python_bin(
    pp_python: Option<&str>,
    repo_root: Option<&Path>,
    cwd: Option<&Path>,
    home: Option<&Path>,
    path_env: Option<&str>,
) -> String {
    // 1. Explicit PP_PYTHON override
    if let Some(explicit) = pp_python.map(str::trim).filter(|s| !s.is_empty()) {
        return explicit.to_string();
    }
    // 2. <repo_root>/.venv/bin/python or <cwd>/.venv/bin/python
    if let Some(root) = repo_root {
        let cand = root.join(".venv").join("bin").join("python");
        if is_executable_file(&cand) {
            return cand.to_string_lossy().into_owned();
        }
    }
    if let Some(dir) = cwd {
        let cand = dir.join(".venv").join("bin").join("python");
        if is_executable_file(&cand) {
            return cand.to_string_lossy().into_owned();
        }
    }
    // 3. ~/.openharness-venv/bin/python
    if let Some(h) = home {
        let cand = h.join(".openharness-venv").join("bin").join("python");
        if is_executable_file(&cand) {
            return cand.to_string_lossy().into_owned();
        }
    }
    // 4. python3 on PATH
    if let Some(paths) = path_env {
        for entry in env::split_paths(paths) {
            let cand = entry.join("python3");
            if is_executable_file(&cand) {
                return cand.to_string_lossy().into_owned();
            }
        }
    }
    "python3".to_string()
}

pub fn build_pythonpath(existing: Option<&str>, repo_root: Option<&Path>) -> Option<String> {
    let existing_clean = existing.map(str::trim).filter(|s| !s.is_empty());
    match (existing_clean, repo_root) {
        (Some(ex), Some(root)) => {
            let root_str = root.to_string_lossy();
            let already_present = env::split_paths(ex).any(|p| p == root);
            if already_present {
                Some(ex.to_string())
            } else {
                let sep = if cfg!(windows) { ";" } else { ":" };
                Some(format!("{}{}{}", ex, sep, root_str))
            }
        }
        (Some(ex), None) => Some(ex.to_string()),
        (None, Some(root)) => Some(root.to_string_lossy().into_owned()),
        (None, None) => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    #[cfg(unix)]
    use std::os::unix::fs::PermissionsExt;

    fn make_exec(p: &Path) {
        if let Some(parent) = p.parent() {
            fs::create_dir_all(parent).unwrap();
        }
        fs::write(p, b"#!/bin/sh\n").unwrap();
        #[cfg(unix)]
        {
            let mut perms = fs::metadata(p).unwrap().permissions();
            perms.set_mode(0o755);
            fs::set_permissions(p, perms).unwrap();
        }
    }

    #[test]
    fn test_python_discovery_priority_order() {
        let tmp = env::temp_dir().join(format!("pp_mcp_cfg_test_{}", std::process::id()));
        let _ = fs::remove_dir_all(&tmp);
        let repo = tmp.join("repo");
        let home = tmp.join("home");
        let bin_dir = tmp.join("bin");

        let venv_py = repo.join(".venv").join("bin").join("python");
        let oh_py = home.join(".openharness-venv").join("bin").join("python");
        let path_py = bin_dir.join("python3");
        make_exec(&venv_py);
        make_exec(&oh_py);
        make_exec(&path_py);

        // 1. PP_PYTHON wins over everything
        assert_eq!(
            resolve_python_bin(
                Some("/custom/python"),
                Some(&repo),
                None,
                Some(&home),
                Some(bin_dir.to_str().unwrap())
            ),
            "/custom/python"
        );
        // 2. .venv/bin/python wins over ~/.openharness-venv and PATH
        assert_eq!(
            resolve_python_bin(
                None,
                Some(&repo),
                None,
                Some(&home),
                Some(bin_dir.to_str().unwrap())
            ),
            venv_py.to_string_lossy()
        );
        // 3. ~/.openharness-venv/bin/python wins over PATH when .venv is absent
        assert_eq!(
            resolve_python_bin(
                None,
                None,
                None,
                Some(&home),
                Some(bin_dir.to_str().unwrap())
            ),
            oh_py.to_string_lossy()
        );
        // 4. PATH python3 used when neither venv exists
        assert_eq!(
            resolve_python_bin(None, None, None, None, Some(bin_dir.to_str().unwrap())),
            path_py.to_string_lossy()
        );

        let _ = fs::remove_dir_all(&tmp);
    }

    #[test]
    fn test_build_pythonpath_preserves_caller_priority() {
        let root = Path::new("/opt/phone_pilot");
        assert_eq!(
            build_pythonpath(Some("/worktree/pp"), Some(root)).as_deref(),
            Some("/worktree/pp:/opt/phone_pilot")
        );
        assert_eq!(
            build_pythonpath(Some("/opt/phone_pilot"), Some(root)).as_deref(),
            Some("/opt/phone_pilot")
        );
        assert_eq!(
            build_pythonpath(None, Some(root)).as_deref(),
            Some("/opt/phone_pilot")
        );
    }
}
