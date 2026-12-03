//! Pre-flight checks for VFIO availability, permissions, and hugepages.
//!
//! These checks run before SPDK/DPDK initialization to provide actionable
//! error messages instead of opaque DPDK EAL failures.

use crate::error::SpdkEnvError;
use std::fs;
use std::os::unix::fs::MetadataExt;
use std::path::Path;

/// Verify that VFIO is available on the system.
///
/// Checks:
/// 1. `/dev/vfio` directory exists
/// 2. `vfio-pci` kernel module is loaded (via `/sys/bus/pci/drivers/vfio-pci/`)
pub fn check_vfio_available() -> Result<(), SpdkEnvError> {
    check_vfio_available_at("/dev/vfio", "/sys/bus/pci/drivers/vfio-pci")
}

/// Testable version with configurable paths.
pub(crate) fn check_vfio_available_at(
    dev_vfio: &str,
    sysfs_driver: &str,
) -> Result<(), SpdkEnvError> {
    if !Path::new(dev_vfio).exists() {
        return Err(SpdkEnvError::VfioNotAvailable(format!(
            "{dev_vfio} not found. Ensure the vfio-pci kernel module is loaded: modprobe vfio-pci"
        )));
    }

    if !Path::new(sysfs_driver).exists() {
        return Err(SpdkEnvError::VfioNotAvailable(format!(
            "vfio-pci driver not loaded ({sysfs_driver} not found). Run: modprobe vfio-pci"
        )));
    }

    Ok(())
}

/// Verify read/write permissions on VFIO device paths.
///
/// Checks `/dev/vfio`, `/dev/vfio/vfio` (container device), and any IOMMU
/// group entries under `/dev/vfio/`.
pub fn check_vfio_permissions() -> Result<(), SpdkEnvError> {
    check_vfio_permissions_at("/dev/vfio")
}

/// Testable version with configurable base path.
pub(crate) fn check_vfio_permissions_at(dev_vfio: &str) -> Result<(), SpdkEnvError> {
    let vfio_dir = Path::new(dev_vfio);

    // Check the directory is readable (we need to list entries, not write).
    check_path_readable(vfio_dir)?;

    // Check the container device.
    let container = vfio_dir.join("vfio");
    if container.exists() {
        check_path_rw(&container)?;
    }

    // Check IOMMU group device files (numeric directories under /dev/vfio/).
    if let Ok(entries) = fs::read_dir(vfio_dir) {
        for entry in entries.flatten() {
            let name = entry.file_name();
            let name_str = name.to_string_lossy();
            // IOMMU groups are numeric directories.
            if name_str.chars().all(|c| c.is_ascii_digit()) {
                check_path_rw(&entry.path())?;
            }
        }
    }

    Ok(())
}

/// Ask the kernel whether this process may access `path` with `mode`
/// (`libc::R_OK`, `libc::W_OK`, or both).
///
/// Uses `faccessat(2)` with `AT_EACCESS`, the same decision `open(2)` makes
/// with the effective IDs. It accounts for root (`CAP_DAC_OVERRIDE`),
/// supplementary groups and ACLs. Comparing the mode bits against the uid and
/// one gid gets all three wrong: it rejected root on a `0660` IOMMU group
/// owned by another user, and any user whose matching group is supplementary.
///
/// Returns `Ok(false)` when access is denied, and `Err` when the path cannot
/// be checked at all (e.g. it does not exist).
fn kernel_allows(path: &Path, mode: libc::c_int) -> std::io::Result<bool> {
    use std::os::unix::ffi::OsStrExt;
    let c_path = std::ffi::CString::new(path.as_os_str().as_bytes())
        .map_err(|e| std::io::Error::new(std::io::ErrorKind::InvalidInput, e))?;
    // SAFETY: `c_path` is a valid NUL-terminated string that outlives the call;
    // faccessat only reads it and keeps no reference to it.
    let rc = unsafe { libc::faccessat(libc::AT_FDCWD, c_path.as_ptr(), mode, libc::AT_EACCESS) };
    if rc == 0 {
        return Ok(true);
    }
    let err = std::io::Error::last_os_error();
    match err.raw_os_error() {
        Some(libc::EACCES | libc::EPERM | libc::EROFS) => Ok(false),
        _ => Err(err),
    }
}

