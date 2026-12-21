//! Enumerate candidate paths only. Python owns all content and schema checks.
use std::{
    collections::HashSet,
    env, fs,
    io::{self, Write},
    path::{Path, PathBuf},
    sync::Mutex,
    thread,
};

struct Scan {
    limit: usize,
    root_skip: HashSet<String>,
    skip: HashSet<String>,
    gemini: bool,
}

impl Scan {
    fn visit(
        &self,
        dir: &Path,
        depth: usize,
        output: &mut Vec<PathBuf>,
        subtrees: &mut Vec<PathBuf>,
    ) {
        let Ok(entries) = fs::read_dir(dir) else {
            return;
        };
        for entry in entries.flatten() {
            let Ok(kind) = entry.file_type() else {
                continue;
            };
            let name = entry.file_name().to_string_lossy().to_lowercase();
            if kind.is_dir() {
                if depth >= self.limit || (depth == 0 && self.root_skip.contains(&name)) {
                    continue;
                }
                let gemini_tmp = self.gemini
                    && name == "tmp"
                    && dir
                        .file_name()
                        .is_some_and(|s| s.eq_ignore_ascii_case(".gemini"));
                if (!gemini_tmp && self.skip.contains(&name))
                    || name.starts_with(".venv")
                    || name
                        .split(['.', '-', '_'])
                        .any(|s| matches!(s, "backup" | "backups"))
                {
                    continue;
                }
                if depth == 0 {
                    subtrees.push(entry.path());
                } else {
                    self.visit(&entry.path(), depth + 1, output, subtrees);
                }
            } else if name.ends_with(".jsonl")
                || name.ends_with(".jsonl.zstd")
                || name.ends_with(".sqlite")
                || name.ends_with(".sqlite3")
                || name.ends_with(".db")
                || (name.starts_with("session-") && name.ends_with(".json"))
                || ((name.starts_with("cursor-usage") || name.starts_with("usage-events"))
                    && name.ends_with(".csv"))
            {
                if !kind.is_symlink() || entry.path().is_file() {
                    output.push(entry.path());
                }
            }
        }
    }
}

fn main() -> io::Result<()> {
    let args: Vec<_> = env::args().skip(1).collect();
    if args.len() != 5 {
        return Err(io::Error::other(
            "Expected root, depth, top exclusions, exclusions and Gemini mode",
        ));
    }
    let scan = Scan {
        limit: args[1]
            .parse()
            .map_err(|_| io::Error::other("Invalid scan depth"))?,
        root_skip: args[2].split('|').map(String::from).collect(),
        skip: args[3].split('|').map(String::from).collect(),
        gemini: args[4] == "1",
    };
    let mut files = vec![];
    let mut dirs = vec![];
    scan.visit(Path::new(&args[0]), 0, &mut files, &mut dirs);
    let queue = Mutex::new(dirs);
    thread::scope(|scope| {
        let workers: Vec<_> = (0..4)
            .map(|_| {
                scope.spawn(|| {
                    let mut found = vec![];
                    loop {
                        let next = queue.lock().unwrap().pop();
                        let Some(dir) = next else { break };
                        scan.visit(&dir, 1, &mut found, &mut vec![]);
                    }
                    found
                })
            })
            .collect();
        for worker in workers {
            files.extend(worker.join().unwrap());
        }
    });
    let mut out = io::BufWriter::new(io::stdout().lock());
    for file in files {
        let s = file
            .to_str()
            .ok_or_else(|| io::Error::other("Non Unicode path"))?;
        out.write_all(s.as_bytes())?;
        out.write_all(&[0])?;
    }
    out.flush()
}
