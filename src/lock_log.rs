//! Structured lock-attempt logs for post-run analysis.
//!
//! Every real locking attempt is appended as one JSON object per line to
//! `$GOFER_LOCK_LOG_DIR/lock-YYYY-MM-DD.jsonl` (default
//! `~/.local/state/gofer/logs/`). The entry contains the request arguments,
//! final result, summary, timing, parsed `[trace]` events emitted by
//! `gofer-booker.py`, and the full stdout/stderr. Keeping full structured
//! traces lets future versions tune seat ranking / contention handling from
//! real runs without a schema migration.

use std::fs::OpenOptions;
use std::io::Write;
use std::path::{Path, PathBuf};

use anyhow::{Context, Result};
use chrono::{Local, NaiveDate};
use serde_json::Value;

const TRACE_PREFIX: &str = "[trace] ";
const LOG_PREFIX: &str = "lock-";
const LOG_SUFFIX: &str = ".jsonl";

/// Directory for lock logs. `GOFER_LOCK_LOG_DIR` overrides the default.
pub fn lock_log_dir() -> PathBuf {
    if let Ok(dir) = std::env::var("GOFER_LOCK_LOG_DIR") {
        if !dir.trim().is_empty() {
            return PathBuf::from(dir);
        }
    }
    crate::server::default_state_dir().join("logs")
}

/// Path of today's lock log file (local date).
pub fn today_file() -> PathBuf {
    today_file_in(&lock_log_dir())
}

fn today_file_in(dir: &Path) -> PathBuf {
    let date = Local::now().format("%Y-%m-%d");
    dir.join(format!("{LOG_PREFIX}{date}{LOG_SUFFIX}"))
}

/// Append one attempt entry to today's log file. Returns the file path.
pub fn append_attempt(entry: &Value) -> Result<PathBuf> {
    append_attempt_in(&lock_log_dir(), entry)
}

fn append_attempt_in(dir: &Path, entry: &Value) -> Result<PathBuf> {
    std::fs::create_dir_all(dir)
        .with_context(|| format!("创建锁票日志目录失败: {}", dir.display()))?;
    #[cfg(unix)]
    restrict_dir_permissions(dir);

    let path = today_file_in(dir);
    let line = serde_json::to_string(entry).context("序列化锁票日志失败")?;
    let mut file = OpenOptions::new()
        .create(true)
        .append(true)
        .open(&path)
        .with_context(|| format!("打开锁票日志失败: {}", path.display()))?;
    writeln!(file, "{line}").with_context(|| format!("写入锁票日志失败: {}", path.display()))?;
    file.flush().ok();
    #[cfg(unix)]
    restrict_file_permissions(&path);
    Ok(path)
}

/// Extract JSON objects from `[trace] {...}` lines emitted by the booker.
pub fn parse_trace_events(stdout: &str) -> Vec<Value> {
    stdout
        .lines()
        .filter_map(|line| line.trim_end_matches('\r').strip_prefix(TRACE_PREFIX))
        .filter_map(|json| serde_json::from_str::<Value>(json.trim()).ok())
        .collect()
}

/// Remove `[trace]` lines (used for the human-facing DB `stdout_tail`).
pub fn strip_trace_lines(stdout: &str) -> String {
    let kept: Vec<&str> = stdout
        .lines()
        .filter(|line| !line.trim_start().starts_with(TRACE_PREFIX))
        .collect();
    let mut out = kept.join("\n");
    if stdout.ends_with('\n') && !out.is_empty() {
        out.push('\n');
    }
    out
}

/// Read the most recent log entries (newest first), across daily files.
pub fn recent(limit: usize) -> Result<Vec<Value>> {
    recent_in(&lock_log_dir(), limit)
}

fn recent_in(dir: &Path, limit: usize) -> Result<Vec<Value>> {
    let limit = limit.clamp(1, 500);
    let mut files: Vec<PathBuf> = match std::fs::read_dir(dir) {
        Ok(rd) => rd
            .filter_map(|e| e.ok())
            .map(|e| e.path())
            .filter(|p| is_log_file(p))
            .collect(),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(Vec::new()),
        Err(e) => {
            return Err(e).with_context(|| format!("读取锁票日志目录失败: {}", dir.display()))
        }
    };
    files.sort();
    files.reverse();

    let mut entries = Vec::new();
    for path in files {
        let content = match std::fs::read_to_string(&path) {
            Ok(c) => c,
            Err(_) => continue,
        };
        for line in content.lines().rev() {
            let line = line.trim();
            if line.is_empty() {
                continue;
            }
            if let Ok(v) = serde_json::from_str::<Value>(line) {
                entries.push(v);
                if entries.len() >= limit {
                    return Ok(entries);
                }
            }
        }
    }
    Ok(entries)
}