/// Check that the current process may access `path` with `mode`; `need` names
/// the access ("read", "read+write") in the error message.
fn check_access(path: &Path, mode: libc::c_int, need: &str) -> Result<(), SpdkEnvError> {
    match kernel_allows(path, mode) {
        Ok(true) => Ok(()),
        Ok(false) => {
            // SAFETY: geteuid/getegid take no arguments and cannot fail.
            let (uid, gid) = unsafe { (libc::geteuid(), libc::getegid()) };
            let detail = fs::metadata(path).map_or_else(
                |_| String::new(),
                |m| {
                    format!(
                        "; current mode={:04o}, owner={}:{}",
                        m.mode(),
                        m.uid(),
                        m.gid()
                    )
                },
            );
            Err(SpdkEnvError::PermissionDenied(format!(
                "{} (need {need} for euid={uid}, egid={gid}{detail}). Consider adding \
                 your user to the appropriate group or configuring udev rules.",
                path.display()
            )))
        }
        Err(e) => Err(SpdkEnvError::PermissionDenied(format!(
            "cannot stat {}: {e}",
            path.display()
        ))),
    }
}

/// Check that the current process may read a path (e.g. a directory).
fn check_path_readable(path: &Path) -> Result<(), SpdkEnvError> {
    check_access(path, libc::R_OK, "read")
}

/// Check that the current process may read and write a path.
fn check_path_rw(path: &Path) -> Result<(), SpdkEnvError> {
    check_access(path, libc::R_OK | libc::W_OK, "read+write")
}

/// Verify that hugepages are available for DPDK.
///
/// Checks both 2MB and 1GB hugepage pools in sysfs.
pub fn check_hugepages() -> Result<(), SpdkEnvError> {
    check_hugepages_at(
        "/sys/kernel/mm/hugepages/hugepages-2048kB/nr_hugepages",
        "/sys/kernel/mm/hugepages/hugepages-1048576kB/nr_hugepages",
    )
}

/// Testable version with configurable paths.
pub(crate) fn check_hugepages_at(path_2mb: &str, path_1gb: &str) -> Result<(), SpdkEnvError> {
    let count_2mb = read_hugepage_count(path_2mb);
    let count_1gb = read_hugepage_count(path_1gb);

    if count_2mb + count_1gb == 0 {
        return Err(SpdkEnvError::HugepagesNotConfigured(
            "No hugepages allocated. Allocate with: \
             echo 1024 > /proc/sys/vm/nr_hugepages (or via kernel boot parameter hugepages=1024)"
                .into(),
        ));
    }

    Ok(())
}

