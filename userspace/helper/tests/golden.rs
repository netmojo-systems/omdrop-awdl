//! Every case under tests/golden/cases must print exactly what the Python
//! program it replaces printed, and exit with its status (tests/golden/generate.py).

use std::fs;
use std::path::Path;
use std::process::Command;

#[test]
fn matches_the_python_output() {
    let golden = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/golden");
    let mut cases: Vec<_> = fs::read_dir(golden.join("cases"))
        .expect("tests/golden/cases")
        .map(|e| e.unwrap().path())
        .collect();
    cases.sort();
    assert!(!cases.is_empty(), "no golden cases");

    let mut failed = Vec::new();
    for case in &cases {
        let name = case.file_name().unwrap().to_string_lossy();
        let args = fs::read_to_string(case.join("args")).unwrap();
        let want_out = fs::read(case.join("stdout")).unwrap();
        let want_status: i32 = fs::read_to_string(case.join("status"))
            .unwrap()
            .trim()
            .parse()
            .unwrap();
        let run = Command::new(env!("CARGO_BIN_EXE_omdrop-awdl-helper"))
            .args(args.lines())
            .current_dir(&golden)
            .output()
            .unwrap();
        let status = run.status.code().unwrap_or(-1);
        if run.stdout != want_out || status != want_status {
            failed.push(format!(
                "{name}: status {status} (want {want_status})\n--- got\n{}--- want\n{}--- stderr\n{}",
                String::from_utf8_lossy(&run.stdout),
                String::from_utf8_lossy(&want_out),
                String::from_utf8_lossy(&run.stderr)
            ));
        }
    }
    assert!(failed.is_empty(), "{}", failed.join("\n"));
}

#[test]
fn unknown_command_is_a_usage_error() {
    let run = Command::new(env!("CARGO_BIN_EXE_omdrop-awdl-helper"))
        .arg("frobnicate")
        .output()
        .unwrap();
    assert_eq!(run.status.code(), Some(2));
    assert!(run.stdout.is_empty());
}
