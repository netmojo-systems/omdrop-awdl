//! `awdl_stats` version 3 (324 bytes): the firmware's AWDL counters.
//!
//! Field offsets are AppleBCMWLANProximityInterface::dumpAwdlStats's: u32s at
//! +4..+72 and then +176, +180, behind a {u16 version, u16 length} header.
//! Only `afrx` (+4) and `aftx` (+8) are validated against something observable.

use std::io::Write;

use crate::bytes::{last_part as basename, os_error, prefix, u16_at, u32_at};
use crate::Failure;

const FIELDS: [(&str, usize); 20] = [
    ("afrx", 4),
    ("aftx", 8),
    ("datatx", 12),
    ("datarx", 16),
    ("txdrop", 20),
    ("rxdrop", 24),
    ("monrx", 28),
    ("lostmaster", 32),
    ("misalign", 36),
    ("aws", 40),
    ("aw_dur", 44),
    ("debug", 48),
    ("txsupr", 52),
    ("afrxdrop", 56),
    ("awdrop", 60),
    ("noawchansw", 64),
    ("rx80211", 68),
    ("peeropdrop", 72),
    ("psfchanswtchskip", 176),
    ("psfstateupdskip", 180),
];

const RX: [&str; 11] = [
    "afrx",
    "datarx",
    "rxdrop",
    "monrx",
    "afrxdrop",
    "awdrop",
    "rx80211",
    "peeropdrop",
    "noawchansw",
    "lostmaster",
    "misalign",
];

/// Why a reply decoded to no counters.
enum Undecoded {
    /// Not a v3 awdl_stats: that snapshot is skipped.
    Skip(String),
    /// Too short for even the header: the whole command fails, as Python's
    /// uncaught struct.error did.
    Fatal(String),
}

/// The named counters, or why the reply is not a v3 awdl_stats.
fn decode(b: &[u8]) -> Result<[u32; FIELDS.len()], Undecoded> {
    let (Some(ver), Some(len)) = (u16_at(b, 0), u16_at(b, 2)) else {
        return Err(Undecoded::Fatal(format!(
            "{} bytes is too short for an awdl_stats header",
            b.len()
        )));
    };
    if ver != 3 || len != 324 || b.len() < 184 {
        return Err(Undecoded::Skip(format!(
            "not awdl_stats v3: ver={ver} len={len} bytes={}",
            b.len()
        )));
    }
    Ok(FIELDS.map(|(_, off)| u32_at(b, off).unwrap_or_default()))
}

fn header(first: &str, titles: &[&str]) -> String {
    let mut s = first.to_string();
    for t in titles {
        s.push_str(&format!("{:>15}", prefix(t, 14)));
    }
    if titles.len() > 1 {
        s.push_str("   deltas");
    }
    s
}

/// Each value right-aligned in 15, then the signed steps between them.
fn row(first: String, vals: &[i64]) -> String {
    let mut s = first;
    for v in vals {
        s.push_str(&format!("{v:>15}"));
    }
    if vals.len() > 1 {
        let steps: Vec<String> = vals
            .windows(2)
            .map(|w| format!("{:+}", w[1] - w[0]))
            .collect();
        s.push_str("   ");
        s.push_str(&steps.join(","));
    }
    s
}

pub fn run(args: &[String], out: &mut impl Write) -> Result<(), Failure> {
    let rx = args.iter().any(|a| a == "--rx");
    let all = args.iter().any(|a| a == "--all");
    let files: Vec<&str> = args
        .iter()
        .map(String::as_str)
        .filter(|a| !a.starts_with("--"))
        .collect();
    if all {
        return run_all(&files, out);
    }
    let mut titles = Vec::new();
    let mut snaps = Vec::new();
    for f in &files {
        let decoded = std::fs::read(f)
            .map_err(|e| Undecoded::Skip(os_error(f, &e)))
            .and_then(|b| decode(&b));
        match decoded {
            Ok(s) => {
                titles.push(basename(f));
                snaps.push(s);
            }
            Err(Undecoded::Skip(e)) => eprintln!("{f}: {e}"),
            Err(Undecoded::Fatal(e)) => return Err(Failure::Error(format!("{f}: {e}"))),
        }
    }
    if snaps.is_empty() {
        return Err(Failure::Quiet);
    }
    let names: Vec<(usize, &str)> = FIELDS
        .iter()
        .enumerate()
        .filter(|(_, (n, _))| !rx || RX.contains(n))
        .map(|(i, (n, _))| (i, *n))
        .collect();
    let w = names.iter().map(|(_, n)| n.len()).max().unwrap_or(0);
    outln!(out, "{}", header(&format!("{:<w$}", "field"), &titles));
    for (i, n) in names {
        let vals: Vec<i64> = snaps.iter().map(|s| i64::from(s[i])).collect();
        if vals.iter().all(|&v| v == 0) {
            continue;
        }
        outln!(out, "{}", row(format!("{n:<w$}"), &vals));
    }
    Ok(())
}

/// Every nonzero u32 word by offset, named where the offset is a field.
fn run_all(files: &[&str], out: &mut impl Write) -> Result<(), Failure> {
    let mut titles = Vec::new();
    let mut rows = Vec::new();
    for f in files {
        let b = std::fs::read(f).map_err(|e| Failure::Error(os_error(f, &e)))?;
        let words: Vec<i64> = b
            .as_chunks::<4>()
            .0
            .iter()
            .map(|&word| i64::from(u32::from_le_bytes(word)))
            .collect();
        titles.push(basename(f));
        rows.push(words);
    }
    let Some(n) = rows.iter().map(Vec::len).min() else {
        return Err(Failure::Error("no files given".into()));
    };
    outln!(
        out,
        "{}",
        header(&format!("{:>5} {:<17}", "off", "name"), &titles)
    );
    for i in 1..n {
        let vals: Vec<i64> = rows.iter().map(|r| r[i]).collect();
        if vals.iter().all(|&v| v == 0) {
            continue;
        }
        let name = FIELDS
            .iter()
            .find(|(_, off)| *off == i * 4)
            .map_or("", |(n, _)| n);
        outln!(
            out,
            "{}",
            row(format!("{:>5} {name:<17}", format!("+{}", i * 4)), &vals)
        );
    }
    Ok(())
}
