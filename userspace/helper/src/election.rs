//! `awdl_election_tree_info_t`: our own election state, as the firmware keeps it.
//!
//! The first 15 bytes are writable; from top_master on they are the firmware's
//! election state machine's own result.

use std::io::Write;

use crate::bytes::{last_part, mac, read, u16_at, u32_at};
use crate::Failure;

pub struct Election {
    flags: u8,
    election_id: u16,
    self_metric: u32,
    close_sync_rssi: i8,
    master_rssi_boost: i8,
    edge_sync_rssi: i8,
    close_range_rssi: i8,
    mid_range_rssi: i8,
    max_higher_close: u8,
    max_higher_mid: u8,
    max_tree_depth: u8,
    top_master: String,
    top_master_metric: u32,
    current_tree_depth: u8,
}

/// The reply needs 26 bytes; anything shorter has no tree depth.
pub fn decode(b: &[u8]) -> Option<Election> {
    let depth = *b.get(25)?;
    Some(Election {
        flags: b[0],
        election_id: u16_at(b, 1)?,
        self_metric: u32_at(b, 3)?,
        close_sync_rssi: b[7] as i8,
        master_rssi_boost: b[8] as i8,
        edge_sync_rssi: b[9] as i8,
        close_range_rssi: b[10] as i8,
        mid_range_rssi: b[11] as i8,
        max_higher_close: b[12],
        max_higher_mid: b[13],
        max_tree_depth: b[14],
        top_master: mac(&b[15..21]),
        top_master_metric: u32_at(b, 21)?,
        current_tree_depth: depth,
    })
}

pub fn run(files: &[String], out: &mut impl Write) -> Result<(), Failure> {
    for p in files {
        let b = read(p)?;
        let d = decode(&b).ok_or_else(|| {
            Failure::Error(format!(
                "{p}: {} bytes is too short for awdl_election_tree",
                b.len()
            ))
        })?;
        outln!(out, "  {}:", last_part(p));
        outln!(out, "    self_metric      = {}", d.self_metric);
        outln!(
            out,
            "    election_id      = {}   flags = {}",
            d.election_id,
            d.flags
        );
        outln!(
            out,
            "    top_master       = {}  metric {}",
            d.top_master,
            d.top_master_metric
        );
        outln!(
            out,
            "    tree_depth       = {}  max {}",
            d.current_tree_depth,
            d.max_tree_depth
        );
        outln!(
            out,
            "    rssi thresholds  = close_sync {} boost {} edge_sync {} close_range {} mid_range {}",
            d.close_sync_rssi,
            d.master_rssi_boost,
            d.edge_sync_rssi,
            d.close_range_rssi,
            d.mid_range_rssi
        );
        outln!(
            out,
            "    max_higher_masters close={} mid={}",
            d.max_higher_close,
            d.max_higher_mid
        );
    }
    Ok(())
}

/// The template's view of the tree: the master we are synced to, the sync
/// master opmode names, our depth, the master's metric and our own. Without a
/// readable tree we are the root of our own.
pub fn run_state(args: &[String], out: &mut impl Write) -> Result<(), Failure> {
    let [etree, opmode, us, mine] = args else {
        return Err(Failure::Usage);
    };
    let tree = std::fs::read(etree).ok().and_then(|b| decode(&b));
    let sync = match std::fs::read(opmode) {
        Ok(b) if b.len() >= 10 => mac(&b[4..10]),
        _ => us.clone(),
    };
    let (master, depth, mut master_metric) = match &tree {
        Some(t) => (
            t.top_master.clone(),
            t.current_tree_depth.to_string(),
            t.top_master_metric.to_string(),
        ),
        None => (us.clone(), "0".to_string(), mine.clone()),
    };
    // Rooted on ourselves: the master metric is ours, not the readback's.
    if &master == us {
        master_metric = mine.clone();
    }
    outln!(out, "{master} {sync} {depth} {master_metric} {mine}");
    Ok(())
}
