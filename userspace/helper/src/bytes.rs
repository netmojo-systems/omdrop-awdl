//! Little-endian field reads and the text forms Python printed them in.

use std::fmt::Write as _;
use std::path::Path;

use crate::Failure;

pub fn u16_at(b: &[u8], off: usize) -> Option<u16> {
    Some(u16::from_le_bytes(b.get(off..off + 2)?.try_into().ok()?))
}

pub fn u32_at(b: &[u8], off: usize) -> Option<u32> {
    Some(u32::from_le_bytes(b.get(off..off + 4)?.try_into().ok()?))
}

/// "aa:bb:cc:dd:ee:ff", lowercase, as `':'.join(f'{x:02x}' ...)`.
pub fn mac(b: &[u8]) -> String {
    let mut s = String::with_capacity(b.len() * 3);
    for (i, x) in b.iter().enumerate() {
        if i > 0 {
            s.push(':');
        }
        let _ = write!(s, "{x:02x}");
    }
    s
}

/// The last `/`-separated part of a path as given, as `p.split('/')[-1]`.
pub fn last_part(p: &str) -> &str {
    p.rsplit('/').next().unwrap_or(p)
}

/// The first `n` characters, as Python's `s[:n]`.
pub fn prefix(s: &str, n: usize) -> &str {
    s.char_indices().nth(n).map_or(s, |(i, _)| &s[..i])
}

/// Read a whole reply file; a failure reads as Python's OSError text.
pub fn read(path: &str) -> Result<Vec<u8>, Failure> {
    std::fs::read(Path::new(path)).map_err(|e| Failure::Error(os_error(path, &e)))
}

/// `str(OSError)`: "[Errno 2] No such file or directory: 'path'".
pub fn os_error(path: &str, e: &std::io::Error) -> String {
    let text = e.to_string();
    match e.raw_os_error() {
        Some(n) => {
            let msg = text
                .strip_suffix(&format!(" (os error {n})"))
                .unwrap_or(&text);
            format!("[Errno {n}] {msg}: '{path}'")
        }
        None => format!("{text}: '{path}'"),
    }
}
