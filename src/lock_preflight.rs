//! 自动锁票预检：在真正锁票前确认登录态、风控页和运行环境可用。
//!
//! 静态检查在 Rust 侧完成（路径 / 可执行 / 可写 / webhook）；真正决定
//! 锁票成败的登录态和风控页交给内置 `gofer-booker.py --preflight`。
//! 结果持久化到 settings，面板展示最近一次逐项结果；后台定时运行时只在
//! 状态变化时发 Discord 通知，避免每轮刷屏。

use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use anyhow::{anyhow, Result};
use serde::{Deserialize, Serialize};

use crate::assets;
use crate::discord;
use crate::lock;
use crate::server::AppState;

pub const LAST_JSON_KEY: &str = "lock.preflight.last_json";
pub const LAST_AT_KEY: &str = "lock.preflight.last_at";
pub const STATE_KEY: &str = "lock.preflight.state";

/// 定时自检默认 30 分钟一次；可用 `GOFER_LOCK_CHECK_INTERVAL_SECS` 调整，
/// 低于 10 分钟会被抬回 10 分钟，避免频繁访问猫眼触发风控。
const DEFAULT_INTERVAL_SECS: u64 = 1800;
const MIN_INTERVAL_SECS: u64 = 600;
/// 影院页 smoke test 更易触发风控，每 N 轮才做一次。
const SMOKE_EVERY: u64 = 5;

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct PreflightCheck {
    pub id: String,
    pub label: String,
    pub ok: bool,
    pub detail: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PreflightOutcome {
    pub checks: Vec<PreflightCheck>,
    pub ok: bool,
    /// Local display timestamp, e.g. `2026-12-06 21:05`.
    pub checked_at: String,
    /// `true` when the browser needs a human to log in / solve a challenge.
    pub needs_login: bool,
    pub headed: bool,
}

impl PreflightOutcome {
    fn failure_pairs(&self) -> Vec<(String, String)> {
        self.checks
            .iter()
            .filter(|c| !c.ok)
            .map(|c| (c.label.clone(), c.detail.clone()))
            .collect()
    }
}

/// macOS GUI 登录会话（headed 浏览器 / 扫码登录需要）。
pub fn gui_available() -> bool {
    if !cfg!(target_os = "macos") {
        return false;
    }
    if std::env::var_os("SSH_CONNECTION").is_some() || std::env::var_os("SSH_TTY").is_some() {
        return false;
    }
    std::process::Command::new("launchctl")
        .arg("managername")
        .output()
        .map(|out| {
            out.status.success()
                && String::from_utf8_lossy(&out.stdout)
                    .trim()
                    .eq_ignore_ascii_case("aqua")
        })
        .unwrap_or(false)
}

/// 运行一次预检。`headed` 允许在未登录 / 风控时弹窗让用户扫码或完成滑块；
/// `smoke` 会用最近一次锁票请求的影院做一次影院页 smoke test。
///
/// 与真实锁票共用 `browser_lock`；被占用时返回 `Err`，调用方应提示稍后再试。
pub async fn run(st: &Arc<AppState>, headed: bool, smoke: bool) -> Result<PreflightOutcome> {
    // 先拿到浏览器互斥锁，避免与真实锁票 / 演示并发使用同一个 profile。
    let _guard = st
        .browser_lock
        .clone()
        .try_lock_owned()
        .map_err(|_| anyhow!("浏览器正在被锁票或演示占用，请稍后再试"))?;

    let mut checks = static_checks(st).await;
    checks.push(PreflightCheck {
        id: "browser".into(),
        label: "浏览器互斥".into(),
        ok: true,
        detail: "已获得 profile 锁".into(),
    });

    let (cinema_id, movie_id) = if smoke {
        smoke_target(st).await
    } else {
        (None, None)
    };

    let script = lock::booker_script();
    if script.is_file() {
        // Headed: room for a 300s challenge wait + a 300s scan login + smoke test.
        let timeout_secs = if headed { 660 } else { 120 };
        match run_browser_preflight(&script, headed, &cinema_id, movie_id, timeout_secs).await {
            Ok((browser_checks, stdout, stderr)) => {
                if browser_checks.is_empty() {
                    checks.push(PreflightCheck {
                        id: "browser".into(),
                        label: "浏览器预检".into(),
                        ok: false,
                        detail: tail(&format!("{stdout}\n{stderr}"), 240),
                    });
                } else {
                    checks.extend(browser_checks);
                }
            }
            Err(e) => checks.push(PreflightCheck {
                id: "browser".into(),
                label: "浏览器预检".into(),
                ok: false,
                detail: e.to_string(),
            }),
        }
    }

    let ok = checks.iter().all(|c| c.ok);
    let needs_login = checks
        .iter()
        .any(|c| !c.ok && matches!(c.id.as_str(), "login" | "challenge"));
    Ok(PreflightOutcome {
        checks,
        ok,
        checked_at: chrono::Local::now().format("%Y-%m-%d %H:%M").to_string(),
        needs_login,
        headed,
    })
}

pub async fn load(st: &AppState) -> Option<PreflightOutcome> {
    let raw = st.db.get_setting(LAST_JSON_KEY).await.ok().flatten()?;
    serde_json::from_str(&raw).ok()
}

pub async fn store(st: &AppState, outcome: &PreflightOutcome) {
    match serde_json::to_string(outcome) {
        Ok(json) => {
            if let Err(e) = st.db.set_setting(LAST_JSON_KEY, &json).await {
                tracing::warn!("save lock preflight result failed: {e}");
            }
        }
        Err(e) => tracing::warn!("serialize lock preflight result failed: {e}"),
    }
    if let Err(e) = st.db.set_setting(LAST_AT_KEY, &outcome.checked_at).await {
        tracing::warn!("save lock preflight timestamp failed: {e}");
    }
}

/// Persist state and notify Discord only when ok/fail flips. The first failure
/// notifies; the next success sends one recovery message.
pub async fn apply_state_and_notify(st: &Arc<AppState>, outcome: &PreflightOutcome) {
    let prev = st.db.get_setting(STATE_KEY).await.ok().flatten();
    let next = if outcome.ok { "ok" } else { "fail" };
    if prev.as_deref() == Some(next) {
        return;
    }
    if let Err(e) = st.db.set_setting(STATE_KEY, next).await {
        tracing::warn!("save lock preflight state failed: {e}");
        return;
    }
    // First-ever successful check is not a state change worth announcing.
    if prev.is_none() && outcome.ok {
        return;
    }
    let Some(webhook) = st
        .db
        .get_setting(discord::WEBHOOK_KEY)
        .await
        .ok()
        .flatten()
        .filter(|w| !w.trim().is_empty())
    else {
        return;
    };
    let failures = outcome.failure_pairs();
    let notice = discord::PreflightNotice {
        ok: outcome.ok,
        checked_at: &outcome.checked_at,
        failures: &failures,
    };
    if let Err(e) = discord::send_preflight(&st.http, &webhook, &notice).await {
        tracing::warn!("lock preflight discord notification failed: {e}");
    }
}

/// Spawn the low-frequency background check. Disabled when
/// `GOFER_LOCK_CHECK_INTERVAL_SECS=0`.
pub fn spawn_scheduler(st: Arc<AppState>) {
    let interval = match std::env::var("GOFER_LOCK_CHECK_INTERVAL_SECS") {
        Ok(raw) => match raw.trim().parse::<u64>() {
            Ok(0) => {
                tracing::info!("lock preflight scheduler disabled (interval=0)");
                return;
            }
            Ok(secs) => secs.max(MIN_INTERVAL_SECS),
            Err(_) => DEFAULT_INTERVAL_SECS,
        },
        Err(_) => DEFAULT_INTERVAL_SECS,
    };
    tracing::info!("lock preflight scheduler every ~{interval}s");
    tokio::spawn(async move {
        let mut round: u64 = 0;
        loop {
            // ±15% jitter so restarts/agents don't all hit Maoyan together.
            let factor = {
                use rand::Rng;
                rand::thread_rng().gen_range(0.85_f64..=1.15_f64)
            };
            let wait = Duration::from_secs((interval as f64 * factor) as u64);
            tokio::time::sleep(wait).await;

            if st.is_paused() {
                continue;
            }
            // Skip when a real lock/demo is using the browser.
            let busy = {
                let guard = st.browser_lock.try_lock();
                guard.is_err()
            };
            if busy {
                tracing::debug!("lock preflight skipped: browser busy");
                continue;
            }
            let smoke = round.is_multiple_of(SMOKE_EVERY);
            round = round.wrapping_add(1);
            // Scheduled checks never open a window; log in manually from the panel.
            match run(&st, false, smoke).await {
                Ok(outcome) => {
                    tracing::info!(
                        "lock preflight {}: {} checks, {} passed",
                        if outcome.ok { "ok" } else { "failed" },
                        outcome.checks.len(),
                        outcome.checks.iter().filter(|c| c.ok).count()
                    );
                    store(&st, &outcome).await;
                    apply_state_and_notify(&st, &outcome).await;
                }
                Err(e) => tracing::warn!("lock preflight skipped: {e}"),
            }
        }
    });
}

async fn static_checks(st: &AppState) -> Vec<PreflightCheck> {
    let mut checks = Vec::new();
    let booker = lock::booker_dir();
    let venv_python = booker.join(".venv/bin/python");
    let uv = find_on_path("uv");
    let profile = std::env::var("HOME")
        .map(PathBuf::from)
        .unwrap_or_else(|_| PathBuf::from("."))
        .join(".maoyan-booker-profile");
    let screenshots = lock::booker_screenshots_dir();
    let cache = crate::notify::scripts_dir().join(".cache");

    checks.push(PreflightCheck {
        id: "gui".into(),
        label: "macOS GUI 会话".into(),
        ok: gui_available(),
        detail: if gui_available() {
            "Aqua 会话可用".into()
        } else {
            "无 GUI 会话（headed 登录不可用）".into()
        },
    });

    checks.push(PreflightCheck {
        id: "python".into(),
        label: "锁票 Python/uv".into(),
        ok: venv_python.is_file() || uv.is_some(),
        detail: if venv_python.is_file() {
            venv_python.display().to_string()
        } else if let Some(uv) = uv.as_deref() {
            uv.display().to_string()
        } else {
            "缺少 .venv/bin/python 和 uv".into()
        },
    });

    checks.push(PreflightCheck {
        id: "booker_dir".into(),
        label: "maoyan-booker 目录".into(),
        ok: booker.is_dir(),
        detail: if booker.is_dir() {
            booker.display().to_string()
        } else {
            format!("未找到：{}", booker.display())
        },
    });

    let script = lock::booker_script();
    let script_match = assets::script_matches_embedded("gofer-booker.py");
    checks.push(PreflightCheck {
        id: "lock_script".into(),
        label: "锁票脚本".into(),
        ok: script.is_file() && script_match != Some(false),
        detail: if !script.is_file() {
            format!("未找到：{}", script.display())
        } else if script_match == Some(false) {
            "运行时脚本与当前 Gofer 内置版本不一致".into()
        } else {
            "存在且与内置版本一致".into()
        },
    });

    checks.push(PreflightCheck {
        id: "profile".into(),
        label: "booker profile 可写".into(),
        ok: profile.is_dir() && dir_writable(&profile),
        detail: if profile.is_dir() {
            if dir_writable(&profile) {
                profile.display().to_string()
            } else {
                format!("{} 不可写", profile.display())
            }
        } else {
            format!("未找到：{}", profile.display())
        },
    });

    checks.push(PreflightCheck {
        id: "screenshots".into(),
        label: "截图目录可写".into(),
        ok: dir_writable(&screenshots),
        detail: if dir_writable(&screenshots) {
            screenshots.display().to_string()
        } else {
            format!("{} 不可写", screenshots.display())
        },
    });

    checks.push(PreflightCheck {
        id: "cache".into(),
        label: "缓存目录可写".into(),
        ok: dir_writable(&cache),
        detail: if dir_writable(&cache) {
            cache.display().to_string()
        } else {
            format!("{} 不可写", cache.display())
        },
    });

    let webhook = st.db.get_setting(discord::WEBHOOK_KEY).await.ok().flatten();
    let webhook_ok = webhook
        .as_deref()
        .filter(|w| !w.trim().is_empty())
        .map(discord::validate_webhook)
        .map(|r| r.is_ok())
        .unwrap_or(false);
    checks.push(PreflightCheck {
        id: "webhook".into(),
        label: "Discord 告警".into(),
        ok: webhook_ok,
        detail: if webhook_ok {
            "已配置且 URL 合法".into()
        } else if webhook.as_deref().is_some_and(|w| !w.trim().is_empty()) {
            "Webhook 地址无效".into()
        } else {
            "未配置".into()
        },
    });

    checks
}

async fn smoke_target(st: &AppState) -> (Option<String>, Option<i64>) {
    let Some(row) = st.db.latest_for_capability("lock").await.ok().flatten() else {
        return (None, None);
    };
    let Ok(value) = serde_json::from_str::<serde_json::Value>(&row.payload_json) else {
        return (None, None);
    };
    let cinema = value
        .get("cinema_id")
        .and_then(|v| v.as_str())
        .map(str::trim)
        .filter(|v| !v.is_empty())
        .map(String::from);
    let movie = value
        .get("movie_id")
        .and_then(|v| v.as_i64())
        .filter(|v| *v > 0);
    (cinema, movie)
}

async fn run_browser_preflight(
    script: &Path,
    headed: bool,
    cinema_id: &Option<String>,
    movie_id: Option<i64>,
    timeout_secs: u64,
) -> Result<(Vec<PreflightCheck>, String, String)> {
    let booker = lock::booker_dir();
    if !booker.is_dir() {
        return Err(anyhow!("maoyan-booker 目录不存在: {}", booker.display()));
    }
    let venv_python = booker.join(".venv/bin/python");
    let mut cmd = if venv_python.is_file() {
        let mut cmd = tokio::process::Command::new(venv_python);
        cmd.arg(script);
        cmd
    } else {
        let mut cmd = tokio::process::Command::new("uv");
        cmd.arg("run")
            .arg("--project")
            .arg(&booker)
            .arg("python")
            .arg(script);
        cmd
    };
    cmd.arg("--preflight")
        .current_dir(&booker)
        .stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .kill_on_drop(true);
    if !headed {
        cmd.arg("--headless");
    }
    if let Some(cinema) = cinema_id {
        cmd.arg("--cinema-id").arg(cinema);
        if let Some(movie) = movie_id {
            cmd.arg("--movie-id").arg(movie.to_string());
        }
    }

    let output = tokio::time::timeout(Duration::from_secs(timeout_secs), cmd.output())
        .await
        .map_err(|_| anyhow!("预检超时（{timeout_secs}s）"))??;
    let stdout = String::from_utf8_lossy(&output.stdout).into_owned();
    let stderr = String::from_utf8_lossy(&output.stderr).into_owned();
    Ok((parse_browser_checks(&stdout), stdout, stderr))
}

fn parse_browser_checks(stdout: &str) -> Vec<PreflightCheck> {
    let mut out = Vec::new();
    for line in stdout.lines() {
        let Some(rest) = line.trim().strip_prefix("[preflight] ") else {
            continue;
        };
        let mut parts = rest.splitn(4, '|').map(str::trim);
        let status = parts.next().unwrap_or("");
        if status != "pass" && status != "fail" {
            continue;
        }
        let id = parts.next().unwrap_or("");
        let label = parts.next().unwrap_or("");
        let detail = parts.next().unwrap_or("");
        if id.is_empty() || label.is_empty() {
            continue;
        }
        out.push(PreflightCheck {
            id: id.to_string(),
            label: label.to_string(),
            ok: status == "pass",
            detail: detail.to_string(),
        });
    }
    out
}

fn dir_writable(path: &Path) -> bool {
    if std::fs::create_dir_all(path).is_err() {
        return false;
    }
    let probe = path.join(format!(".gofer-write-{}", std::process::id()));
    let ok = std::fs::write(&probe, b"").is_ok();
    let _ = std::fs::remove_file(&probe);
    ok
}

fn find_on_path(name: &str) -> Option<PathBuf> {
    let path = std::env::var_os("PATH")?;
    std::env::split_paths(&path)
        .map(|dir| dir.join(name))
        .find(|p| p.is_file())
}

fn tail(s: &str, max: usize) -> String {
    let chars: Vec<char> = s.trim().chars().collect();
    if chars.len() <= max {
        return chars.into_iter().collect();
    }
    chars[chars.len() - max..].iter().collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_machine_readable_preflight_lines() {
        let stdout = "\
noise
[preflight] pass | home | 猫眼首页 | 已加载
[preflight] fail | login | 登录态 | cookie 缺失或已过期（headless 无法扫码）
[preflight] pass | cinema | 影院页 smoke | 扫到 12 行场次
[preflight] summary | fail | 2/3 checks passed
";
        let checks = parse_browser_checks(stdout);
        assert_eq!(checks.len(), 3);
        assert!(checks[0].ok);
        assert_eq!(checks[0].id, "home");
        assert!(!checks[1].ok);
        assert_eq!(checks[1].label, "登录态");
        assert!(checks[2].ok);
    }

    #[test]
    fn failure_pairs_skip_passing_checks() {
        let outcome = PreflightOutcome {
            checks: vec![
                PreflightCheck {
                    id: "login".into(),
                    label: "登录态".into(),
                    ok: false,
                    detail: "未登录".into(),
                },
                PreflightCheck {
                    id: "home".into(),
                    label: "猫眼首页".into(),
                    ok: true,
                    detail: "已加载".into(),
                },
            ],
            ok: false,
            checked_at: "2026-12-06 21:00".into(),
            needs_login: true,
            headed: true,
        };
        let pairs = outcome.failure_pairs();
        assert_eq!(pairs.len(), 1);
        assert_eq!(pairs[0].0, "登录态");
    }
}
