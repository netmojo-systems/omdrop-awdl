//! The schedule part of the `diag` hook: the sync master opmode names, the
//! sync parameters and the channel sequence the firmware is keeping.

use std::io::Write;

use crate::bytes::{mac, u16_at};
use crate::Failure;

pub fn run(args: &[String], out: &mut impl Write) -> Result<(), Failure> {
    let [opmode, chanseq, sync] = args else {
        return Err(Failure::Usage);
    };
    // A reply that could not be read reads as an empty one.
    let load = |p: &str| std::fs::read(p).unwrap_or_default();

    let b = load(opmode);
    if b.len() >= 10 {
        let bcast = u16_at(&b, 2).unwrap_or_default();
        outln!(
            out,
            "opmode      mode={} role={} bcast={bcast}  sync_master={}",
            b[0],
            b[1],
            mac(&b[4..10])
        );
    } else {
        outln!(out, "opmode      unreadable ({} B)", b.len());
    }

    let b = load(sync);
    if b.len() >= 36 {
        let h = |off| u16_at(&b, off).unwrap_or_default();
        outln!(
            out,
            "sync_params master_chan={} aw_period={} af_period={} flags=0x{:04x} ext={} common={} presence={}",
            b[6],
            h(8),
            h(10),
            h(12),
            h(14),
            h(16),
            b[30]
        );
    } else {
        outln!(out, "sync_params unreadable ({} B)", b.len());
    }

    let b = load(chanseq);
    if b.len() >= 38 {
        let slots: Vec<String> = (0..16).map(|i| format!("{:>3}", b[6 + 2 * i])).collect();
        outln!(out, "chan_seq    {}", slots.join(" "));
    } else {
        outln!(out, "chan_seq    unreadable ({} B)", b.len());
    }
    Ok(())
}