/// Delete daily log files older than `days`. Returns the number of files removed.
pub fn prune(days: u32) -> Result<u64> {
    prune_in(&lock_log_dir(), days)
}

fn prune_in(dir: &Path, days: u32) -> Result<u64> {
    let cutoff = Local::now().date_naive() - chrono::Duration::days(days.max(1) as i64);
    let rd = match std::fs::read_dir(dir) {
        Ok(rd) => rd,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(0),
        Err(e) => {
            return Err(e).with_context(|| format!("读取锁票日志目录失败: {}", dir.display()))
        }
    };
    let mut removed = 0;
    for entry in rd.filter_map(|e| e.ok()) {
        let path = entry.path();
        if !is_log_file(&path) {
            continue;
        }
        let Some(day) = file_day(&path) else {
            continue;
        };
        if day < cutoff && std::fs::remove_file(&path).is_ok() {
            removed += 1;
        }
    }
    Ok(removed)
}

fn is_log_file(path: &Path) -> bool {
    let Some(name) = path.file_name().and_then(|n| n.to_str()) else {
        return false;
    };
    name.starts_with(LOG_PREFIX) && name.ends_with(LOG_SUFFIX)
}

fn file_day(path: &Path) -> Option<NaiveDate> {
    let name = path.file_name()?.to_str()?;
    let date = name.strip_prefix(LOG_PREFIX)?.strip_suffix(LOG_SUFFIX)?;
    NaiveDate::parse_from_str(date, "%Y-%m-%d").ok()
}

#[cfg(unix)]
fn restrict_dir_permissions(dir: &Path) {
    use std::os::unix::fs::PermissionsExt;
    let _ = std::fs::set_permissions(dir, std::fs::Permissions::from_mode(0o700));
}

#[cfg(unix)]
fn restrict_file_permissions(path: &Path) {
    use std::os::unix::fs::PermissionsExt;
    let _ = std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600));
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn parses_and_strips_trace_lines() {
        let stdout = "[range] start\n\
                      [trace] {\"event\":\"session_eval\",\"ok\":true}\n\
                      [lock] 已锁票成功：订单号 123\n\
                      [trace] not-json\n";
        let events = parse_trace_events(stdout);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0]["event"], "session_eval");
        assert!(events[0]["ok"].as_bool().unwrap());

        let stripped = strip_trace_lines(stdout);
        assert!(!stripped.contains("[trace]"));
        assert!(stripped.contains("[range] start"));
        assert!(stripped.contains("[lock] 已锁票成功"));
    }

    #[test]
    fn appends_and_reads_recent_entries() {
        let dir = tempfile::tempdir().unwrap();
        append_attempt_in(dir.path(), &json!({"request_id": "g_1", "result": "Ok"})).unwrap();
        let path = append_attempt_in(
            dir.path(),
            &json!({"request_id": "g_2", "result": "Unverified"}),
        )
        .unwrap();
        assert!(path.is_file());
        assert!(path
            .file_name()
            .unwrap()
            .to_str()
            .unwrap()
            .starts_with("lock-"));

        let recent = recent_in(dir.path(), 10).unwrap();
        assert_eq!(recent.len(), 2);
        // Newest first within the same daily file.
        assert_eq!(recent[0]["request_id"], "g_2");
        assert_eq!(recent[1]["request_id"], "g_1");

        let one = recent_in(dir.path(), 1).unwrap();
        assert_eq!(one.len(), 1);
        assert_eq!(one[0]["request_id"], "g_2");
    }

    #[test]
    fn prunes_old_daily_files() {
        let dir = tempfile::tempdir().unwrap();
        let old = dir.path().join("lock-2020-01-01.jsonl");
        let today = today_file_in(dir.path());
        std::fs::write(&old, "{}\n").unwrap();
        std::fs::write(&today, "{}\n").unwrap();
        let removed = prune_in(dir.path(), 30).unwrap();
        assert_eq!(removed, 1);
        assert!(!old.exists());
        assert!(today.exists());
    }
}
