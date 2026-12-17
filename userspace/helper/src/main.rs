//! Root-side decoders for the Broadcom AWDL iovars, run by the radio hooks.
//!
//! Each subcommand reproduces, byte for byte, what the Python program of the
//! same purpose printed, because the hooks and omdrop-core parse that text.

/// `writeln!` whose failure (a closed pipe) ends the command quietly.
macro_rules! outln {
    ($out:expr, $($arg:tt)*) => {
        writeln!($out, $($arg)*).map_err(|_| $crate::Failure::Quiet)?
    };
}

mod bytes;
mod diag;
mod election;
mod peers;
mod stats;

use std::io::{self, Write};
use std::process::ExitCode;

const USAGE: &str = "usage: omdrop-awdl-helper <command> [args]

commands:
  election FILE...                       decode awdl_election_tree replies
  election-state ETREE OPMODE SELF MINE  \"<master> <sync> <depth> <master metric> <self metric>\"
  peers FILE...                          decode awdl_advertisers replies
  stats [--rx|--all] FILE...             decode awdl_stats replies, with deltas
  diag-state OPMODE CHANSEQ SYNC         the schedule and sync master diag prints";

/// Why a subcommand stopped early, after whatever it had already printed.
pub enum Failure {
    /// Bad arguments: exit 2 with the usage.
    Usage,
    /// Exit 1, the status an uncaught Python exception had, with this message.
    Error(String),
    /// Exit 1 having said everything already.
    Quiet,
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let Some((cmd, rest)) = args.split_first() else {
        eprintln!("{USAGE}");
        return ExitCode::from(2);
    };
    let stdout = io::stdout();
    let mut out = io::BufWriter::new(stdout.lock());
    let result = match cmd.as_str() {
        "election" => election::run(rest, &mut out),
        "election-state" => election::run_state(rest, &mut out),
        "peers" => peers::run(rest, &mut out),
        "stats" => stats::run(rest, &mut out),
        "diag-state" => diag::run(rest, &mut out),
        "-h" | "--help" | "help" => {
            println!("{USAGE}");
            return ExitCode::SUCCESS;
        }
        _ => Err(Failure::Usage),
    };
    // Flush before any error text, so stdout keeps what was decoded first.
    let flushed = out.flush();
    match result {
        Ok(()) if flushed.is_ok() => ExitCode::SUCCESS,
        Ok(()) => ExitCode::FAILURE,
        Err(Failure::Usage) => {
            eprintln!("{USAGE}");
            ExitCode::from(2)
        }
        Err(Failure::Error(msg)) => {
            eprintln!("omdrop-awdl-helper {cmd}: {msg}");
            ExitCode::FAILURE
        }
        Err(Failure::Quiet) => ExitCode::FAILURE,
    }
}
