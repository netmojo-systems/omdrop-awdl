//! `awdl_advertisers`: the firmware's table of AWDL peers, as `awdl_peer_node_t`s.
//!
//! The reply overwrites the request buffer, so bytes 0-3 are leftovers of the
//! iovar name except a u16 table length at offset 2; 60-byte nodes follow.

use std::io::Write;

use crate::bytes::{last_part, mac, read, u16_at, u32_at};
use crate::Failure;

const NODE: usize = 60;

pub struct Peer {
    addr: String,
    top_master: String,
    rssi: i8,
    last_rssi: i8,
    aw_counter: u16,
    period_tu: u16,
    aw_period: u16,
    aw_cmn: u16,
    aw_ext: u16,
    self_metric: u32,
    top_metric: u32,
    dist_top: u8,
}

/// The table length the reply claims, and every whole node within both it and
/// the reply.
pub fn decode(b: &[u8]) -> Option<(u16, Vec<Peer>)> {
    let total = u16_at(b, 2)?;
    let end = (4 + usize::from(total)).min(b.len()).saturating_sub(40);
    let peers = (4..end)
        .step_by(NODE)
        .map(|off| Peer {
            addr: mac(&b[off + 28..off + 34]),
            top_master: mac(&b[off + 34..off + 40]),
            rssi: b[off + 6] as i8,
            last_rssi: b[off + 7] as i8,
            aw_counter: u16_at(b, off + 4).unwrap_or_default(),
            period_tu: u16_at(b, off + 12).unwrap_or_default(),
            aw_period: u16_at(b, off + 14).unwrap_or_default(),
            aw_cmn: u16_at(b, off + 16).unwrap_or_default(),
            aw_ext: u16_at(b, off + 18).unwrap_or_default(),
            self_metric: u32_at(b, off + 20).unwrap_or_default(),
            top_metric: u32_at(b, off + 24).unwrap_or_default(),
            dist_top: b[off + 40],
        })
        .collect();
    Some((total, peers))
}

pub fn run(files: &[String], out: &mut impl Write) -> Result<(), Failure> {
    for p in files {
        let b = read(p)?;
        let (total, peers) = decode(&b).ok_or_else(|| {
            Failure::Error(format!(
                "{p}: {} bytes is too short for awdl_advertisers",
                b.len()
            ))
        })?;
        outln!(
            out,
            "{:<14} table_len={:<4} peers={}",
            last_part(p),
            total,
            peers.len()
        );
        for pr in &peers {
            outln!(
                out,
                "    {}  rssi={:>4}/{:<4} aw_counter={:<6} af_period={:<4} aw={}/{}/{:<3} metric={:<5} top={} top_metric={:<5} dist={}",
                pr.addr,
                pr.rssi,
                pr.last_rssi,
                pr.aw_counter,
                pr.period_tu,
                pr.aw_period,
                pr.aw_cmn,
                pr.aw_ext,
                pr.self_metric,
                pr.top_master,
                pr.top_metric,
                pr.dist_top
            );
        }
    }
    Ok(())
}