/// Read the hugepage count from a sysfs file. Returns 0 if the file
/// doesn't exist or can't be parsed.
fn read_hugepage_count(path: &str) -> u64 {
    fs::read_to_string(path)
        .ok()
        .and_then(|s| s.trim().parse().ok())
        .unwrap_or(0)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::os::unix::fs::PermissionsExt;
    use tempfile::TempDir;

    // Root bypasses mode bits (CAP_DAC_OVERRIDE), as open(2) does, so tests
    // that expect a denial from mode bits alone cannot hold when run as root.
    fn running_as_root() -> bool {
        // SAFETY: geteuid takes no arguments and cannot fail.
        unsafe { libc::geteuid() == 0 }
    }

    // --- check_vfio_available ---

    #[test]
    fn vfio_available_missing_dev_vfio() {
        let result = check_vfio_available_at("/nonexistent/vfio", "/nonexistent/driver");
        assert!(result.is_err());
        let err = result.unwrap_err();
        assert!(matches!(err, SpdkEnvError::VfioNotAvailable(_)));
        assert!(err.to_string().contains("not found"));
    }

    #[test]
    fn vfio_available_missing_driver() {
        let tmp = TempDir::new().unwrap();
        let dev_vfio = tmp.path().join("vfio");
        fs::create_dir(&dev_vfio).unwrap();

        let result = check_vfio_available_at(dev_vfio.to_str().unwrap(), "/nonexistent/vfio-pci");
        assert!(result.is_err());
        let err = result.unwrap_err();
        assert!(matches!(err, SpdkEnvError::VfioNotAvailable(_)));
        assert!(err.to_string().contains("vfio-pci driver not loaded"));
    }

    #[test]
    fn vfio_available_both_present() {
        let tmp = TempDir::new().unwrap();
        let dev_vfio = tmp.path().join("vfio");
        let sysfs_driver = tmp.path().join("vfio-pci");
        fs::create_dir(&dev_vfio).unwrap();
        fs::create_dir(&sysfs_driver).unwrap();

        let result =
            check_vfio_available_at(dev_vfio.to_str().unwrap(), sysfs_driver.to_str().unwrap());
        assert!(result.is_ok());
    }

    #[test]
    fn vfio_available_error_includes_modprobe_hint() {
        let result = check_vfio_available_at("/nonexistent/vfio", "/nonexistent/driver");
        let err = result.unwrap_err();
        assert!(err.to_string().contains("modprobe vfio-pci"));
    }

    // --- check_hugepages ---

    #[test]
    fn hugepages_none_configured() {
        let tmp = TempDir::new().unwrap();
        let hp_2mb = tmp.path().join("hp_2mb");
        let hp_1gb = tmp.path().join("hp_1gb");
        fs::write(&hp_2mb, "0\n").unwrap();
        fs::write(&hp_1gb, "0\n").unwrap();

        let result = check_hugepages_at(hp_2mb.to_str().unwrap(), hp_1gb.to_str().unwrap());
        assert!(result.is_err());
        assert!(matches!(
            result.unwrap_err(),
            SpdkEnvError::HugepagesNotConfigured(_)
        ));
    }

    #[test]
    fn hugepages_2mb_available() {
        let tmp = TempDir::new().unwrap();
        let hp_2mb = tmp.path().join("hp_2mb");
        fs::write(&hp_2mb, "1024\n").unwrap();

        let result = check_hugepages_at(hp_2mb.to_str().unwrap(), "/nonexistent/1gb");
        assert!(result.is_ok());
    }

    #[test]
    fn hugepages_1gb_available() {
        let tmp = TempDir::new().unwrap();
        let hp_1gb = tmp.path().join("hp_1gb");
        fs::write(&hp_1gb, "4\n").unwrap();

        let result = check_hugepages_at("/nonexistent/2mb", hp_1gb.to_str().unwrap());
        assert!(result.is_ok());
    }

    #[test]
    fn hugepages_missing_files() {
        let result = check_hugepages_at("/nonexistent/2mb", "/nonexistent/1gb");
        assert!(result.is_err());
    }

    #[test]
    fn hugepages_both_available() {
        let tmp = TempDir::new().unwrap();
        let hp_2mb = tmp.path().join("hp_2mb");
        let hp_1gb = tmp.path().join("hp_1gb");
        fs::write(&hp_2mb, "512\n").unwrap();
        fs::write(&hp_1gb, "2\n").unwrap();

        let result = check_hugepages_at(hp_2mb.to_str().unwrap(), hp_1gb.to_str().unwrap());
        assert!(result.is_ok());
    }

    #[test]
    fn hugepages_non_numeric_content() {
        let tmp = TempDir::new().unwrap();
        let hp_2mb = tmp.path().join("hp_2mb");
        let hp_1gb = tmp.path().join("hp_1gb");
        fs::write(&hp_2mb, "not-a-number\n").unwrap();
        fs::write(&hp_1gb, "garbage\n").unwrap();

        let result = check_hugepages_at(hp_2mb.to_str().unwrap(), hp_1gb.to_str().unwrap());
        assert!(result.is_err());
    }

    #[test]
    fn hugepages_empty_files() {
        let tmp = TempDir::new().unwrap();
        let hp_2mb = tmp.path().join("hp_2mb");
        let hp_1gb = tmp.path().join("hp_1gb");
        fs::write(&hp_2mb, "").unwrap();
        fs::write(&hp_1gb, "").unwrap();

        let result = check_hugepages_at(hp_2mb.to_str().unwrap(), hp_1gb.to_str().unwrap());
        assert!(result.is_err());
    }

    #[test]
    fn hugepages_error_includes_allocation_hint() {
        let result = check_hugepages_at("/nonexistent/2mb", "/nonexistent/1gb");
        let err = result.unwrap_err();
        assert!(err.to_string().contains("nr_hugepages"));
    }

    #[test]
    fn hugepages_whitespace_trimmed() {
        let tmp = TempDir::new().unwrap();
        let hp_2mb = tmp.path().join("hp_2mb");
        fs::write(&hp_2mb, "  256  \n").unwrap();

        let result = check_hugepages_at(hp_2mb.to_str().unwrap(), "/nonexistent/1gb");
        assert!(result.is_ok());
    }

    // --- read_hugepage_count ---

    #[test]
    fn read_hugepage_count_valid() {
        let tmp = TempDir::new().unwrap();
        let path = tmp.path().join("nr_hugepages");
        fs::write(&path, "1024\n").unwrap();
        assert_eq!(read_hugepage_count(path.to_str().unwrap()), 1024);
    }

    #[test]
    fn read_hugepage_count_zero() {
        let tmp = TempDir::new().unwrap();
        let path = tmp.path().join("nr_hugepages");
        fs::write(&path, "0\n").unwrap();
        assert_eq!(read_hugepage_count(path.to_str().unwrap()), 0);
    }

    #[test]
    fn read_hugepage_count_missing_file() {
        assert_eq!(read_hugepage_count("/nonexistent/nr_hugepages"), 0);
    }

    #[test]
    fn read_hugepage_count_non_numeric() {
        let tmp = TempDir::new().unwrap();
        let path = tmp.path().join("nr_hugepages");
        fs::write(&path, "abc\n").unwrap();
        assert_eq!(read_hugepage_count(path.to_str().unwrap()), 0);
    }

    // --- check_vfio_permissions ---

    #[test]
    fn vfio_permissions_accessible() {
        let tmp = TempDir::new().unwrap();
        let dev_vfio = tmp.path().join("vfio");
        fs::create_dir(&dev_vfio).unwrap();
        let container = dev_vfio.join("vfio");
        fs::write(&container, "").unwrap();
        fs::set_permissions(&container, fs::Permissions::from_mode(0o666)).unwrap();
        fs::set_permissions(&dev_vfio, fs::Permissions::from_mode(0o755)).unwrap();

        let result = check_vfio_permissions_at(dev_vfio.to_str().unwrap());
        assert!(result.is_ok());
    }

    #[test]
    fn vfio_permissions_no_container() {
        let tmp = TempDir::new().unwrap();
        let dev_vfio = tmp.path().join("vfio");
        fs::create_dir(&dev_vfio).unwrap();
        fs::set_permissions(&dev_vfio, fs::Permissions::from_mode(0o755)).unwrap();

        // Should pass — container doesn't exist yet (pre-device-binding state).
        let result = check_vfio_permissions_at(dev_vfio.to_str().unwrap());
        assert!(result.is_ok());
    }

    #[test]
    fn vfio_permissions_iommu_group_numeric() {
        let tmp = TempDir::new().unwrap();
        let dev_vfio = tmp.path().join("vfio");
        fs::create_dir(&dev_vfio).unwrap();
        fs::set_permissions(&dev_vfio, fs::Permissions::from_mode(0o755)).unwrap();

        // Create numeric IOMMU group entry.
        let group = dev_vfio.join("42");
        fs::write(&group, "").unwrap();
        fs::set_permissions(&group, fs::Permissions::from_mode(0o666)).unwrap();

        let result = check_vfio_permissions_at(dev_vfio.to_str().unwrap());
        assert!(result.is_ok());
    }

    #[test]
    fn vfio_permissions_non_numeric_entries_skipped() {
        let tmp = TempDir::new().unwrap();
        let dev_vfio = tmp.path().join("vfio");
        fs::create_dir(&dev_vfio).unwrap();
        fs::set_permissions(&dev_vfio, fs::Permissions::from_mode(0o755)).unwrap();

        // Non-numeric entries should be skipped even with restrictive perms.
        let non_numeric = dev_vfio.join("not-a-group");
        fs::write(&non_numeric, "").unwrap();
        fs::set_permissions(&non_numeric, fs::Permissions::from_mode(0o000)).unwrap();

        let result = check_vfio_permissions_at(dev_vfio.to_str().unwrap());
        assert!(result.is_ok());
    }

    #[test]
    fn vfio_permissions_container_no_access() {
        if running_as_root() {
            return; // root may open it regardless of mode bits
        }
        let tmp = TempDir::new().unwrap();
        let dev_vfio = tmp.path().join("vfio");
        fs::create_dir(&dev_vfio).unwrap();
        fs::set_permissions(&dev_vfio, fs::Permissions::from_mode(0o755)).unwrap();

        let container = dev_vfio.join("vfio");
        fs::write(&container, "").unwrap();
        fs::set_permissions(&container, fs::Permissions::from_mode(0o000)).unwrap();

        let result = check_vfio_permissions_at(dev_vfio.to_str().unwrap());
        // As owner with mode 0o000, we have no read+write — should fail.
        assert!(result.is_err());
        let err = result.unwrap_err();
        assert!(matches!(err, SpdkEnvError::PermissionDenied(_)));
        assert!(err.to_string().contains("vfio"));
    }

    #[test]
    fn vfio_permissions_iommu_group_no_access() {
        if running_as_root() {
            return; // root may open it regardless of mode bits
        }
        let tmp = TempDir::new().unwrap();
        let dev_vfio = tmp.path().join("vfio");
        fs::create_dir(&dev_vfio).unwrap();
        fs::set_permissions(&dev_vfio, fs::Permissions::from_mode(0o755)).unwrap();

        let group = dev_vfio.join("7");
        fs::write(&group, "").unwrap();
        fs::set_permissions(&group, fs::Permissions::from_mode(0o000)).unwrap();

        let result = check_vfio_permissions_at(dev_vfio.to_str().unwrap());
        assert!(result.is_err());
        let err = result.unwrap_err();
        assert!(matches!(err, SpdkEnvError::PermissionDenied(_)));
    }

    #[test]
    fn vfio_permissions_error_includes_uid_gid() {
        if running_as_root() {
            return; // root may open it regardless of mode bits
        }
        let tmp = TempDir::new().unwrap();
        let dev_vfio = tmp.path().join("vfio");
        fs::create_dir(&dev_vfio).unwrap();
        fs::set_permissions(&dev_vfio, fs::Permissions::from_mode(0o755)).unwrap();

        let container = dev_vfio.join("vfio");
        fs::write(&container, "").unwrap();
        fs::set_permissions(&container, fs::Permissions::from_mode(0o000)).unwrap();

        let result = check_vfio_permissions_at(dev_vfio.to_str().unwrap());
        let err = result.unwrap_err().to_string();
        assert!(err.contains("uid="));
        assert!(err.contains("gid="));
    }

    #[test]
    fn vfio_permissions_error_includes_udev_hint() {
        if running_as_root() {
            return; // root may open it regardless of mode bits
        }
        let tmp = TempDir::new().unwrap();
        let dev_vfio = tmp.path().join("vfio");
        fs::create_dir(&dev_vfio).unwrap();
        fs::set_permissions(&dev_vfio, fs::Permissions::from_mode(0o755)).unwrap();

        let container = dev_vfio.join("vfio");
        fs::write(&container, "").unwrap();
        fs::set_permissions(&container, fs::Permissions::from_mode(0o000)).unwrap();

        let result = check_vfio_permissions_at(dev_vfio.to_str().unwrap());
        let err = result.unwrap_err().to_string();
        assert!(err.contains("udev"));
    }

    #[test]
    fn vfio_permissions_read_only_insufficient() {
        if running_as_root() {
            return; // root may open it regardless of mode bits
        }
        let tmp = TempDir::new().unwrap();
        let dev_vfio = tmp.path().join("vfio");
        fs::create_dir(&dev_vfio).unwrap();
        fs::set_permissions(&dev_vfio, fs::Permissions::from_mode(0o755)).unwrap();

        let container = dev_vfio.join("vfio");
        fs::write(&container, "").unwrap();
        // Owner can read but not write.
        fs::set_permissions(&container, fs::Permissions::from_mode(0o400)).unwrap();

        let result = check_vfio_permissions_at(dev_vfio.to_str().unwrap());
        assert!(result.is_err());
    }

    #[test]
    fn vfio_permissions_write_only_insufficient() {
        if running_as_root() {
            return; // root may open it regardless of mode bits
        }
        let tmp = TempDir::new().unwrap();
        let dev_vfio = tmp.path().join("vfio");
        fs::create_dir(&dev_vfio).unwrap();
        fs::set_permissions(&dev_vfio, fs::Permissions::from_mode(0o755)).unwrap();

        let container = dev_vfio.join("vfio");
        fs::write(&container, "").unwrap();
        // Owner can write but not read.
        fs::set_permissions(&container, fs::Permissions::from_mode(0o200)).unwrap();

        let result = check_vfio_permissions_at(dev_vfio.to_str().unwrap());
        assert!(result.is_err());
    }

    // --- check_path_rw ---

    #[test]
    fn check_path_rw_owner_rw() {
        let tmp = TempDir::new().unwrap();
        let file = tmp.path().join("test_file");
        fs::write(&file, "").unwrap();
        fs::set_permissions(&file, fs::Permissions::from_mode(0o600)).unwrap();
        assert!(check_path_rw(&file).is_ok());
    }

    #[test]
    fn check_path_rw_world_rw() {
        let tmp = TempDir::new().unwrap();
        let file = tmp.path().join("test_file");
        fs::write(&file, "").unwrap();
        fs::set_permissions(&file, fs::Permissions::from_mode(0o666)).unwrap();
        assert!(check_path_rw(&file).is_ok());
    }

    #[test]
    fn check_path_rw_nonexistent_path() {
        let result = check_path_rw(Path::new("/nonexistent/path/file"));
        assert!(result.is_err());
        let err = result.unwrap_err();
        assert!(matches!(err, SpdkEnvError::PermissionDenied(_)));
        assert!(err.to_string().contains("cannot stat"));
    }

    // --- check_path_rw / check_path_readable ---

    #[test]
    fn path_rw_mode_zero_denied_unless_root() {
        // Root may open a 0000 file, as it may open a 0660 IOMMU group owned by
        // another user; the check must agree with open(2) either way.
        let dir = TempDir::new().unwrap();
        let f = dir.path().join("group");
        fs::write(&f, b"").unwrap();
        fs::set_permissions(&f, fs::Permissions::from_mode(0o000)).unwrap();
        let res = check_path_rw(&f);
        if running_as_root() {
            assert!(res.is_ok(), "root must pass: {res:?}");
        } else {
            let msg = res.unwrap_err().to_string();
            assert!(msg.contains("need read+write"), "{msg}");
            assert!(msg.contains("mode=100000"), "{msg}"); // S_IFREG | 0000
        }
    }

    #[test]
    fn path_rw_read_only_denied_unless_root() {
        let dir = TempDir::new().unwrap();
        let f = dir.path().join("group");
        fs::write(&f, b"").unwrap();
        fs::set_permissions(&f, fs::Permissions::from_mode(0o400)).unwrap();
        assert_eq!(check_path_rw(&f).is_ok(), running_as_root());
        assert!(check_path_readable(&f).is_ok());
    }
}
