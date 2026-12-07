//! Embedded runtime assets.
//!
//! Release binaries are self-contained: the notification scripts, demo/lock
//! bookers and the panel's static files are compiled into the binary and
//! materialised into the state directory at startup. A panel update therefore
//! only has to replace the binary; the next start writes the matching assets.
//!
//! `GOFER_SCRIPTS_DIR` / `GOFER_WEB_DIR` remain supported as explicit overrides
//! (useful for development or custom scripts).

use std::path::{Path, PathBuf};

use anyhow::{Context, Result};

const SCRIPTS: &[(&str, &[u8])] = &[
    (
        "wechat-notify-fast.py",
        include_bytes!("../scripts/wechat-notify-fast.py"),
    ),
    ("xhs-notify.py", include_bytes!("../scripts/xhs-notify.py")),
    (
        "gofer-seat-demo.py",
        include_bytes!("../scripts/gofer-seat-demo.py"),
    ),
    (
        "gofer-booker.py",
        include_bytes!("../scripts/gofer-booker.py"),
    ),
    (
        "THIRD_PARTY_NOTICES.md",
        include_bytes!("../scripts/THIRD_PARTY_NOTICES.md"),
    ),
];

const WEB: &[(&str, &[u8])] = &[
    ("css/app.css", include_bytes!("../web/css/app.css")),
    ("js/htmx.min.js", include_bytes!("../web/js/htmx.min.js")),
    ("favicon.svg", include_bytes!("../web/favicon.svg")),
];

/// Whether the on-disk script still matches the bytes embedded in this binary.
/// `None` means the script is not one of the embedded assets.
pub fn script_matches_embedded(name: &str) -> Option<bool> {
    let (_, bytes) = SCRIPTS.iter().find(|(n, _)| *n == name)?;
    std::fs::read(crate::notify::scripts_dir().join(name))
        .ok()
        .map(|disk| disk.as_slice() == *bytes)
}

/// Materialise embedded assets and point the resolver functions at them unless
/// the caller provided explicit overrides.
pub fn materialize() -> Result<()> {
    let base = state_runtime_dir();
    let scripts_overridden = usable_override("GOFER_SCRIPTS_DIR");
    let web_overridden = usable_override("GOFER_WEB_DIR");
    if scripts_overridden && web_overridden {
        return Ok(());
    }

    let (scripts, web) = materialize_into(&base)?;
    if !scripts_overridden {
        std::env::set_var("GOFER_SCRIPTS_DIR", &scripts);
    }
    if !web_overridden {
        std::env::set_var("GOFER_WEB_DIR", &web);
    }
    tracing::debug!("embedded assets materialized at {}", base.display());
    Ok(())
}

/// 判断某个 override 是否应该被丢弃：它指向上一个版本的 runtime 目录。
///
/// `materialize()` 自己也会把 `GOFER_SCRIPTS_DIR` / `GOFER_WEB_DIR` 写进进程环境；
/// 自更新后的重启助手用 `nohup` 继承环境，于是新二进制会看到**旧版本**的
/// `runtime/vX.Y.Z`，误以为是操作者的显式覆盖，从而继续执行旧脚本。只丢弃
/// 「位于 runtime 树内、但不是当前版本目录」的路径；真正的自定义目录保留。
fn stale_runtime_override(path: &Path, runtime_root: &Path, current: &Path) -> bool {
    path.starts_with(runtime_root) && !path.starts_with(current)
}

fn usable_override(var: &str) -> bool {
    let Some(value) = std::env::var_os(var) else {
        return false;
    };
    let path = PathBuf::from(value);
    let current = state_runtime_dir();
    let runtime_root = current.parent().unwrap_or(&current);
    if stale_runtime_override(&path, runtime_root, &current) {
        tracing::warn!(
            var = %var,
            path = %path.display(),
            expected = %current.display(),
            "忽略上一个版本留下的运行资源路径，改用当前二进制内置资源"
        );
        std::env::remove_var(var);
        return false;
    }
    true
}

/// Write all embedded files under `base/scripts` and `base/web`.
pub fn materialize_into(base: &Path) -> Result<(PathBuf, PathBuf)> {
    let scripts = base.join("scripts");
    let web = base.join("web");
    write_files(&scripts, SCRIPTS, 0o755)?;
    write_files(&web, WEB, 0o644)?;
    Ok((scripts, web))
}

fn write_files(base: &Path, files: &[(&str, &[u8])], mode: u32) -> Result<()> {
    for (name, bytes) in files {
        let path = base.join(name);
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent)
                .with_context(|| format!("创建内置资源目录失败: {}", parent.display()))?;
        }
        let needs_write = match std::fs::read(&path) {
            Ok(existing) => existing != *bytes,
            Err(_) => true,
        };
        if needs_write {
            std::fs::write(&path, bytes)
                .with_context(|| format!("写入内置资源失败: {}", path.display()))?;
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = std::fs::set_permissions(&path, std::fs::Permissions::from_mode(mode));
        }
    }
    Ok(())
}

fn state_runtime_dir() -> PathBuf {
    crate::server::default_state_dir()
        .join("runtime")
        .join(format!("v{}", crate::server::VERSION))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn materializes_all_embedded_files() {
        let dir = tempfile::tempdir().unwrap();
        let (scripts, web) = materialize_into(dir.path()).unwrap();
        for (name, bytes) in SCRIPTS {
            let path = scripts.join(name);
            assert!(path.is_file(), "missing script {name}");
            assert_eq!(std::fs::read(&path).unwrap(), *bytes);
        }
        for (name, bytes) in WEB {
            let path = web.join(name);
            assert!(path.is_file(), "missing web asset {name}");
            assert_eq!(std::fs::read(&path).unwrap(), *bytes);
        }

        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = std::fs::metadata(scripts.join("gofer-seat-demo.py"))
                .unwrap()
                .permissions()
                .mode()
                & 0o777;
            assert_eq!(mode, 0o755);
        }
    }

    #[test]
    fn drops_runtime_paths_from_previous_versions() {
        let root = Path::new("/state/gofer/runtime");
        let current = root.join("v0.6.5");
        assert!(stale_runtime_override(
            &root.join("v0.6.4/scripts"),
            root,
            &current
        ));
        assert!(stale_runtime_override(
            &root.join("v0.6.4/web"),
            root,
            &current
        ));
        // runtime 根目录本身也不是当前版本
        assert!(stale_runtime_override(root, root, &current));
    }

    #[test]
    fn keeps_current_version_and_custom_overrides() {
        let root = Path::new("/state/gofer/runtime");
        let current = root.join("v0.6.5");
        assert!(!stale_runtime_override(
            &current.join("scripts"),
            root,
            &current
        ));
        assert!(!stale_runtime_override(
            Path::new("/opt/gofer/scripts"),
            root,
            &current
        ));
    }
}
