//! Windows relay for one compact MCP connection. Never share a Store or replay a line.
use std::io::{self, BufRead, BufReader, Write};
use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
use std::os::windows::process::CommandExt;
use std::process::{self, Child, ChildStdout, Command, Stdio};
use std::sync::mpsc::{sync_channel, RecvTimeoutError};
use std::time::Duration;
use std::{env, thread};
use windows_sys::Win32::Foundation::{
    SetHandleInformation, HANDLE_FLAG_INHERIT, INVALID_HANDLE_VALUE, WAIT_OBJECT_0,
};
use windows_sys::Win32::System::Diagnostics::ToolHelp::*;
use windows_sys::Win32::System::Threading::{
    OpenProcess, WaitForSingleObject, CREATE_NO_WINDOW, INFINITE, PROCESS_SYNCHRONIZE,
};

const IDLE: Duration = Duration::from_secs(10);

fn harness() -> io::Result<OwnedHandle> {
    // SAFETY: snapshot and synchronization handles are owned once, and the
    // initialized entry is valid for each synchronous ToolHelp call.
    unsafe {
        let raw = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0);
        if raw == INVALID_HANDLE_VALUE {
            return Err(io::Error::last_os_error());
        }
        let snapshot = OwnedHandle::from_raw_handle(raw);
        let mut entry = PROCESSENTRY32W::default();
        entry.dwSize = size_of::<PROCESSENTRY32W>() as u32;
        let mut ok = Process32FirstW(snapshot.as_raw_handle(), &mut entry);
        while ok != 0 {
            if entry.th32ProcessID == process::id() {
                let parent = OpenProcess(PROCESS_SYNCHRONIZE, 0, entry.th32ParentProcessID);
                if parent.is_null() {
                    return Err(io::Error::last_os_error());
                }
                return Ok(OwnedHandle::from_raw_handle(parent));
            }
            ok = Process32NextW(snapshot.as_raw_handle(), &mut entry);
        }
        Err(io::Error::last_os_error())
    }
}

fn python() -> Command {
    let mut args = env::args_os().skip(1);
    let mut cmd = Command::new(args.next().unwrap());
    cmd.args(args).creation_flags(CREATE_NO_WINDOW);
    cmd
}

fn watch_harness(parent: OwnedHandle) {
    // SAFETY: the thread owns the process handle throughout the wait.
    if unsafe { WaitForSingleObject(parent.as_raw_handle(), INFINITE) } == WAIT_OBJECT_0 {
        // Give normal stdin EOF precedence, as in the Python parent watcher.
        thread::sleep(Duration::from_secs(5));
        if let Ok(mut witness) = python()
            .env("_HEWITT_COMPACT_PIPE", "exit")
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .spawn()
        {
            for _ in 0..30 {
                if let Ok(Some(_)) = witness.try_wait() {
                    process::exit(0);
                }
                thread::sleep(Duration::from_millis(100));
            }
            let _ = witness.kill();
        }
        process::exit(0);
    }
}

struct Worker {
    child: Child,
    output: BufReader<ChildStdout>,
}

impl Worker {
    fn start() -> io::Result<Self> {
        let mut child = python()
            .env("_HEWITT_COMPACT_PIPE", "worker")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()?;
        let output = BufReader::new(child.stdout.take().unwrap());
        Ok(Self { child, output })
    }

    fn exchange(&mut self, line: &[u8]) -> io::Result<()> {
        self.child.stdin.as_mut().unwrap().write_all(line)?;
        let mut reply = Vec::new();
        self.output.read_until(b'\n', &mut reply)?;
        if !reply.ends_with(b"\n") {
            return Err(io::Error::new(
                io::ErrorKind::UnexpectedEof,
                "Hewitt worker lost; request outcome unknown",
            ));
        }
        // A blank internal acknowledgement stands for a notification.
        if reply != b"\n" && reply != b"\r\n" {
            let mut out = io::stdout().lock();
            out.write_all(&reply)?;
            out.flush()?;
        }
        Ok(())
    }

    fn close(mut self) -> io::Result<()> {
        drop(self.child.stdin.take());
        if !self.child.wait()?.success() {
            return Err(io::Error::other("Hewitt worker failed"));
        }
        Ok(())
    }
}

fn main() -> io::Result<()> {
    let args: Vec<_> = env::args_os().skip(1).collect();
    if args.len() != 9
        || args[1] != "-X"
        || args[2] != "utf8"
        || args[4] != "--db"
        || args[6] != "mcp"
        || args[7] != "--profile"
        || args[8] != "compact"
    {
        return Err(io::Error::other(
            "Expected python -X utf8 app.py --db PATH mcp --profile compact",
        ));
    }
    for handle in [io::stdin().as_raw_handle(), io::stdout().as_raw_handle()] {
        // SAFETY: prevent the worker inheriting the harness pipes.
        if unsafe { SetHandleInformation(handle, HANDLE_FLAG_INHERIT, 0) } == 0 {
            return Err(io::Error::last_os_error());
        }
    }
    let parent = harness()?;
    thread::spawn(move || watch_harness(parent));
    let (tx, rx) = sync_channel(1);
    thread::spawn(move || {
        for line in io::stdin().lock().split(b'\n') {
            if tx.send(line).is_err() {
                break;
            }
        }
    });
    let mut worker: Option<Worker> = None;
    loop {
        match rx.recv_timeout(IDLE) {
            Ok(line) => {
                let mut line = line?;
                line.push(b'\n');
                if worker.is_none() {
                    worker = Some(Worker::start()?);
                }
                worker.as_mut().unwrap().exchange(&line)?;
            }
            Err(reason) => {
                if let Some(active) = worker.take() {
                    active.close()?;
                }
                if reason == RecvTimeoutError::Disconnected {
                    return Ok(());
                }
            }
        }
    }
}
